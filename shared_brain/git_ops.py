"""Read-only Git inspection with one wall-clock budget per workspace."""
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .core import BrainError, below, parse, read, require, trusted_root, validate_size


@dataclass(frozen=True)
class Revision:
    head: str = ""
    dirty: bool = False
    ahead: int = 0
    behind: int = 0
    error: str = ""


def metadata(root):
    marker = below(root, ".git")
    if marker.is_dir():
        return marker
    line = read(marker).decode().strip()
    require(line.startswith("gitdir: ") and "\n" not in line, "Invalid Git metadata.")
    admin = trusted_root(root / line[8:])
    common = below(admin, "commondir")
    if common.exists():
        value = read(common).decode().strip()
        require(value and "\n" not in value, "Invalid common directory.")
        shared = trusted_root(admin / value)
        if not Path(value).is_absolute():
            require(admin.parent == below(shared, "worktrees") and
                    below(shared, Path("worktrees") / admin.name) == admin,
                    "Invalid relative common directory.")
        require(below(shared, "objects").is_dir(), "Invalid common directory.")
    return admin


class Git:
    def __init__(self, root, deadline):
        self.root = root
        self.deadline = deadline
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0",
                        GIT_NO_REPLACE_OBJECTS="1", GIT_ALLOW_PROTOCOL="")
        self.base = ["git", "--no-optional-locks", "-c", "core.hooksPath=" + os.devnull,
                     "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false",
                     "-c", "core.pager=cat", "-c", "core.attributesFile=" + os.devnull]

    def run(self, *args, optional=False):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired("git", 0)
        result = subprocess.run(self.base + list(args), cwd=self.root, env=self.env,
                                timeout=remaining, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        if result.returncode and optional:
            return ""
        require(result.returncode == 0, "Git inspection failed.")
        return result.stdout.decode(errors="replace").strip()

    def disable_drivers(self):
        keys = self.run("config", "--null", "--name-only", "--list")
        for key in keys.split("\0"):
            if re.fullmatch(r"filter\..+\.(clean|process|smudge|required)", key, re.I):
                require("=" not in key and "\n" not in key, "Unsafe filter name.")
                self.base.extend(["-c", key + ("=false" if key.endswith(".required") else "=")])


def inspect(root, mode="head", timeout=4):
    if root is None:
        return Revision(error="NO_GIT")
    git = Git(root, time.monotonic() + timeout)
    try:
        metadata(root)
        git.disable_drivers()
        paths = ["--", "."]
        if mode == "content":
            paths += [":(exclude,top)handoffs/**", ":(exclude,top)ACTIVE_HANDOFF.md"]
            head = git.run("log", "-1", "--format=%H", *paths)
        else:
            head = git.run("rev-parse", "--verify", "HEAD")
        require(re.fullmatch(r"[0-9a-f]{40,64}", head), "No revision.")
        dirty = bool(git.run("status", "--porcelain=v1", "--untracked-files=normal",
                             "--ignore-submodules=all", *paths))
        divergence = git.run("rev-list", "--left-right", "--count", "HEAD...@{upstream}", optional=True)
        ahead, behind = map(int, divergence.split()) if divergence else (0, 0)
        return Revision(head, dirty, ahead, behind)
    except subprocess.TimeoutExpired:
        return Revision(error="TIMEOUT")
    except (OSError, ValueError, RuntimeError):
        return Revision(error="NO_GIT")


def status(reg, key, workspace, timeout=4):
    p = reg.projects[key]
    if p["state"] == "archived":
        return "ARCHIVED"
    try:
        snapshot = reg.file(f"handoffs/{key}.md")
        validate_size(snapshot, reg.budgets)
        meta, _ = parse(snapshot.decode(), key)
        root = trusted_root(workspace.path) if workspace else None
    except OSError:
        return "MISSING"
    except (BrainError, ValueError) as error:
        return "OVERSIZED" if "exceeds" in str(error) else "MISSING"
    rev = inspect(root, p["revision_mode"], timeout)
    if rev.error:
        return rev.error
    if meta.get("head") != rev.head or meta.get("revision_mode", "head") != p["revision_mode"]:
        return "STALE"
    if rev.dirty:
        return "DIRTY"
    if rev.behind:
        return "BEHIND"
    return "UNPUSHED" if rev.ahead else "READY"


def rows(reg, timeout=4):
    for key in sorted(reg.projects):
        matches = [w for w in reg.workspaces if w.project == key]
        for number, w in enumerate(matches or [None], 1):
            yield dict(project=key, workspace=number, access=w.access if w else reg.effective(key),
                       status=status(reg, key, w, timeout))

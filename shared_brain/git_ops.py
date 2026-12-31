"""Read-only Git inspection with one wall-clock budget per workspace."""
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .diagnostics import IssueCode
from .core import (READ_LIMIT, BrainError, below, git_pointer, parse, read, require,
                   trusted_root, validate_size)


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
    admin = git_pointer(marker)
    common = below(admin, "commondir")
    if common.exists():
        value = read(common).decode().strip()
        require(value and "\n" not in value, "Invalid common directory.", IssueCode.PATH_SAFETY)
        shared = trusted_root(admin / value)
        if not Path(value).is_absolute():
            require(admin.parent == below(shared, "worktrees") and
                    below(shared, Path("worktrees") / admin.name) == admin,
                    "Invalid relative common directory.", IssueCode.PATH_SAFETY)
        require(below(shared, "objects").is_dir(), "Invalid common directory.", IssueCode.PATH_SAFETY)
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

    def run(self, *args, optional=False, binary=False):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired("git", 0)
        result = subprocess.run(self.base + list(args), cwd=self.root, env=self.env,
                                timeout=remaining, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        if result.returncode and optional:
            return ""
        require(result.returncode == 0, "Git inspection failed.", IssueCode.IO)
        return result.stdout if binary else result.stdout.decode(errors="replace").strip()

    def disable_drivers(self):
        keys = self.run("config", "--null", "--name-only", "--list")
        for key in keys.split("\0"):
            if re.fullmatch(r"filter\..+\.(clean|process|smudge|required)", key, re.I):
                require("=" not in key and "\n" not in key, "Unsafe filter name.", IssueCode.PATH_SAFETY)
                self.base.extend(["-c", key + ("=false" if key.endswith(".required") else "=")])


def head_blob(path):
    """Read the exact blob without checkout, filters or an unbounded cat-file."""
    git = Git(path.parent, time.monotonic() + 4)
    nearest = next((p for p in path.parents if os.path.lexists(p / ".git")), None)
    inside = git.run("rev-parse", "--is-inside-work-tree", optional=True)
    require(inside or not nearest, "Invalid Git metadata.", IssueCode.IO)
    require(inside == "true", "No Git repository.", IssueCode.MISSING)
    # Git skips an unreadable .git and answers from an enclosing repository.
    require(nearest and os.path.samefile(git.run("rev-parse", "--show-toplevel"), nearest),
            "Invalid Git metadata.", IssueCode.IO)
    revision = git.run("rev-parse", "--verify", "HEAD^{commit}", optional=True)
    if not revision:
        # A broken loose ref can still have a valid symbolic HEAD.
        ref = git.run("symbolic-ref", "--quiet", "--no-recurse", "HEAD")
        require(ref.startswith("refs/heads/"), "Invalid Git HEAD.", IssueCode.IO)
        target = path.parent / git.run("rev-parse", "--git-path", ref)
        require(not os.path.lexists(target) and not git.run("rev-parse", "--verify", ref, optional=True),
                "Broken Git branch.", IssueCode.IO)
        return b""
    entry = git.run("--literal-pathspecs", "ls-tree", revision, "--", path.name)
    if not entry:
        return b""
    mode, kind, oid = entry.partition("\t")[0].split()
    require(mode in ("100644", "100755") and kind == "blob", "Unsafe baseline.", IssueCode.PATH_SAFETY)
    require(int(git.run("cat-file", "-s", oid)) <= READ_LIMIT, "File exceeds read limit.", IssueCode.SIZE_BYTES)
    return git.run("cat-file", "blob", oid, binary=True)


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
        require(re.fullmatch(r"[0-9a-f]{40,64}", head), "No revision.", IssueCode.MISSING)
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
    except BrainError as error:
        return "OVERSIZED" if error.code in {IssueCode.SIZE_BYTES, IssueCode.SIZE_LINES} else "MISSING"
    except (OSError, ValueError):
        return "MISSING"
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


def rows(reg, timeout=4, *, project=None):
    for key in sorted(reg.projects):
        if project and project != key:
            continue
        matches = [w for w in reg.workspaces if w.project == key]
        for number, w in enumerate(matches or [None], 1):
            yield dict(project=key, workspace=number, access=w.access if w else reg.effective(key),
                       status=status(reg, key, w, timeout))

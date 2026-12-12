"""Opt-in skill distribution with per-destination ownership and rollback."""
import hashlib
import json
import os
import shutil
import stat
import subprocess
import uuid
from pathlib import Path

from .core import (AGENTS, ASSETS, BrainError, atomic, below, exclusive, identifier,
                   is_link, local_path, read, require, trusted_root)

MANIFEST = ".shared-brain-manifest.json"


def fingerprint(root):
    """Include directory structure, file names and contents. Never follow inner links."""
    h = hashlib.sha256()
    require(below(root, "SKILL.md").is_file(), "Missing SKILL.md.")

    def visit(folder):
        for child in sorted(folder.iterdir(), key=lambda p: p.name):
            info = child.lstat()
            require(not is_link(info), "Linked skill content.")
            h.update(child.relative_to(root).as_posix().encode() + b"\0")
            if stat.S_ISDIR(info.st_mode):
                h.update(b"D")
                visit(child)
            else:
                require(stat.S_ISREG(info.st_mode), "Unsupported skill content.")
                with child.open("rb") as stream:
                    require(os.path.samestat(info, os.fstat(stream.fileno())), "Source changed.")
                    h.update(b"F" + hashlib.file_digest(stream, "sha256").digest())
    visit(root)
    return h.hexdigest()


def make_link(source, dest):
    if os.name == "nt":
        require(not any(c in str(source) + str(dest) for c in '%!&|<>^"\r\n()'),
                "Use copy for shell-sensitive paths.")
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(dest), str(source)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=True)
    else:
        dest.symlink_to(source, target_is_directory=True)
    require(dest.resolve(strict=True) == source, "Link verification failed.")


def discard(path):
    if not os.path.lexists(path):
        return
    if path.is_symlink():
        path.unlink()
    elif is_link(path.lstat()):
        path.rmdir()  # Windows junction, never recurse into its target
    else:
        shutil.rmtree(path)


def stage(source, dest, mode, expected):
    if mode != "copy":
        try:
            make_link(source, dest)
            mode = "link"
        except (OSError, BrainError, subprocess.SubprocessError):
            if mode != "auto":
                raise
            discard(dest)
            mode = "copy"
    if mode == "copy":
        shutil.copytree(source, dest, symlinks=True)
    require(fingerprint(dest) == expected, "Staged skill verification failed.")
    return mode


def plan(source, dest, mode, manifest, adopt, force):
    expected = fingerprint(source)
    if not os.path.lexists(dest):
        return "install", expected
    entry = manifest.get(dest.name)
    linked = is_link(dest.lstat())
    if entry is None:
        require(adopt and not linked and dest.is_dir() and fingerprint(dest) == expected,
                "Unmanaged destination. Adoption requires an identical directory.")
        return "adopt", expected
    require(isinstance(entry, dict) and entry.get("mode") == ("link" if linked else "copy")
            and isinstance(entry.get("sha256"), str) and len(entry["sha256"]) == 64,
            "Ownership mismatch.")
    if linked:
        require(dest.resolve(strict=True) == source, "Link target changed.")
        return ("unchanged" if mode != "copy" else "replace"), expected
    require(dest.is_dir(), "Ownership mismatch.")
    actual = fingerprint(dest)
    if actual != entry["sha256"]:
        require(force, "Managed skill has local edits. Use --force to retain a backup.")
        return "backup", expected
    if actual == expected and mode != "link":
        return "unchanged", expected
    return "replace", expected


def apply_root(source, root, selected, mode, apply, adopt, force):
    manifest_path = below(root, MANIFEST)
    original = read(manifest_path) if manifest_path.exists() else None
    manifest = json.loads(original) if original is not None else {}
    require(isinstance(manifest, dict), "Invalid ownership manifest.")
    plans = {}
    for name in selected:
        src = below(source, name)
        action, expected = plan(src, root / name, mode, manifest, adopt, force)
        plans[name] = (action, expected)
    if not apply:
        return plans
    temp = root / (".brain-stage-" + uuid.uuid4().hex)
    temp.mkdir(mode=0o777 if os.name == "nt" else 0o700)
    installed, saved = [], {}
    publishing = False
    try:
        for name, (action, expected) in plans.items():
            src, dest, staged = source / name, root / name, temp / name
            if action in ("adopt", "unchanged"):
                actual_mode = "link" if is_link(dest.lstat()) else "copy"
            else:
                actual_mode = stage(src, staged, mode, expected)
                require(plan(src, dest, mode, manifest, adopt, force) == (action, expected),
                        "Destination or source changed.")
                if action != "install":
                    old = temp / ("old-" + name) if action != "backup" else root / (temp.name + "-" + name)
                    dest.rename(old)
                    saved[dest] = old
                staged.rename(dest)
                installed.append(dest)
            require(fingerprint(dest) == expected, "Published skill verification failed.")
            manifest[name] = dict(mode=actual_mode, sha256=expected)
        publishing = True
        atomic(manifest_path, (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode())
    except BaseException:
        for dest in reversed(installed):
            discard(dest)
        for dest, backup in saved.items():
            backup.rename(dest)
        if publishing:
            if original is None:
                manifest_path.unlink(missing_ok=True)
            elif not manifest_path.exists() or read(manifest_path) != original:
                atomic(manifest_path, original)
        raise
    finally:
        # Preserve a recovery directory if restoring an original failed.
        if not any(os.path.lexists(p) and not os.path.lexists(d) for d, p in saved.items()):
            for child in temp.iterdir():
                discard(child)
            temp.rmdir()
    return plans


def sync(reg, profiles=(), skills_dir=None, targets=(), apply=False, adopt=False, force=False):
    source = trusted_root(skills_dir or ASSETS / "skills")
    selected = set(reg.skills)
    for profile in profiles:
        require(profile in reg.profiles, "Unknown skill profile.")
        selected.update(reg.profiles[profile])
    require(len({name.casefold() for name in selected}) == len(selected), "Skill name collision.")
    if not targets:
        targets = [f"{agent}:auto:{local_path(reg.root, reg.adapters[agent + '_path'])}"
                   for agent in AGENTS if reg.adapters.get(agent) and agent + "_path" in reg.adapters]
    require(targets, "Supply --target agent:mode:path or configure an adapter path.")
    results = []
    for target in targets:
        agent, mode, path = target.split(":", 2)
        require(agent in AGENTS and mode in ("auto", "link", "copy") and path, "Invalid target.")
        if agent == "antigravity" and mode == "auto":
            mode = "copy"
        dest = Path(path).expanduser().resolve()
        require(not dest.is_relative_to(source) and not source.is_relative_to(dest),
                "Source and destination overlap.")
        if apply:
            dest.mkdir(parents=True, exist_ok=True)
            dest = trusted_root(dest)
            with exclusive(below(dest, ".brain-sync.lock")):
                plans = apply_root(source, dest, sorted(selected), mode, True, adopt, force)
        else:
            plans = apply_root(source, dest, sorted(selected), mode, False, adopt, force)
        for name, (action, expected) in plans.items():
            results.append(dict(agent=agent, skill=identifier(name), action=action,
                                sha256=expected, dry_run=not apply))
    return results

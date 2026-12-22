"""Registry, filesystem boundaries, privacy and snapshot operations."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import time
import tomllib
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

READ_LIMIT = 64 * 1024
DEFAULTS = dict(context_bytes=1024, resume_bytes=1536, handoff_bytes=4096,
                handoff_lines=60, card_bytes=2560, card_lines=30)
AGENTS = ("claude", "codex", "antigravity", "cursor", "generic")
ACCESS = ("read-only", "write")
MARKER = "INCOMPLETE: gates exceed budget; run brain resume --full"
PACKAGE = Path(__file__).resolve().parent
ASSETS = PACKAGE if (PACKAGE / "templates").is_dir() else PACKAGE.parent


class BrainError(ValueError):
    """Only pass safe, public diagnostics here."""


class AmbiguousWorkspaceError(BrainError):
    pass


def require(condition, message="Invalid configuration."):
    if not condition:
        raise BrainError(message)


def identifier(value):
    require(isinstance(value, str) and re.fullmatch(r"[\w][\w.-]{0,79}", value)
            and not value.endswith(".") and not re.match(
                r"(?i)^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\.|$)", value),
            "Invalid portable identifier.")
    return value


def config_file():
    if sys.platform == "win32":
        return Path(os.environ["APPDATA"]) / "SharedBrain/config.toml"
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/SharedBrain/config.toml"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "shared-brain/config.toml"


def discover(explicit=None):
    path = explicit or os.environ.get("SHARED_BRAIN_HOME")
    if not path:
        config = config_file()
        if config.is_file():
            path = tomllib.loads(read(config).decode())["brain_root"]
            require(isinstance(path, str) and path, "Invalid brain_root.")
            path = config.parent / Path(path).expanduser()
        else:
            require((Path.cwd() / "brain.toml").is_file(), "No Brain found. Specify --root.")
            path = Path.cwd()
    return trusted_root(path)


def trusted_root(path):
    root = Path(path).expanduser().resolve(strict=True)
    require(root.is_dir(), "Trusted root must be a directory.")
    return root


def common_dir(checkout):
    """Return a checkout's shared Git directory from metadata alone, or None."""
    marker = below(checkout, ".git")
    if marker.is_dir():
        return trusted_root(marker)
    line = read(marker).decode().strip()
    require(line.startswith("gitdir: ") and "\n" not in line, "Invalid Git metadata.")
    admin = trusted_root(checkout / line[8:])
    # A copied or forged .git file must not inherit another project's identity.
    back = read(below(admin, "gitdir")).decode().strip()
    require(back and "\n" not in back and os.path.samefile(admin / back, marker),
            "Worktree is not registered with its repository.")
    shared = trusted_root(admin / read(below(admin, "commondir")).decode().strip())
    require(admin.parent == below(shared, "worktrees"), "Invalid common directory.")
    return shared


def is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def below(root, relative):
    """Check descendants only. Caller has canonicalized the trust boundary."""
    rel = Path(relative)
    require(not rel.anchor and ".." not in rel.parts, "Path escapes trusted root.")
    path = root
    for part in rel.parts:
        require(":" not in part, "Invalid path component.")
        path /= part
        try:
            require(not is_link(path.lstat()), "Linked path below trusted root.")
        except FileNotFoundError:
            continue
    return path


def read(path, limit=READ_LIMIT):
    before = path.lstat()
    require(stat.S_ISREG(before.st_mode) and not is_link(before), "Unsafe file.")
    require(before.st_size <= limit, "File exceeds read limit.")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        require(os.path.samestat(before, info), "File changed during open.")
        data = stream.read(limit + 1)
        require(len(data) <= limit and os.path.samestat(info, path.lstat()), "File changed during read.")
        return data


def atomic(path, data):
    """Publish complete bytes on the same filesystem, then check readback."""
    require(len(data) <= READ_LIMIT, "File exceeds read limit.")
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".brain-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        require(read(path) == data, "Write verification failed.")
    finally:
        Path(temp).unlink(missing_ok=True)


@contextmanager
def exclusive(path):
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        try:
            age = time.time() - path.lstat().st_mtime
        except FileNotFoundError:
            raise BrainError("Another writer holds the lock.") from None
        if age > 600:
            raise BrainError("Possibly stale lock. Check for a writer before manual removal.")
        raise BrainError("Another writer holds the lock.")
    try:
        identity = os.fstat(fd)
        os.write(fd, str(os.getpid()).encode())
        yield
    finally:
        os.close(fd)
        if os.path.samestat(identity, path.lstat()):
            path.unlink()


def digest(data):
    return hashlib.sha256(data).hexdigest()


# Keep the same detection rules for publication, validation and display.
PRIVATE = re.compile(
    r"-----BEGIN [^\r\n-]*PRIVATE KEY-----[\s\S]*?(?:-----END [^\r\n-]*PRIVATE KEY-----|\Z)"
    r"|(?:sk[-_]|gh[pousr]_|github_pat_|glpat-|npm_|AIza|AKIA|ASIA|xox\w*-|[sr]k_live_|whsec_|pypi-)[\w.+=/-]{6,}"
    r"|eyJ[\w-]+\.[\w-]+\.[\w-]*"
    r"|(?i:\b(?:Basic|Bearer)\s+\S+)"
    r"""|(?i:\b(?:password|passwd|pwd|passphrase|api[_-]?key|client[_-]?secret|access[_-]?token|refresh[_-]?token|auth[_-]?token|authorization|(?:aws_)?secret[_-]?access[_-]?key)\b["']?\s*[:=]\s*[^\r\n]+)"""
    r"|[a-zA-Z][\w+.-]*://[^\s/@]+:[^\s/]+@"
    r"|(?<![\w.%+-])[\w.%+-]+(?:@|%40)[\w.-]+\.[\w-]+")
# Require a known POSIX root so Markdown commands and routes remain portable.
ABSOLUTE = re.compile(
    r"""(?i)(?:(?<![\w?])[a-z]:[\\/]"""
    r"""|\\\\[^\\\s"'`<>|)\]]+\\+[^\\\s"'`<>|)\]]"""
    r"""|(?<![\w:/])/(?:Users|home|Volumes|mnt|media|opt|var|tmp|etc|private|root|srv|usr"""
    r"""|bin|sbin|boot|dev|lib|lib64|proc|run|sys|Applications|Library|System|workspace)(?![\w.-]))"""
    r"""[^\s"'`<>|)\]]*""")


class Privacy:
    def __init__(self, patterns=(), *, allow_absolute_paths=False):
        require(isinstance(patterns, (tuple, list)) and all(isinstance(p, str) and p for p in patterns))
        require(type(allow_absolute_paths) is bool)
        self.rules = [PRIVATE]
        if not allow_absolute_paths:
            self.rules.append(ABSOLUTE)
        self.rules.extend(re.compile(p) for p in patterns)

    def sensitive(self, text):
        return any(rule.search(text) for rule in self.rules)

    def redact(self, text):
        for rule in self.rules:
            text = rule.sub("[REDACTED]", text)
        return text

    def check(self, text):
        require(not self.sensitive(text), "Sensitive content or absolute path rejected. Review input.")


def names(values):
    require(isinstance(values, list))
    return [identifier(v) for v in values]


def table(value):
    require(isinstance(value, dict))
    return value


def local_path(root, value):
    require(isinstance(value, str) and value.strip())
    return root / Path(value).expanduser()


@dataclass(frozen=True)
class Workspace:
    project: str
    path: Path | None
    access: str
    linked: bool = False


class Registry:
    def __init__(self, root):
        self.root = root
        self.raw = self.file("brain.toml").decode()
        config = tomllib.loads(self.raw)
        require(type(config.get("schema_version")) is int and config["schema_version"] == 1)
        require(set(config) <= {"schema_version", "budgets", "skills", "profiles", "privacy", "projects"})
        privacy = table(config.get("privacy", {}))
        self.privacy = Privacy(privacy.get("forbidden_patterns", []),
                               allow_absolute_paths=privacy.get("allow_absolute_paths", False))
        budgets = table(config.get("budgets", {}))
        require(budgets.keys() <= DEFAULTS.keys())
        self.budgets = DEFAULTS | budgets
        for key, value in self.budgets.items():
            limit = READ_LIMIT if key in ("context_bytes", "resume_bytes") else DEFAULTS[key]
            require(type(value) is int and 0 < value <= limit, "Invalid budget.")
        require(min(self.budgets[k] for k in ("context_bytes", "resume_bytes", "handoff_bytes"))
                >= len(MARKER) + 1, "Budget cannot fit the gate warning.")
        self.skills = names(table(config.get("skills", {})).get("default", ["resume", "compact-all"]))
        self.profiles = {identifier(k): names(table(v)["skills"])
                         for k, v in table(config.get("profiles", {})).items()}
        self.projects = table(config.get("projects", {}))
        self.workspaces = []
        seen = set()
        for key, p in self.projects.items():
            self.privacy.check(identifier(key))
            require(key.casefold() not in seen, "Project name collision.")
            seen.add(key.casefold())
            require(set(table(p)) <= {"state", "default_access", "revision_mode", "profiles"})
            require(p["state"] in ("active", "archived") and p["default_access"] in ACCESS)
            require(p.setdefault("revision_mode", "head") in ("head", "content"))
            require(set(names(p.get("profiles", []))) <= self.profiles.keys())
        local = below(root, "workspaces.local.toml")
        self.local = read(local).decode() if local.exists() else ""
        settings = tomllib.loads(self.local)
        require(set(settings) <= {"workspaces", "adapters"})
        self.adapters = table(settings.get("adapters", {}))
        for key, value in self.adapters.items():
            if key.endswith("_path"):
                require(key[:-5] in AGENTS)
                local_path(root, value)
            else:
                require(key in AGENTS and type(value) is bool)
        for key, entries in table(settings.get("workspaces", {})).items():
            require(key in self.projects and isinstance(entries, list))
            for row in entries:
                require(set(table(row)) <= {"path", "access"} and row["access"] in ACCESS)
                path = local_path(root, row["path"])
                self.workspaces.append(Workspace(key, path, self.effective(key, row["access"])))

    def file(self, relative):
        return read(below(self.root, relative))

    def effective(self, key, access="write"):
        p = self.projects[key]
        if p["state"] == "archived" or "read-only" in (p["default_access"], access):
            return "read-only"
        return "write"

    def select(self, project=None, cwd=None):
        if project:
            require(project in self.projects, "Unknown project.")
        candidates = [w for w in self.workspaces if not project or w.project == project]
        if project and not candidates:
            return Workspace(project, None, self.effective(project))
        current = Path(cwd or Path.cwd()).absolute()
        require(".." not in current.parts, "Invalid workspace path.")
        matches = []
        for w in candidates:
            try:
                root = trusted_root(w.path)
            except FileNotFoundError:
                continue
            # Compare both spellings so an OS alias above the root is fine.
            for spelling in (Path(os.path.abspath(w.path)), root):
                if current.is_relative_to(spelling):
                    child = below(root, current.relative_to(spelling))
                    require(child.is_dir(), "Workspace directory is unavailable.")
                    matches.append((len(root.parts), Workspace(w.project, root, w.access)))
                    break
        if matches:
            depth = max(n for n, _ in matches)
            best = {w for n, w in matches if n == depth}
            if len(best) == 1:
                return best.pop()
            raise AmbiguousWorkspaceError("Ambiguous workspace.")
        linked = self.linked_worktree(candidates, current)
        if linked:
            return linked
        if project and len(candidates) == 1:
            w = candidates[0]
            return Workspace(project, trusted_root(w.path), w.access)
        if project and candidates:
            raise AmbiguousWorkspaceError("Select a specific workspace with --cwd.")
        raise BrainError("No matching workspace.")

    def linked_worktree(self, candidates, current):
        """Map an unregistered linked worktree to the project that owns its repository."""
        try:
            current = trusted_root(current)
            checkout = next(p for p in (current, *current.parents) if (p / ".git").exists())
            if not (checkout / ".git").is_file():
                return None
            below(checkout, current.relative_to(checkout))
            shared = common_dir(checkout)
        except (FileNotFoundError, StopIteration):
            return None  # No repository here, or a submodule.
        except (OSError, ValueError) as exc:
            # Guessing here could hand out another checkout with more access.
            raise BrainError("Linked worktree metadata is unavailable.") from exc
        owners = []
        unreadable = set()
        for w in candidates:
            try:
                root = trusted_root(w.path)
                # A readable folder without Git cannot own this worktree.
                if os.path.lexists(root / ".git") and common_dir(root) == shared:
                    owners.append(w)
            except (OSError, ValueError):
                unreadable.add(w.project)
        if not owners:
            return None
        if len({w.project for w in owners}) > 1:
            raise AmbiguousWorkspaceError("Ambiguous workspace.")
        # Never grant more than the strictest registered checkout, or guess past an unreadable one.
        access = "write" if owners[0].project not in unreadable and all(w.access == "write" for w in owners) else "read-only"
        return Workspace(owners[0].project, checkout, access, True)

    def index(self):
        rows = ["<!-- GENERATED FROM brain.toml — DO NOT EDIT -->", "", "# Brain index", "",
                "| Project | State | Access | Revision | Snapshot | Card |",
                "| --- | --- | --- | --- | --- | --- |"]
        for key, p in sorted(self.projects.items()):
            rows.append(f"| {key} | {p['state']} | {self.effective(key)} | {p['revision_mode']} | "
                        f"[Snapshot](handoffs/{key}.md) | [Card](projects/{key}.md) |")
        return ("\n".join(rows) + "\n").encode()

    def verify(self, repair=False):
        errors = []
        if PRIVATE.search(self.raw) or ABSOLUTE.search(self.raw):
            errors.append("Sensitive registry content")
        path = below(self.root, "BRAIN_INDEX.md")
        if repair:
            atomic(path, self.index())
        if not path.exists() or read(path) != self.index():
            errors.append("Index mismatch")
        for key in sorted(self.projects):
            for folder, kind in (("projects", "card"), ("handoffs", "handoff")):
                try:
                    data = self.file(f"{folder}/{key}.md")
                    validate_size(data, self.budgets, kind)
                    self.privacy.check(data.decode())
                    if kind == "handoff":
                        parse(data.decode(), key)
                except (ValueError, OSError, KeyError):
                    errors.append(f"{key}: invalid, sensitive or missing {kind}")
        return errors


def asset(name):
    return read(below(ASSETS, f"templates/{name}")).decode()


def initialize(path):
    path = Path(path).expanduser()
    path.mkdir(parents=True, exist_ok=True)
    root = trusted_root(path)
    require(not below(root, "brain.toml").exists(), "Brain already exists.")
    for folder in ("projects", "handoffs"):
        below(root, folder).mkdir(exist_ok=True)
    ignore = below(root, ".gitignore")
    previous = read(ignore) if ignore.exists() else b""
    atomic(ignore, previous + b"\n/workspaces.local.toml\n/handoffs/.*.lock\n.brain-*\n")
    atomic(root / "brain.toml", asset("brain.toml").encode())
    atomic(below(root, "BRAIN_INDEX.md"), Registry(root).index())


def add(root, name, path, access, mode, local_access="write"):
    key = identifier(name)
    with exclusive(below(root, ".brain-registry.lock")):
        reg = Registry(root)
        reg.privacy.check(key)
        require(key.casefold() not in {k.casefold() for k in reg.projects}, "Project already exists.")
        files = {}
        for folder, template in (("projects", "project"), ("handoffs", "handoff")):
            dest = below(root, f"{folder}/{key}.md")
            require(not dest.exists() and dest.parent.is_dir(), "Project file conflict.")
            data = asset(template + ".md").format(project=key).encode()
            validate_size(data, reg.budgets, "card" if folder == "projects" else "handoff")
            files[dest] = data
        config = (reg.raw + f'\n[projects."{key}"]\nstate = "active"\ndefault_access = "{access}"\n'
                  f'revision_mode = "{mode}"\n')
        files[root / "brain.toml"] = config.encode()
        if path:
            workspace = trusted_root(path)
            local = (reg.local + f'\n[[workspaces."{key}"]]\npath = {json.dumps(str(workspace), ensure_ascii=False)}'
                     f'\naccess = "{local_access}"\n')
            files[root / "workspaces.local.toml"] = local.encode()
        index = below(root, "BRAIN_INDEX.md")
        for dest, data in files.items():
            atomic(dest, data)
        atomic(index, Registry(root).index())


def validate_size(data, budgets, kind="handoff"):
    require(len(data) <= budgets[kind + "_bytes"] and
            len(data.decode().splitlines()) <= budgets[kind + "_lines"],
            f"Rendered {kind} exceeds budget.")


SECTIONS = ("status", "verified", "gates", "next")
HEADING = re.compile(
    r"(?i)^(?:#{1,6}\s*|[-*]\s+)?(?:\*\*)?(status|verified|(?:pending )?gates?|next(?: steps?)?)"
    r"(?:\*\*)?\s*(?:[:\-]\s*(?:\*\*)?\s*(.*))?$")

LABEL = re.compile(r"(#{1,6})\s+(.+)|[-*]\s+\*\*(.{1,100}?)(?::\*\*|\*\*\s*:).*")
# Ordered: a label naming gates and something else must stay with the gates.
# In Vietnamese "cổng" is also a network port.
WORDS = (("gates", r"cổng(?!\s+(?:tạm|`?\d))", "gates?|hold"),
         ("status", "trạng thái|mục tiêu", "status|state"),
         ("next", "(?:bước|việc) tiếp theo|kế tiếp", r"next(?: steps?)?(?!\.\w)"),
         ("verified", "xác minh|đã kiểm|kiểm chứng|bằng chứng", "verified"))


# A gate heading made only of these words is a label. Any other word may be the gate itself.
LABEL_WORDS = frozenset("""active an and bàn cổng decisions đang chờ gate gates hold khóa khoá owner
    pending quy tắc quyết định next steps step toàn tiếp theo bước việc và""".split())


def labelled(line):
    """Return (section, heading level) for a descriptive label, or (None, level)."""
    match = LABEL.fullmatch(line)
    if not match:
        return None, 0
    marks, heading, bullet = match.groups()
    text = (heading or bullet).partition("(")[0]
    # Bold bullets are ordinary prose in English, so only headings use those words.
    for section, vietnamese, english in WORDS:
        words = f"{vietnamese}|{english}" if heading else vietnamese
        if re.search(rf"(?i)\b(?:{words})\b", text):
            return section, len(marks or "")
    return None, len(marks or "")


def parse(text, project):
    text = unicodedata.normalize("NFC", text.replace("\r\n", "\n"))
    meta = {}
    if text.startswith("+++\n"):
        _, separator, body = text[4:].partition("\n+++\n")
        require(separator, "Invalid handoff header.")
        meta = tomllib.loads(_)
        require(meta["schema"] == 1 and meta["project"] == project, "Handoff identity mismatch.")
        text = body
    fields = {k: [] for k in SECTIONS}
    section = "status"
    markdown_gates = 0
    for line in text.splitlines():
        stripped = line.strip()
        # Inside a Markdown gate list, only a heading of the same or higher level ends the section.
        depth = len(stripped) - len(stripped.lstrip("#"))
        nested = markdown_gates and not 0 < depth <= markdown_gates
        match = None if nested else HEADING.fullmatch(stripped)
        if match:
            label, line = match.groups()
            section = next(k for k in SECTIONS if k.rstrip("s") in label.lower())
            markdown_gates = depth if section == "gates" else 0
            if not line:
                continue
        elif line == "# " + project:
            continue
        elif line == stripped and not nested:
            label, level = labelled(line)
            if label:
                section = label
                markdown_gates = level if section == "gates" else 0
                title, _, content = line.partition(":")
                words = re.findall(r"[^\W\d_]+", title.lower())
                if markdown_gates and not content.strip() and "(" not in line and LABEL_WORDS.issuperset(words):
                    continue
        if line.strip():
            fields[section].append(line)
    return meta, {k: "\n".join(v) for k, v in fields.items()}


def normalize(payload, privacy):
    require(isinstance(payload, dict) and payload.keys() <= set(SECTIONS), "Invalid checkpoint fields.")
    result = {}
    for key in SECTIONS:
        values = [payload.get(key)] if key == "status" else payload.get(key, [])
        require(isinstance(values, list), "Expected a list.")
        result[key] = []
        for item in values:
            require(isinstance(item, str) and item.strip() and len(item.splitlines()) == 1
                    and not any(unicodedata.category(c) == "Cc" for c in item),
                    "Use nonempty, single-line checkpoint entries.")
            item = unicodedata.normalize("NFC", item.strip() if key == "gates" else item)
            privacy.check(item)
            result[key].append(item)
    return result


def checkpoint(reg, workspace, payload, revision, if_match=None, dry_run=False,
               replace_gates=False, clear_gates=False):
    key = workspace.project
    p = reg.projects[key]
    require(p["state"] == "active", "Archived projects reject checkpoints.")
    require(not (replace_gates and clear_gates), "Choose either --replace-gates or --clear-gates.")
    entries = normalize(payload, reg.privacy)
    require(not (clear_gates and entries["gates"]), "Cannot combine --clear-gates with gate entries.")
    if if_match is not None:
        require(isinstance(if_match, str) and re.fullmatch(r"[0-9a-fA-F]{12,64}", if_match),
                "Invalid --if-match token; expected 12 to 64 hex characters.")
    relative = f"handoffs/{key}.md"
    path = below(reg.root, relative)
    header = dict(schema=1, project=key, updated=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                  head=revision.head, dirty=revision.dirty, revision_mode=p["revision_mode"],
                  access=workspace.access)
    lines = ["+++", *(f"{k} = {json.dumps(v, ensure_ascii=False)}" for k, v in header.items()), "+++"]
    for label, items in entries.items():
        lines.extend(["", "## " + label.title()])
        lines.extend("- " + value for value in items)
    text = "\n".join(lines) + "\n"
    reg.privacy.check(text)
    data = text.encode()
    validate_size(data, reg.budgets)
    with exclusive(below(reg.root, f"handoffs/.{key}.lock")):
        current = read(path) if path.exists() else None
        if if_match is not None:
            require(current is not None and digest(current).startswith(if_match.lower()), "Checkpoint conflict.")
        if current is not None and not (replace_gates or clear_gates):
            _, fields = parse(current.decode(), key)
            existing = {re.sub(r"^[-*] ", "", line.lstrip()).strip()
                        for line in fields["gates"].splitlines()}
            existing.discard("")
            require(existing <= set(entries["gates"]),
                    "Existing gates cannot be dropped or modified without --replace-gates or --clear-gates.")
        if not dry_run:
            atomic(path, data)
    return dict(path=relative, sha256=digest(data), bytes=len(data), lines=len(lines),
                head=revision.head, access=workspace.access, dry_run=dry_run)


def clip(text, size):
    return text.encode()[:max(0, size)].decode(errors="ignore")


def clip_lines(text, size):
    """Cut at a line boundary. Keep a partial line if only a section label would remain."""
    if len(text.encode()) <= size:
        return text
    cut = clip(text, size - 1)
    head, _, _ = cut.rpartition("\n")
    return (head if "\n" in head else cut) + "\n"


def saved_date(value):
    """Only a parsed date may reach the header. The raw field is untrusted text."""
    try:
        return datetime.fromisoformat(str(value)).date().isoformat()
    except ValueError:
        return ""


def context(reg, workspace, revision, resume=False, full=False):
    key = workspace.project
    data = reg.file(f"handoffs/{key}.md")
    text = unicodedata.normalize("NFC", data.decode())
    # Redact multiline credentials before interpreting any Markdown headings.
    meta, fields = parse(reg.privacy.redact(text), key)
    limit = reg.budgets["resume_bytes" if resume else "context_bytes"]
    if full:
        limit = max(limit, reg.budgets["handoff_bytes"])
    gate = "Gates:\n" + fields["gates"] + "\n" if fields["gates"] else ""
    header = f"Project: {key} | {workspace.access} | {revision.error or revision.head[:12]}"
    if workspace.linked:
        header += " WORKTREE"
    if revision.dirty:
        header += " DIRTY"
    if revision.head and meta.get("head") != revision.head:
        header += " STALE" if meta.get("head") else " UNVERSIONED"
    saved = saved_date(meta.get("updated"))
    header += f" | saved {saved}\n" if saved else "\n"
    if resume:
        header += f"Snapshot SHA-256: {digest(data)}\n"
    detail = "".join(f"{k.title()}:\n{fields[k]}\n" for k in ("next", "status", "verified") if fields[k])
    warning = MARKER + "\n"
    if len((header + warning).encode()) >= limit:
        header = ""  # A tiny custom budget still has to show the gate warning.
    # The final LF is part of the transport budget. Give identity and gates first claim.
    short = "TRUNCATED\n"
    if len((header + gate + (short if detail else "")).encode()) > limit:
        space = limit - len((header + warning).encode()) - 1
        return header + warning + (clip(gate, space) + "\n" if space > 0 else "")
    result = header + gate + detail
    if len(result.encode()) > limit:
        notice = f"TRUNCATED: read handoffs/{key}.md in the Brain for the rest.\n"
        # A resume pack adds its estimate afterwards, so leave room for that line.
        space = limit - len((header + gate + notice).encode()) - (25 if resume else 0)
        if space < 0:
            # Complete gates matter more than the pointer, which then shrinks to one word.
            notice, space = short, limit - len((header + gate + short).encode())
        result = header + gate + (clip_lines(detail, space) if space > 16 else "") + notice
    if resume:
        # Only add an estimate if it does not displace anything.
        estimate = f"Estimated tokens: ~{(len(result.encode()) + 3) // 4}\n"
        if len((estimate + result).encode()) <= limit:
            result = estimate + result
    return result

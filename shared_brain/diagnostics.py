"""Ordered, content-safe findings shared by files, registry verification and MCP."""
import json
import os
import re
import tomllib
from bisect import bisect_right
from dataclasses import asdict, dataclass
from enum import StrEnum
from functools import partial
from pathlib import Path


class IssueCode(StrEnum):
    MISSING = "MISSING"
    PATH_SAFETY = "PATH_SAFETY"
    SIZE_BYTES = "SIZE_BYTES"
    SIZE_LINES = "SIZE_LINES"
    PARSE = "PARSE"
    SCHEMA = "SCHEMA"
    PRIVACY = "PRIVACY"
    INDEX_DRIFT = "INDEX_DRIFT"
    GATE_LOSS = "GATE_LOSS"
    CONFLICT = "CONFLICT"
    LOCKED = "LOCKED"
    ACCESS = "ACCESS"
    AMBIGUOUS = "AMBIGUOUS"
    IO = "IO"


# core imports IssueCode from here, so it must be defined before this import.
from . import core  # noqa: E402


@dataclass(frozen=True, slots=True, kw_only=True)
class Diagnostic:
    code: str
    severity: str = "error"
    path: str
    kind: str
    line: int | None = None
    message: str
    limit: int | None = None
    actual: int | None = None
    rule: str | None = None
    hint: str | None = None


def format_json_report(issues, files):
    items = [asdict(issue) for issue in issues]
    return dict(schema="brain.diagnostics/v1", ok=not items,
                summary=dict(files=files, errors=len(items)), diagnostics=items)


def format_text(issues, files):
    for item in issues:
        location = item.path + (f":{item.line}" if item.line else "")
        yield f"{location}: {item.code} {item.rule or item.message}"
    result = f"{len(issues)} error{'s' if len(issues) != 1 else ''}" if issues else "OK"
    yield f"Checked {files} file{'s' if files != 1 else ''}: {result}."


INVALID = (OSError, ValueError, KeyError, re.error, OverflowError, RecursionError)
KINDS = ("handoff", "project", "brain")
INDEX = "BRAIN_INDEX.md"


def failure(error, path, kind):
    if isinstance(error, core.BrainError):
        code, message = error.code or IssueCode.SCHEMA, str(error)
    elif isinstance(error, FileNotFoundError):
        code, message = IssueCode.MISSING, "Required file unavailable."
    elif isinstance(error, (NotADirectoryError, IsADirectoryError)):
        code, message = IssueCode.PATH_SAFETY, "Unsafe path."
    elif isinstance(error, PermissionError):
        code, message = IssueCode.ACCESS, "Access denied."
    elif isinstance(error, OSError):
        code, message = IssueCode.IO, "File operation failed."
    elif isinstance(error, (UnicodeError, tomllib.TOMLDecodeError, json.JSONDecodeError, RecursionError)):
        code, message = IssueCode.PARSE, "Invalid encoding or syntax."
    else:
        code, message = IssueCode.SCHEMA, "Invalid configuration."
    return Diagnostic(path=path, kind=kind, code=code, message=message)


def measure(data, budgets, kind, path, issues):
    """Decode once, retaining a byte finding even if decoding fails."""
    prefix = "card" if kind == "project" else kind
    for unit, code in (("bytes", IssueCode.SIZE_BYTES), ("lines", IssueCode.SIZE_LINES)):
        limit = budgets[prefix + "_" + unit]
        if unit == "bytes":
            actual = len(data)
        else:
            try:
                text = data.decode()
            except UnicodeError as error:
                issues.append(failure(error, path, kind))
                return None
            actual = len(text.splitlines())
        if actual > limit:
            issues.append(Diagnostic(
                path=path, kind=kind, code=code, limit=limit, actual=actual,
                line=limit + 1 if unit == "lines" else None,
                message=f"{actual} {unit} exceeds {limit}",
                hint="Compact the handoff and keep every gate." if prefix == "handoff"
                else "Shorten the project card."))
    return text


def privacy_issues(text, privacy, path, kind):
    starts = [0]
    for line in text.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    for offset, rule in sorted(privacy.matches(text)):
        yield Diagnostic(code=IssueCode.PRIVACY, path=path, kind=kind, rule=rule,
                         line=bisect_right(starts, offset), message="Sensitive content.")


def has_header(data):
    return data.removeprefix(b"\xef\xbb\xbf").partition(b"\n")[0].removesuffix(b"\r") == b"+++"


def document(data, path, kind, project=None, registry=None, baseline=None):
    """baseline is lazy so unsuccessful reads never trigger Git."""
    issues = []
    budgets = registry.budgets if registry else core.DEFAULTS
    privacy = registry.privacy if registry else core.Privacy()
    try:
        if kind == "auto" and has_header(data):
            kind = "handoff"
        core.require(len(data) <= core.READ_LIMIT, "File exceeds read limit.", IssueCode.SIZE_BYTES)
        if kind in ("handoff", "project"):
            text = measure(data, budgets, kind, path, issues)
            if text is None:
                return issues
        else:
            text = data.decode()
        issues.extend(privacy_issues(text, privacy, path, kind))
        core.require(kind != "auto", "Cannot infer file kind.")
        if kind == "handoff":
            meta, fields = core.parse(text, project)
            if baseline:
                _, old = core.parse(baseline().decode(), project or meta.get("project"))
                core.require(core.gate_set(old) <= core.gate_set(fields),
                             "Existing gates cannot be dropped or modified.", IssueCode.GATE_LOSS)
    except INVALID as error:
        issues.append(failure(error, path, kind))
    return issues


def brain(root, config_path="brain.toml", index_path=INDEX, *, registry=None, raw=None):
    issues = []
    try:
        if raw is None:
            raw = registry.raw if registry else core.read(core.below(root, "brain.toml")).decode()
        issues.extend(privacy_issues(raw, core.Privacy(), config_path, "brain"))
        registry = registry or core.Registry(root, raw=raw)
    except INVALID as error:
        if not (issues and getattr(error, "code", None) == IssueCode.PRIVACY):
            issues.append(failure(error, config_path, "brain"))
        return None, issues
    if root is None:  # Standalone stdin has no local settings or generated index.
        return registry, issues
    try:
        index = core.below(root, INDEX)
        data = core.read(index) if index.exists() else None
        if data is not None:
            try:
                issues.extend(privacy_issues(data.decode(), core.Privacy(), index_path, "brain"))
            except UnicodeError as error:
                issues.append(failure(error, index_path, "brain"))
        if data != registry.index():
            issues.append(Diagnostic(code=IssueCode.INDEX_DRIFT, path=index_path,
                                     kind="brain", message="Index mismatch"))
    except INVALID as error:
        issues.append(failure(error, index_path, "brain"))
    return registry, issues


def verify(root, repair=False, *, registry=None, project=None):
    errors = []
    files = 2
    target = INDEX
    try:
        if repair:
            with core.exclusive(core.below(root, ".brain-registry.lock")):
                target = "brain.toml"
                registry = core.Registry(root)
                target = INDEX
                core.atomic(core.below(root, INDEX), registry.index())
        registry, issues = brain(root, registry=registry)
    except INVALID as error:
        issues = [failure(error, target, "brain")]
        registry = None
    if any(i.code == IssueCode.PRIVACY and i.path == "brain.toml" for i in issues):
        errors.append("Sensitive registry content")
    if any(i.code == IssueCode.INDEX_DRIFT for i in issues):
        errors.append("Index mismatch")
    errors.extend(i.message for i in issues if i.code not in (IssueCode.PRIVACY, IssueCode.INDEX_DRIFT))
    if registry:
        for key in sorted(registry.projects):
            if project and project != key:
                continue
            for folder, kind in (("projects", "project"), ("handoffs", "handoff")):
                files += 1
                path = f"{folder}/{key}.md"
                try:
                    found = document(registry.file(path), path, kind, key, registry)
                except INVALID as error:
                    found = [failure(error, path, kind)]
                if found:
                    label = "card" if kind == "project" else kind
                    errors.append(f"{key}: invalid, sensitive or missing {label}")
                    issues.extend(found)
    return dict(format_json_report(issues, files), errors=errors)


def safe_path(name):
    path = Path(name).absolute()
    return core.below(Path(path.anchor), path.relative_to(path.anchor))


def read_baseline(name):
    return core.read(safe_path(name))


def check(name, kind, project=None, root=None, data=None, against=None, against_head=False,
          registry=None):
    from .git_ops import head_blob

    name = os.fspath(name)
    label = name.replace("\\", "/")
    path = None
    try:
        if data is None:
            path = Path(name)
            if kind == "auto":
                if path.name in ("brain.toml", INDEX):
                    kind = "brain"
                else:
                    kind = {"handoffs": "handoff", "projects": "project"}.get(path.absolute().parent.name, kind)
            path = safe_path(name)
            project = project or path.stem
        if root:
            root = core.trusted_root(root)
        elif path:
            root = next((p for p in path.parents if os.path.lexists(p / "brain.toml")), None)
        if kind == "brain":
            if against or against_head:
                raise UsageError("Gate comparisons require handoffs.")
            if path:
                root = path.parent
                if path.name == INDEX:
                    config_path = Path(name).with_name("brain.toml").as_posix()
                    return brain(root, config_path, label)[1]
                data = core.read(path)
            core.require(len(data) <= core.READ_LIMIT, "File exceeds read limit.", IssueCode.SIZE_BYTES)
            index_path = Path(name).with_name(INDEX).as_posix() if path else INDEX
            return brain(root, label, index_path, raw=data.decode())[1]
        if path:
            data = core.read(path)
        if root and not registry:
            try:
                registry = core.Registry(root)
            except INVALID as error:
                return [failure(error, "brain.toml", "brain")]
        baseline = None
        if against or against_head:
            if kind != "handoff" and not (kind == "auto" and has_header(data)):
                raise UsageError("Gate comparisons require handoffs.")
            baseline = partial(head_blob, path) if against_head else partial(read_baseline, against)
        return document(data, label, kind, project, registry, baseline)
    except INVALID as error:
        return [failure(error, label, kind)]


class UsageError(Exception):
    """Invalid combinations detected after argparse."""

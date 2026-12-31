"""Shared Brain command line."""
import argparse
import json
import os
import queue
import sys
import threading
from pathlib import Path

from . import __version__, adapters, core, diagnostics, git_ops, sync
from .core import ACCESS, AGENTS, READ_LIMIT, BrainError, Registry, require


def stdin_json(timeout=2):
    """Use raw reads so an abandoned pipe cannot block interpreter shutdown."""
    result = queue.Queue()

    def receive():
        try:
            data = bytearray()
            while len(data) <= READ_LIMIT:
                chunk = os.read(sys.stdin.fileno(), READ_LIMIT + 1 - len(data))
                if not chunk:
                    break
                data.extend(chunk)
            result.put(data)
        except OSError:
            result.put(None)

    threading.Thread(target=receive, daemon=True).start()
    try:
        data = result.get(timeout=timeout)
    except queue.Empty:
        raise BrainError("Input timed out.", diagnostics.IssueCode.IO)
    require(data and len(data) <= READ_LIMIT, "Empty or oversized JSON input.",
            diagnostics.IssueCode.SIZE_BYTES if data else diagnostics.IssueCode.PARSE)
    payload = json.loads(data.decode())
    require(isinstance(payload, dict), "Expected a JSON object.")
    return payload


def parser():
    root = argparse.ArgumentParser(prog="brain", description="Portable project handoffs")
    root.add_argument("--version", action="version", version=__version__)
    root.add_argument("--root", help="Brain directory")
    commands = root.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("init", "Create a Brain"), ("add", "Register a project"),
        ("context", "Read bounded session context"), ("resume", "Prepare a continuation pack"),
        ("checkpoint", "Publish a handoff"), ("status", "Inspect workspace drift"),
        ("verify", "Validate index, cards and handoffs"), ("doctor", "Check the local setup"),
        ("check", "Validate files or stdin"), ("mcp", "Serve MCP over stdio"),
        ("sync", "Preview or install selected skills"),
    ):
        p = commands.add_parser(name, help=help_text)
        p.add_argument("--root", default=argparse.SUPPRESS)
        if name == "mcp":
            p.add_argument("--project")
            p.add_argument("--allow-write", action="store_true")
            p.set_defaults(json=False)
            continue
        p.add_argument("--json", action="store_true")
        if name == "check":
            p.add_argument("files", nargs="*")
            p.add_argument("--stdin", action="store_true")
            p.add_argument("--project")
            p.add_argument("--kind", choices=("auto", *diagnostics.KINDS), default="auto")
            group = p.add_mutually_exclusive_group()
            group.add_argument("--against")
            group.add_argument("--against-head", action="store_true")
        if name == "init":
            p.add_argument("directory", nargs="?")
        if name == "add":
            p.add_argument("project")
            p.add_argument("--path", "--workspace")
            p.add_argument("--access", "--default-access", choices=ACCESS, default="write")
            p.add_argument("--local-access", choices=ACCESS, default="write")
            p.add_argument("--revision-mode", choices=("head", "content"), default="head")
        if name in ("context", "resume", "checkpoint"):
            p.add_argument("--project")
            p.add_argument("--cwd")
        if name in ("context", "doctor"):
            p.add_argument("--agent", choices=AGENTS)
        if name in ("context", "checkpoint"):
            p.add_argument("--stdin", action="store_true")
        if name == "context":
            p.add_argument("--diagnose", action="store_true")
        if name == "resume":
            p.add_argument("--full", action="store_true")
            p.add_argument("--copy", action="store_true")
        if name == "checkpoint":
            p.add_argument("--status")
            for key in ("verified", "gate", "next"):
                p.add_argument("--" + key, action="append", default=[])
            group = p.add_mutually_exclusive_group()
            group.add_argument("--replace-gates", action="store_true")
            group.add_argument("--clear-gates", action="store_true")
            p.add_argument("--if-match")
            p.add_argument("--dry-run", action="store_true")
        if name == "verify":
            p.add_argument("--repair-index", action="store_true")
        if name == "status":
            p.add_argument("--strict", action="store_true")
            p.add_argument("--no-color", action="store_true")
            p.add_argument("--timeout", type=float, default=4)
        if name == "doctor":
            p.add_argument("--emit-config", choices=adapters.EMIT_TARGETS)
        if name == "sync":
            group = p.add_mutually_exclusive_group()
            group.add_argument("--dry-run", action="store_true")
            group.add_argument("--apply", action="store_true")
            p.add_argument("--force", action="store_true")
            p.add_argument("--adopt-existing", action="store_true")
            p.add_argument("--skills-dir")
            p.add_argument("--profile", action="append", default=[])
            p.add_argument("--target", action="append", default=[])
    return root


def output(value):
    if isinstance(value, str):
        sys.stdout.write(value)
    else:
        print(json.dumps(value, ensure_ascii=False))


def display_status(reg, args):
    require(0 <= args.timeout <= 600, "Invalid timeout.")
    rows = list(git_ops.rows(reg, args.timeout))
    if args.json:
        output(rows)
    else:
        color = sys.stdout.isatty() and not args.no_color and "NO_COLOR" not in os.environ
        width = max([len(row["project"]) for row in rows] + [7])
        print(f"{'PROJECT':<{width}}  WORKSPACE  ACCESS     STATUS")
        for row in rows:
            code = row["status"]
            if color:
                hue = 32 if code == "READY" else 90 if code == "ARCHIVED" else 33
                code = f"\033[{hue}m{code}\033[0m"
            print(f"{row['project']:<{width}}  {row['workspace']:>9}  {row['access']:<9}  {code}")
    drift = any(r["status"] not in ("READY", "ARCHIVED") for r in rows)
    return 2 if drift and args.strict else 0


def run_check(args):
    if args.stdin == bool(args.files):
        raise diagnostics.UsageError("Choose files or --stdin.")
    if args.stdin and (args.kind == "auto" or args.against_head):
        raise diagnostics.UsageError("Use an explicit kind and no --against-head with stdin.")
    if args.against and len(args.files) > 1:
        raise diagnostics.UsageError("--against requires exactly one input.")
    if args.project:
        core.identifier(args.project)
    data = sys.stdin.buffer.read(READ_LIMIT + 1) if args.stdin else None
    files = args.files or ["<stdin>"]
    issues = []
    for name in files:
        issues.extend(diagnostics.check(name, args.kind, args.project, args.root, data,
                                        args.against, args.against_head))
    issues = list(dict.fromkeys(issues))
    if any(i.code == diagnostics.IssueCode.IO for i in issues):
        raise BrainError("Check could not complete.", diagnostics.IssueCode.IO)
    if args.json:
        output(diagnostics.format_json_report(issues, len(files)))
    else:
        for line in diagnostics.format_text(issues, len(files)):
            print(line)
    return int(bool(issues))


def run(args):
    cmd = args.command
    if cmd == "init":
        core.initialize(args.directory or args.root or os.environ.get("SHARED_BRAIN_HOME") or Path.cwd())
        output({"initialized": True} if args.json else "Brain initialized.\n")
        return 0
    if cmd == "doctor" and args.emit_config:
        target = args.emit_config
        if target in AGENTS:
            output(adapters.snippet(target))
        else:
            config = adapters.emit(target)
            output(config if args.json else config["content"])
            if target.startswith("mcp-"):
                print("If the host lacks SHARED_BRAIN_HOME, add --root DIR to args.", file=sys.stderr)
        return 0
    if cmd == "check":
        return run_check(args)
    if cmd == "mcp":
        from .mcp_server import serve
        return serve(core.discover(args.root), sys.stdin.buffer, sys.stdout.buffer,
                     args.project, args.allow_write)
    if cmd == "verify":
        try:
            report = diagnostics.verify(core.discover(args.root), args.repair_index)
        except diagnostics.INVALID as error:
            issue = diagnostics.failure(error, "brain.toml", "brain")
            report = dict(diagnostics.format_json_report([issue], 1), errors=[issue.message])
        output(report if args.json else "\n".join(report["errors"] or ["Verification passed."]) + "\n")
        return int(not report["ok"])
    root = core.discover(args.root)
    reg = Registry(root)
    if cmd == "add":
        core.add(root, args.project, args.path, args.access, args.revision_mode, args.local_access)
        output({"project": args.project} if args.json else "Project added.\n")
    elif cmd == "doctor":
        checks = adapters.doctor(reg, args.agent)
        if args.json:
            output(checks)
        else:
            for name, value in checks.items():
                label = value.upper() if isinstance(value, str) else "OK" if value else "FAIL"
                print(f"{label}  {name}")
        return int(not all(v is True or v in ("hook-verified", "configured") for v in checks.values()))
    elif cmd == "status":
        return display_status(reg, args)
    elif cmd == "sync":
        output(sync.sync(reg, args.profile, args.skills_dir, args.target, args.apply,
                         args.adopt_existing, args.force))
    else:
        payload = stdin_json() if getattr(args, "stdin", False) else {}
        if cmd == "context" and args.stdin:
            if args.agent == "antigravity" and payload.get("invocationNum", 0) != 0:
                output({"injectSteps": []})
                return 0
            require(isinstance(payload.get("cwd"), str) and payload["cwd"], "Missing hook cwd.")
            args.cwd = args.cwd or payload["cwd"]
        workspace = reg.select(args.project, args.cwd)
        revision = git_ops.inspect(workspace.path, reg.projects[workspace.project]["revision_mode"])
        if cmd == "checkpoint":
            if args.stdin:
                require(not (args.status or args.verified or args.gate or args.next),
                        "Choose either JSON or checkpoint flags.")
            else:
                payload = dict(status=args.status, verified=args.verified, gates=args.gate, next=args.next)
            output(core.checkpoint(reg, workspace, payload, revision, args.if_match, args.dry_run,
                                   replace_gates=args.replace_gates, clear_gates=args.clear_gates))
        else:
            text = core.context(reg, workspace, revision, cmd == "resume", getattr(args, "full", False))
            if cmd == "resume":
                if args.copy:
                    adapters.clipboard(text)
                output(dict(context=text, estimated_tokens=core.estimate_tokens(text)) if args.json else text)
            else:
                if args.diagnose:
                    print(f"Matched {workspace.project} ({workspace.access}), {len(text.encode())} bytes.",
                          file=sys.stderr)
                output(adapters.envelope(args.agent, text, args.json))
    return 0


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", newline="\n")
    args = parser().parse_args(argv)
    try:
        return run(args)
    except Exception as error:
        message = (str(error) if isinstance(error, (BrainError, diagnostics.UsageError))
                   else "Invalid input or unavailable resource.")
        if args.json:
            result = {"error": message}
            if args.command == "checkpoint":
                result["code"] = diagnostics.failure(error, "<stdin>", "handoff").code
            output(result)
        else:
            print("Error: " + message, file=sys.stderr)
        return 2 if args.command == "check" else 1


if __name__ == "__main__":
    raise SystemExit(main())

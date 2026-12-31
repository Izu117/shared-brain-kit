"""Exercise the actual isolated launcher and scan public files."""
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path

from test_core_and_registry import KIT, Sandbox, core
from shared_brain import __version__

COMMAND = [sys.executable, "-I", "-B", "-X", "utf8", str(KIT / "brain.py")]


class PortableTests(Sandbox):
    def command(self, *args, data=b"", code=0, root=None, cwd=None):
        process = subprocess.run([*COMMAND, "--root", str(root or self.root), *map(str, args)],
                                 cwd=cwd or self.base, input=data, timeout=12, capture_output=True)
        self.assertEqual(process.returncode, code, process.stderr.decode())
        return process.stdout.decode()

    def test_unrelated_cwd_and_demo(self):
        # Use an existing temporary directory as cwd only. All I/O uses absolute kit paths.
        outside = Path(os.environ.get("TEMP") or os.environ.get("TMPDIR") or "/tmp")
        if not outside.is_dir() or outside.resolve().is_relative_to(KIT):
            outside = KIT.parent
        self.assertFalse(outside.resolve().is_relative_to(KIT))
        result = self.command("verify", root=KIT / "examples/demo-brain", cwd=outside)
        self.assertIn("passed", result)

    def test_all_commands(self):
        root = self.base / "second brain"

        def run(*args, **kwargs):
            return self.command(*args, root=root, **kwargs)

        run("init")
        run("add", "Notes", "--path", self.work)
        run("checkpoint", "--cwd", self.work, "--status", "Ready", "--gate", "Review")
        self.assertIn("Review", run("context", cwd=self.work))
        self.assertIn("Estimated tokens", run("resume", "--project", "Notes"))
        self.assertIn("NO_GIT", run("status", "--strict", "--no-color", code=2))
        run("verify")
        run("doctor", code=0 if shutil.which("git") else 1)
        target = self.base / "skills"
        run("sync", "--target", f"generic:copy:{target}")
        self.assertFalse(target.exists())
        run("sync", "--target", f"generic:copy:{target}", "--apply")
        self.assertTrue((target / "resume/SKILL.md").is_file())

    def test_hooks_and_json_checkpoint(self):
        payload = {"status": "Ready", "verified": ["OK"], "gates": ["Review"], "next": ["Read"]}
        result = self.command("checkpoint", "--stdin", "--project", "Example", data=json.dumps(payload).encode())
        self.assertEqual(json.loads(result)["sha256"], core.digest(self.file.read_bytes()))
        hook = json.dumps(dict(cwd=str(self.work))).encode()
        for agent in core.AGENTS:
            result = self.command("context", "--stdin", "--json", "--agent", agent, data=hook)
            self.assertIn("Review", str(json.loads(result)))
            self.assertNotIn(str(self.work), result)
        self.assertEqual(json.loads(self.command("context", "--agent", "antigravity", "--stdin",
                                                 data=b'{"invocationNum": 2}')), {"injectSteps": []})

    def test_checkpoint_gate_flags(self):
        cmd = ("checkpoint", "--project", "Example", "--json")
        flags = (*cmd, "--status", "Ready")
        self.command(*flags, "--gate", "Review", "--gate", "Approve")
        before = self.file.read_bytes()
        for args in ((), ("--gate", "Review"), ("--gate", "Approve", "--dry-run")):
            error = json.loads(self.command(*flags, *args, code=1))
            self.assertIn("Existing gates cannot be dropped", error["error"])
        self.command(*flags, "--clear-gates", "--replace-gates", code=2)
        error = json.loads(self.command(*flags, "--clear-gates", "--gate", "Review", code=1))
        self.assertEqual(error["error"], "Cannot combine --clear-gates with gate entries.")
        payload = b'{"status":"Ready","gates":["Review"]}'
        self.assertEqual(json.loads(self.command(*cmd, "--clear-gates", "--stdin", data=payload, code=1)), error)
        self.assertEqual(self.file.read_bytes(), before)
        self.command(*flags, "--gate", "Approve", "--gate", "Review", "--gate", "Release")
        self.assertIn(b"- Release", self.file.read_bytes())
        self.command(*cmd, "--replace-gates", "--stdin", data=payload)
        self.assertEqual(core.parse(self.file.read_bytes().decode(), "Example")[1]["gates"], "- Review")
        self.command(*flags, "--clear-gates")
        self.assertEqual(core.parse(self.file.read_bytes().decode(), "Example")[1]["gates"], "")

    def test_doctor_status_and_exit(self):
        success = 0 if shutil.which("git") else 1
        self.local.write_text(self.reg.local + "\n[adapters]\nclaude=true\ngeneric=true\n", encoding="utf8")
        report = self.command("doctor", code=success)
        self.assertIn("OK  python", report)
        self.assertIn("HOOK-VERIFIED  adapter claude", report)
        self.assertIn("CONFIGURED  adapter generic", report)
        checks = json.loads(self.command("doctor", "--agent", "claude", "--json", code=success))
        self.assertIs(checks["python"], True)
        self.assertEqual(checks["adapter claude"], "hook-verified")
        self.assertNotIn("adapter generic", checks)
        self.file.unlink()
        self.assertIn("FAILED  adapter claude", self.command("doctor", "--agent", "claude", code=1))
        self.local.write_text('[adapters]\ncodex=false\nclaude=true\nclaude_path="../missing"\n')
        checks = json.loads(self.command("doctor", "--json", code=1))
        self.assertEqual(checks["adapter codex"], "failed")
        self.assertEqual(checks["adapter claude"], "failed")
        self.command("doctor", "--agent", "codex", code=1)
        self.command("doctor", "--agent", "claude", code=1)
        checks = json.loads(self.command("doctor", "--agent", "antigravity", "--json", code=success))
        self.assertEqual(checks["adapter antigravity"], "configured")
        self.local.write_text('[[workspaces.Example]]\npath="../missing"\naccess="write"\n')
        self.assertIn("FAIL  workspace 1", self.command("doctor", code=1))

    def test_stdin_limits(self):
        self.command("context", "--stdin", data=b"a" * 65537, code=1)
        with subprocess.Popen([*COMMAND, "--root", str(self.root), "context", "--stdin"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                self.assertEqual(proc.wait(timeout=7), 1)
                self.assertIn(b"timed out", proc.stderr.read())
            finally:
                if proc.poll() is None:
                    proc.kill()

    def test_cli_budget_and_redacted_errors(self):
        self.file.write_bytes(("## Gates\n" + "\u20ac" * 900).encode())
        text = self.command("context", "--project", "Example")
        self.assertLessEqual(len(text.encode()), 1024)
        self.assertIn(core.MARKER, text)
        value = "password" + "=hidden"
        error = self.command("checkpoint", "--status", value, "--project", "Example", "--json", code=1)
        self.assertNotIn("hidden", error)
        self.assertIn("error", json.loads(error))

    def test_package_and_matrix(self):
        project = tomllib.loads((KIT / "pyproject.toml").read_text(encoding="utf8"))["project"]
        self.assertEqual(project["scripts"]["brain"], "shared_brain.cli:main")
        self.assertEqual(project["dynamic"], ["version"])
        metadata = tomllib.loads((KIT / "pyproject.toml").read_text(encoding="utf8"))
        self.assertEqual(metadata["tool"]["setuptools"]["dynamic"]["version"]["attr"],
                         "shared_brain.__version__")
        self.assertEqual(self.command("--version").strip(), __version__)
        self.assertEqual(project["scripts"]["shared-brain-kit"], project["scripts"]["brain"])
        self.assertEqual(project["license-files"], ["LICENSE"])
        self.assertEqual(project["requires-python"], ">=3.11")
        self.assertEqual(project["dependencies"], [])
        self.assertEqual(project["license"], "MIT")
        workflow = (KIT / ".github/workflows/test.yml").read_text(encoding="utf8")
        for item in ("windows-latest", "ubuntu-latest", "macos-latest", "3.11", "3.12",
                     "actions/checkout@v5", "actions/setup-python@v6",
                     "-I -B -X utf8 -m unittest discover", "examples/demo-brain verify",
                     "examples/cross-agent-relay/relay_demo.py", "pip install .",
                     "venv.create(env, with_pip=True)", '"pip", "install", "."',
                     "Scripts/brain.exe", "bin/brain", '[brain, "--root"', "cwd=work",
                     'run("--version").strip() ==', 'gate in run("context")',
                     "Estimated tokens", "Snapshot SHA-256", 'run("status", "--no-color")',
                     '("claude", "codex", "antigravity")', 'run("doctor", "--agent", agent, "--json")',
                     'checks["adapter " + agent] == "hook-verified"'):
            self.assertIn(item, workflow)
        for command in ("init", "add", "checkpoint", "context", "resume", "status", "verify", "doctor"):
            self.assertIn(f'run("{command}"', workflow)


class PrivacyTests(unittest.TestCase):
    # Check the candidate letter in context to exclude (?i:\b...) and [\w:/].
    machine = re.compile(r"(?i)(?<!\w)[a-z](?<!\(\?[ailmsux])(?<!\[\\w):[\\/](?!/)|"
                         r"/(?:users|home)/[^/\s]+|"
                         r"[\w.+-]+(?:@|%40)[\w.-]+\.[a-z]{2,}|"
                         r"-----BEGIN [A-Z ]*PRIVATE KEY-----|"
                         r"(?:gh[pousr]_|sk-|github_pat_|glpat-|AKIA|xoxb-)[\w-]{16,}")

    def test_drive_paths_and_regex_syntax(self):
        self.assertIsNone(self.machine.search(r"(?i:\bword)"))
        self.assertIsNone(self.machine.search(r"(?<![\w:/])"))
        for drive in "CDGiw":
            for separator in ("\\", "/"):
                with self.subTest(drive=drive, separator=separator):
                    self.assertIsNotNone(self.machine.search(f'"{drive}:{separator}sample"'))

    def test_absolute_path_tokens_preserve_markdown_and_prose(self):
        detector = core.Privacy()
        paths = ["Z" + r":\work\repo", "z" + ":/work/repo", r"\\" + r"server\share\repo",
                 "/" + "Users/example/repo", "/" + "home/example/repo", "/" + "tmp/demo"]
        for path in paths:
            with self.subTest(path=path):
                self.assertIsNotNone(core.ABSOLUTE.fullmatch(path))
                self.assertEqual(detector.redact(f"See `{path}` and [repo]({path}) then /resume"),
                                 "See `[REDACTED]` and [repo]([REDACTED]) then /resume")
                self.assertEqual(detector.redact(f"Open {path} for details."), "Open [REDACTED] for details.")

    def test_commands_routes_and_urls_are_not_paths(self):
        for token in ("/resume", "/compact", "/help", "/v1", "/homepage", "/tmp-info",
                      "https://example.invalid/v1", "docs/tmp/example", "projects/Example.md"):
            self.assertIsNone(core.ABSOLUTE.search(token), token)

    def test_sensitive_families(self):
        detector = core.Privacy()
        values = [prefix + "Z" * (36 if prefix == "npm_" else 32) for prefix in (
            "sk-", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_", "glpat-",
            "npm_", "AIza", "xoxb-", "sk_live_", "rk_live_", "whsec_", "pypi-AgE")]
        values.extend(prefix + "Z" * 16 for prefix in ("AKIA", "ASIA"))
        for safe in ("gh-action-pypi-publish", "ASIA-Pacific"):
            self.assertFalse(detector.sensitive(safe))
        values.extend(key + ' = "synthetic value"' for key in (
            "password", "passwd", "pwd", "passphrase", "api_key", "client_secret", "access_token",
            "refresh_token", "auth_token", "authorization", "secret_access_key"))
        values.extend(["Bearer" + " synthetic1", "Basic" + " synthetic1", "eyJ" + "abc.def.xyz",
                       "https://" + "name:example" + "@host.invalid", "synthetic" + "@example.invalid",
                       "synthetic" + "%40example.invalid", "-----BEGIN " + "PRIVATE KEY-----\nvalue",
                       "/" + "home/example/work", "Z" + ":\\example\\work"])
        for value in values:
            with self.subTest(prefix=value[:3]):
                self.assertTrue(detector.sensitive(value))
                self.assertNotIn(value, detector.redact(value))

    def test_scan_public_tree(self):
        visited = set()
        files = subprocess.check_output(
            ["git", "ls-files", "-z"], cwd=KIT)
        for filename in files.decode().split("\0"):
            if not filename:
                continue
            path = KIT / filename
            name = path.name
            if path.relative_to(KIT).as_posix() in {
                "assets/demo.gif", "assets/demo.mp4", "assets/social-preview.png",
                "assets/favicon.ico",
            }:
                # Scan printable metadata without mistaking random compressed
                # bytes for three-character drive prefixes.
                data = path.read_bytes().decode("utf8", errors="replace")
                text = "\n".join(re.findall(r"[^\x00-\x1f\x7f\ufffd]{6,}", data))
            else:
                text = path.read_text(encoding="utf8")
            self.assertFalse(self.machine.search(text), path.relative_to(KIT))
            self.assertNotIn(str(KIT), text)
            self.assertNotIn(str(Path.home()), text)
            self.assertNotEqual(name, "workspaces.local.toml")
            visited.add(path.relative_to(KIT))
        self.assertIn(Path("README.md"), visited)
        self.assertGreaterEqual(len(visited), 28)

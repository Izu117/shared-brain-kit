"""Cross-command diagnostics, privacy, and hardening regressions."""
import base64
import json
import os
import subprocess
import time
from pathlib import Path

import test_git_and_status
from unittest import mock

from test_core_and_registry import Sandbox, core
from test_portability_and_privacy import COMMAND
from shared_brain import git_ops


class Checks(Sandbox):
    def cli(self, *args, data=b"", code=1, cwd=None):
        result = subprocess.run([*COMMAND, *map(str, args), "--json"], input=data,
                                cwd=cwd or self.root, capture_output=True, timeout=12,
                                env=dict(os.environ, SHARED_BRAIN_HOME=str(self.work)))
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertFalse(result.stderr)
        return result.stdout

    def test_order_and_reproducibility(self):
        secret = "ghp_" + "Z" * 36
        for newline in ("\r\n", "\n"):
            data = newline.join(["a" * 5000, secret] + ["x"] * 59).encode()
            self.file.write_bytes(data)
            args = ("check", "projects/Example.md", "handoffs/Example.md")
            raw = self.cli(*args)
            self.assertNotIn(secret.encode(), raw)
            self.assertEqual(raw, self.cli(*args))
            self.assertEqual(self.file.read_bytes(), data)
            report = json.loads(raw)
            self.assertEqual(report["summary"], {"files": 2, "errors": 3})
            self.assertEqual([(i["code"], i["line"]) for i in report["diagnostics"]],
                             [("SIZE_BYTES", None), ("SIZE_LINES", 61), ("PRIVACY", 2)])
            self.assertEqual(report["diagnostics"][-1]["rule"], "secret_or_email")
            verified = json.loads(self.cli("--root", ".", "verify"))
            self.assertEqual(verified["diagnostics"], report["diagnostics"])
            self.assertEqual(verified["errors"], ["Example: invalid, sensitive or missing handoff"])

    def test_usage_and_stdin(self):
        for args in ((), ("--stdin",), ("a", "b", "--against", "c"), ("--stdin", "a")):
            self.assertIn("error", json.loads(self.cli("check", *args, code=2)))
        args = ("check", "--kind", "handoff", "--stdin")
        data = b'+++\nschema=1\nproject="Example"\n+++\n'
        self.cli(*args, data=data, code=0)
        for value, expected in ((b"\xff", "PARSE"), (data[:12], "PARSE"),
                                (b"x" * 70000, "SIZE_BYTES")):
            first = json.loads(self.cli(*args, data=value))["diagnostics"][0]
            self.assertEqual((first["path"], first["code"]), ("<stdin>", expected))

    def test_ancestor_policy_and_auto(self):
        self.config.write_text(self.reg.raw.replace("forbidden_patterns = []",
                                                   'forbidden_patterns = ["blocked"]'))
        self.file.write_bytes(b"first\nblocked\n")
        issue = json.loads(self.cli("check", self.file))["diagnostics"][0]
        self.assertEqual((issue["rule"], issue["line"]), ("custom", 2))
        path = self.root / "Other.md"
        path.write_bytes(b"nothing")
        self.assertEqual(json.loads(self.cli("check", path))["diagnostics"][0]["code"], "SCHEMA")
        path.write_bytes(b'+++\nschema=1\nproject="Other"\n+++\n')
        self.cli("check", path, code=0)

    def test_gates(self):
        baseline = self.root / "baseline"
        baseline.write_text("## Gates\n* Cafe\u0301\n", encoding="utf8")
        args = ("check", self.file, "--against", baseline)
        self.assertEqual(json.loads(self.cli(*args))["diagnostics"][0]["code"], "GATE_LOSS")
        self.file.write_text("## Gates\n- Added\n- Café\n", encoding="utf8")
        self.cli(*args, code=0)
        baseline.unlink()
        self.assertEqual(json.loads(self.cli(*args))["diagnostics"][0]["code"], "MISSING")

    def test_index_and_broken_registry(self):
        (self.root / "BRAIN_INDEX.md").unlink()
        self.assertEqual(json.loads(self.cli("check", "brain.toml"))["diagnostics"][0]["code"],
                         "INDEX_DRIFT")
        for data, code in ((b"[", "PARSE"), (b"schema_version=true", "SCHEMA")):
            self.config.write_bytes(data)
            report = json.loads(self.cli("verify", "--root", "."))
            self.assertEqual(report["diagnostics"][0]["code"], code)

    def test_oversized_invalid_utf8(self):
        report = json.loads(self.cli("check", "--stdin", "--kind", "project",
                                     data=b"x" * 3000 + b"\xff"))
        self.assertEqual([d["code"] for d in report["diagnostics"]], ["SIZE_BYTES", "PARSE"])

    def test_config_and_usage(self):
        self.config.write_bytes(b"schema_version=1\n[privacy]\nforbidden_patterns=['[']\n")
        issue = json.loads(self.cli("check", self.file))["diagnostics"][0]
        self.assertEqual((issue["code"], issue["path"]), ("SCHEMA", "brain.toml"))
        self.assertIn("error", json.loads(self.cli("check", "brain.toml", "--against-head", code=2)))

    def test_link_and_missing(self):
        self.link(self.file.parent, self.root / "alias")
        report = json.loads(self.cli("check", "alias/Example.md", "missing"))
        self.assertEqual([i["code"] for i in report["diagnostics"]], ["PATH_SAFETY", "MISSING"])

    def test_checkpoint_json_codes(self):
        args = ("checkpoint", "--root", ".", "--project", "Example", "--status", "Done")
        self.assertEqual(json.loads(self.cli(*args, "--if-match", "0" * 64))["code"], "CONFLICT")
        with core.exclusive(self.file.parent / ".Example.lock"):
            self.assertEqual(json.loads(self.cli(*args))["code"], "LOCKED")

    def test_header_and_row_isolation(self):
        core.add(self.root, "Second", None, "write", "head")
        reg = core.Registry(self.root)
        for header in ('schema=1', 'schema=1\nproject=4', 'schema=true\nproject="Example"',
                       'schema=1.0\nproject="Example"'):
            self.file.write_bytes(f"+++\n{header}\n+++\n".encode())
            with self.assertRaises(core.BrainError) as ctx:
                core.parse(self.file.read_text(), "Example")
            self.assertEqual(ctx.exception.code, "SCHEMA")
            self.assertEqual([row["status"] for row in git_ops.rows(reg)], ["MISSING", "NO_GIT"])

    def test_round_trip(self):
        core.add(self.root, "Gates", None, "write", "head")
        reg = core.Registry(self.root)
        ws = reg.select("Gates")
        payload = dict(status="Next: waiting", verified=["Gates: example"],
                       gates=["Status: review"], next=["Verified: example"])
        result = core.checkpoint(reg, ws, payload, git_ops.Revision())
        data = reg.file(result["path"])
        self.assertEqual((result["bytes"], result["lines"]), (len(data), len(data.decode().splitlines())))
        fields = core.parse(data.decode(), "Gates")[1]
        for key, value in payload.items():
            self.assertEqual(fields[key], "- " + (value if key == "status" else value[0]))
        for char in "\u2028\u2029":
            with self.assertRaises(core.BrainError):
                core.normalize({"status": "test" + char}, reg.privacy)

    def test_repair_reloads_registry_under_lock(self):
        core.add(self.root, "New", None, "write", "head")
        index = self.root / "BRAIN_INDEX.md"
        expected = index.read_bytes()
        index.write_bytes(b"drift")
        original = core.Registry

        def reload(root):
            self.assertTrue((root / ".brain-registry.lock").is_file())
            return original(root)

        with mock.patch.object(core, "Registry", side_effect=reload):
            self.assertEqual(self.reg.verify(True), [])
        self.assertEqual(index.read_bytes(), expected)

    def test_token_boundaries(self):
        detector = core.Privacy()
        for value in ("task-manager", "risk-assessment", "disk_cleanup", "npm_config",
                      "Basic support added", "bearer tokens", "npm_" + "a" * 35,
                      "Bearer " + "a" * 7 + "b", "Basic " + "a" * 6 + "1"):
            self.assertFalse(detector.sensitive(value))
        for value in ("sk-" + "x" * 24, "npm_" + "a" * 36, "ghp_" + "a" * 36,
                      "Basic " + base64.b64encode(b"user" + b":pass").decode(),
                      "Bearer " + ".".join(["eyJ" + "a" * 12] * 3),
                      "Bearer " + "a" * 7 + "1", "Basic " + "a" * 7 + "=",
                      "password" + ": x", "-----BEGIN " + "PRIVATE KEY-----",
                      "https://" + "u:p" + "@host", "sample" + "@example.invalid"):
            self.assertTrue(detector.sensitive(value))
            self.assertNotIn(value, detector.redact(value))

    def test_standalone_brain_stdin(self):
        args = ("check", "--stdin", "--kind", "brain")
        self.cli(*args, data=self.reg.raw.encode(), cwd=self.work, code=0)
        (self.work / "workspaces.local.toml").write_bytes(b"[")
        (self.work / "BRAIN_INDEX.md").write_bytes(b"drift")
        self.cli(*args, data=self.reg.raw.encode(), cwd=self.work, code=0)
        for data, code in ((b"[", "PARSE"), (b"schema_version=2", "SCHEMA")):
            report = json.loads(self.cli(*args, data=data, cwd=self.work))
            self.assertEqual(report["diagnostics"][0]["code"], code)
        report = json.loads(self.cli("--root", self.work, *args, data=self.reg.raw.encode()))
        self.assertEqual(report["diagnostics"][0]["code"], "PARSE")

    def test_bare_filename_and_shared_findings(self):
        for folder in ("handoffs", "projects"):
            directory = self.root / folder
            (directory / "Demo.md").write_bytes(b"headerless")
            self.cli("check", "Demo.md", cwd=directory, code=0)
        (self.root / "BRAIN_INDEX.md").write_bytes(b"drift")
        report = json.loads(self.cli("check", "brain.toml", "BRAIN_INDEX.md"))
        self.assertEqual(report["summary"], dict(files=2, errors=1))
        self.assertEqual([d["code"] for d in report["diagnostics"]], ["INDEX_DRIFT"])

    def test_privacy_cli_and_text(self):
        args = ("check", "--stdin", "--kind", "project")
        detector = core.Privacy()
        for prefix in ("DB_PASSWORD", "MYSQL_PWD", "file:///" + "home/alice", "file:///" + "C:"):
            suffix = "/private-file" if prefix.startswith("file") else "=" + "synthetic-value"
            value = prefix + suffix
            self.assertNotIn(suffix, detector.redact(value))
            report = self.cli(*args, data=value.encode())
            self.assertNotIn(suffix.encode(), report)
            self.assertEqual(json.loads(report)["diagnostics"][0]["code"], "PRIVACY")
        self.cli(*args, data=b"gh-action-pypi-publish ASIA-Pacific", code=0)
        proc = subprocess.run([*COMMAND, *args], input=b"ok\nDB_PASSWORD" + b"=synthetic",
                              cwd=self.work, capture_output=True, timeout=10)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout, b"<stdin>:2: PRIVACY secret_or_email\nChecked 1 file: 1 error.\n")

    def test_long_word_bounded(self):
        start = time.monotonic()
        report = json.loads(self.cli("check", "--stdin", "--kind", "project", data=b"a" * 65536))
        self.assertEqual([d["code"] for d in report["diagnostics"]], ["SIZE_BYTES"])
        self.assertLess(time.monotonic() - start, 5)

    def test_any_module_imports_first(self):
        package = Path(core.__file__).parent
        for name in sorted(p.stem for p in package.glob("*.py") if not p.stem.startswith("__")):
            code = f"import sys; sys.path.insert(0, sys.argv[1]); import shared_brain.{name}"
            proc = subprocess.run([COMMAND[0], "-I", "-B", "-c", code, str(package.parent)],
                                  capture_output=True, timeout=10)
            self.assertEqual(proc.returncode, 0, (name, proc.stderr))

    def test_unc_before_filesystem(self):
        for cwd in (r"\\host\share", "//host/share"):
            with mock.patch.object(Path, "resolve") as resolve, mock.patch.object(Path, "stat") as stat:
                with self.assertRaises(core.BrainError) as error:
                    self.reg.select("Example", cwd)
                self.assertEqual(error.exception.code, "PATH_SAFETY")
                resolve.assert_not_called()
                stat.assert_not_called()
            report = json.loads(self.cli("--root", ".", "resume", "--cwd", cwd))
            self.assertEqual(report["error"], "Unregistered network path.")

    git = test_git_and_status.RepositoryTests.git

    def test_against_head_cli(self):
        self.env = git_ops.Git(self.work, 0).env
        self.git("init", "--quiet", "--initial-branch=main", "--object-format=sha1")
        args = ("check", "--kind", "handoff", "--against-head")
        path = self.work / "Demo.md"
        path.write_bytes(b"## Gates\n")
        self.cli(*args, path, code=0)
        test_git_and_status.RepositoryTests.snapshot(self, path.name, b"## Gates\n- Hold\n")
        path.write_bytes(b"## Gates\n")
        self.assertEqual(json.loads(self.cli(*args, path))["diagnostics"][0]["code"], "GATE_LOSS")
        other = self.work / "untracked.md"
        other.write_bytes(b"new")
        self.cli(*args, other, code=0)
        outside = self.work / ".git/outside.md"
        outside.write_bytes(b"no work tree")
        self.assertEqual(json.loads(self.cli(*args, outside))["diagnostics"][0]["code"], "MISSING")
        for ref in ("refs/heads/main", "HEAD"):
            (self.work / ".git" / ref).write_bytes(b"broken\n")
            with self.assertRaises(core.BrainError) as error:
                git_ops.head_blob(path)
            self.assertEqual(error.exception.code, "IO")
            self.assertIn("error", json.loads(self.cli(*args, path, code=2)))

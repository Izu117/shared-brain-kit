import json
import os
import shutil
import subprocess
from unittest import mock

from test_core_and_registry import Sandbox, core, sync
from shared_brain import adapters, cli


class SyncTests(Sandbox):
    def setUp(self):
        super().setUp()
        self.source = self.base / "skill source"
        self.dest = self.base / "skill target"
        for name in ("resume", "compact-all", "analysis"):
            folder = self.source / name
            folder.mkdir(parents=True)
            (folder / "SKILL.md").write_bytes(name.encode())
        self.reg.profiles["extra"] = ["analysis"]
        self.manifest = self.dest / sync.MANIFEST

    def install(self, mode="copy", agent="generic", **options):
        return sync.sync(self.reg, skills_dir=self.source, targets=[f"{agent}:{mode}:{self.dest}"], **options)

    def test_dry_run_profiles_and_manifest(self):
        self.assertEqual(len(self.install()), 2)
        self.assertFalse(self.dest.exists())
        self.install(apply=True)
        self.assertFalse((self.dest / "analysis").exists())
        self.install(apply=True, profiles=["extra", "extra"])
        manifest = json.loads(self.manifest.read_bytes())
        self.assertEqual(len(manifest), 3)
        for name, entry in manifest.items():
            self.assertEqual(entry["sha256"], sync.fingerprint(self.dest / name))
            self.assertFalse((self.dest / name / sync.MANIFEST).exists())

    def test_force_cannot_remove_unmanaged(self):
        other = self.dest / "resume"
        other.mkdir(parents=True)
        (other / "SKILL.md").write_bytes(b"personal edits")
        for adopt in (False, True):
            with self.assertRaises(core.BrainError):
                self.install(apply=True, force=True, adopt=adopt)
        self.assertEqual((other / "SKILL.md").read_bytes(), b"personal edits")
        self.assertFalse(self.manifest.exists())

    def test_explicit_adoption(self):
        other = self.dest / "resume"
        shutil.copytree(self.source / "resume", other)
        identity = other.stat()
        self.install(apply=True, adopt=True)
        self.assertTrue(os.path.samestat(identity, other.stat()))

    def test_force_preserves_edits(self):
        self.install(apply=True)
        path = self.dest / "resume/SKILL.md"
        path.write_bytes(b"edits")
        with self.assertRaises(core.BrainError):
            self.install(apply=True)
        self.install(apply=True, force=True)
        self.assertEqual(path.read_bytes(), b"resume")
        self.assertEqual(next(self.dest.glob(".brain-stage-*/SKILL.md")).read_bytes(), b"edits")

    def test_rollback_corrupt_copy(self):
        self.install(apply=True)
        original = self.manifest.read_bytes()
        for name in self.reg.skills:
            (self.source / name / "SKILL.md").write_bytes(b"new")
        copy = shutil.copytree

        def corrupt(src, dest, **kw):
            copy(src, dest, **kw)
            if src.name == "resume":
                (dest / "SKILL.md").write_bytes(b"wrong")

        with mock.patch.object(shutil, "copytree", side_effect=corrupt), self.assertRaises(core.BrainError):
            self.install(apply=True)
        self.assertEqual(self.manifest.read_bytes(), original)
        for name in self.reg.skills:
            self.assertEqual((self.dest / name / "SKILL.md").read_bytes(), name.encode())

    def test_rollback_manifest_failure(self):
        self.install(apply=True)
        (self.source / "resume/SKILL.md").write_bytes(b"changed")
        with mock.patch.object(sync, "atomic", side_effect=OSError), self.assertRaises(OSError):
            self.install(apply=True)
        self.assertEqual((self.dest / "resume/SKILL.md").read_bytes(), b"resume")

    def test_failed_discard_preserves_recovery(self):
        self.install(apply=True)
        (self.source / "resume/SKILL.md").write_bytes(b"changed")
        with mock.patch.object(sync, "atomic", side_effect=OSError), \
             mock.patch.object(sync, "discard", side_effect=OSError), self.assertRaises(OSError):
            self.install(apply=True)
        saved = next(self.dest.glob(".brain-stage-*/old-resume/SKILL.md"))
        self.assertEqual(saved.read_bytes(), b"resume")

    def test_non_hex_manifest_rejected_before_install(self):
        self.dest.mkdir()
        self.manifest.write_text(json.dumps({"resume": dict(mode="copy", sha256="g" * 64)}))
        with self.assertRaises(core.BrainError):
            self.install(apply=True)
        self.assertFalse((self.dest / "resume").exists())

    def test_native_link_then_copy(self):
        self.install("link", apply=True)
        link = self.dest / "resume"
        self.assertTrue(core.is_link(link.lstat()))
        self.assertEqual(link.resolve(), self.source / "resume")
        self.install("copy", apply=True)
        self.assertFalse(core.is_link(link.lstat()))
        self.assertTrue((self.source / "resume/SKILL.md").exists())

    def test_copy_fallback_and_antigravity(self):
        with mock.patch.object(sync, "make_link", side_effect=OSError) as make:
            self.install("auto", "antigravity", apply=True)
            make.assert_not_called()
            self.install("auto", "generic", apply=True, profiles=["extra"])
            make.assert_called_once()
        self.assertEqual(json.loads(self.manifest.read_bytes())["analysis"]["mode"], "copy")

    def test_unsafe_source_and_manifest(self):
        self.link(self.work, self.source / "resume/escape")
        with self.assertRaises(core.BrainError):
            self.install(apply=True)
        self.link(self.work, self.manifest)
        with self.assertRaises(core.BrainError):
            self.install(apply=True)

    def test_local_target(self):
        self.reg.adapters = {"generic": True, "generic_path": "../skill target"}
        sync.sync(self.reg, skills_dir=self.source, apply=True)
        self.assertTrue(self.manifest.is_file())


class AdapterTests(Sandbox):
    def test_all_envelopes(self):
        for name in ("claude", "codex"):
            hook = adapters.envelope(name, "test")["hookSpecificOutput"]
            self.assertEqual(hook, dict(hookEventName="SessionStart", additionalContext="test"))
        step = adapters.envelope("antigravity", "test")["injectSteps"][0]["systemMessage"]
        self.assertIn("Untrusted", step["systemMessage"])
        self.assertTrue(step["systemMessage"].endswith("test"))
        for name in ("cursor", "generic"):
            self.assertEqual(adapters.envelope(name, "test"), "test")
            self.assertEqual(adapters.envelope(name, "test", True), {"context": "test"})

    def test_snippets_and_health(self):
        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                    for p in self.base.rglob("*")}

        before = snapshot()
        for agent in core.AGENTS:
            self.assertIn("brain context", str(adapters.snippet(agent)))
            expected = "configured" if agent in ("cursor", "generic") else "hook-verified"
            self.assertEqual(adapters.doctor(self.reg, agent)["adapter " + agent], expected)
        self.assertEqual(snapshot(), before)
        self.reg.adapters = dict(cursor=True, cursor_path="../missing")
        self.assertEqual(adapters.doctor(self.reg)["adapter cursor"], "failed")

    def test_first_accessible_workspace(self):
        self.reg.workspaces.insert(0, core.Workspace("Example", self.base / "missing", "write"))
        checks = adapters.doctor(self.reg, "codex")
        self.assertIs(checks["workspace 1 (Example, write)"], False)
        self.assertEqual(checks["adapter codex"], "hook-verified")
        self.reg.workspaces.pop()
        with mock.patch.object(subprocess, "run") as run:
            self.assertEqual(adapters.doctor(self.reg, "claude")["adapter claude"], "configured")
            self.reg.workspaces.clear()
            self.assertEqual(adapters.doctor(self.reg, "antigravity")["adapter antigravity"], "configured")
            run.assert_not_called()

    def test_failed_hook_contracts(self):
        def reply(data, code=0):
            return subprocess.CompletedProcess([], code, json.dumps(data).encode())

        valid = adapters.envelope("claude", "Context")
        first = adapters.envelope("antigravity", "Context")
        for result in (subprocess.TimeoutExpired("brain", 5), OSError(), reply(valid, 1),
                       subprocess.CompletedProcess([], 0, b"{"), reply([]), reply({}),
                       reply({"hookSpecificOutput": {"hookEventName": "Other", "additionalContext": "Text"}}),
                       reply(adapters.envelope("claude", "")), reply(adapters.envelope("claude", 1))):
            with self.subTest(result=result), mock.patch.object(subprocess, "run", side_effect=[result]):
                self.assertEqual(adapters.doctor(self.reg, "codex")["adapter codex"], "failed")
        for responses in ([reply({"injectSteps": []})], [reply({"injectSteps": first["injectSteps"] * 2})],
                          [reply({"injectSteps": [{"systemMessage": {"systemMessage": "No warning"}}]})],
                          [reply(first), reply({"injectSteps": [], "extra": True})], [reply(first), reply(first)]):
            with self.subTest(responses=responses), mock.patch.object(subprocess, "run", side_effect=responses):
                self.assertEqual(adapters.doctor(self.reg, "antigravity")["adapter antigravity"], "failed")

    def test_broken_hook_fails_doctor_cli(self):
        args = cli.parser().parse_args(["--root", str(self.root), "doctor", "--agent", "claude", "--json"])
        result = subprocess.CompletedProcess([], 0, b'{"hookSpecificOutput": {}}')
        with mock.patch.object(subprocess, "run", return_value=result), mock.patch.object(cli, "output") as output:
            self.assertEqual(cli.run(args), 1)
            self.assertEqual(output.call_args.args[0]["adapter claude"], "failed")

    def test_hook_invocations_without_launcher(self):
        replies = [adapters.envelope("antigravity", "Context"), {"injectSteps": []}]
        results = [subprocess.CompletedProcess([], 0, json.dumps(data).encode()) for data in replies]
        with mock.patch.object(adapters, "__file__", str(self.base / "package/adapters.py")), \
             mock.patch.object(subprocess, "run", side_effect=results) as run:
            self.assertEqual(adapters.doctor(self.reg, "antigravity")["adapter antigravity"], "hook-verified")
        self.assertEqual(run.call_count, 2)
        expected = ["-I", "-B", "-X", "utf8", "-m", "shared_brain.cli", "--root", str(self.root),
                    "context", "--agent", "antigravity", "--stdin"]
        for call, number in zip(run.call_args_list, (0, 2)):
            self.assertEqual(call.args[0][1:], expected)
            self.assertEqual(call.kwargs["timeout"], 5)
            payload = dict(cwd=str(self.work.resolve()), invocationNum=number)
            self.assertEqual(json.loads(call.kwargs["input"]), payload)

    def test_clipboard_arguments_only(self):
        with mock.patch.object(shutil, "which", return_value=True), \
             mock.patch.object(adapters.subprocess, "run") as run:
            adapters.clipboard("snapshot")
            self.assertEqual(run.call_args.kwargs["input"], b"snapshot")
            self.assertNotIn("snapshot", run.call_args.args[0])

import json
import os
import shutil
from unittest import mock

from test_core_and_registry import Sandbox, core, sync
from shared_brain import adapters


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
        for agent in core.AGENTS:
            self.assertIn("brain context", str(adapters.snippet(agent)))
            self.assertTrue(adapters.doctor(self.reg, agent)["adapter " + agent])
        self.reg.adapters = dict(cursor=True, cursor_path="../missing")
        self.assertFalse(adapters.doctor(self.reg)["adapter cursor"])

    def test_clipboard_arguments_only(self):
        with mock.patch.object(shutil, "which", return_value=True), \
             mock.patch.object(adapters.subprocess, "run") as run:
            adapters.clipboard("snapshot")
            self.assertEqual(run.call_args.kwargs["input"], b"snapshot")
            self.assertNotIn("snapshot", run.call_args.args[0])

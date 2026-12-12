"""Shared isolated test fixture and registry regressions."""
import os
import sys
import shutil
import uuid
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))

from shared_brain import core, sync
from shared_brain.adapters import doctor


class Sandbox(unittest.TestCase):
    @staticmethod
    def writable_retry(function, path, error):
        # Git creates read-only loose objects on Windows.
        if os.name != "nt" or not isinstance(error[1], PermissionError):
            raise error[1]
        os.chmod(path, 0o600)
        function(path)

    def setUp(self):
        self.base = KIT / (".brain-test-" + uuid.uuid4().hex[:12])
        self.base.mkdir()
        self.addCleanup(shutil.rmtree, self.base, onerror=self.writable_retry)
        self.root = self.base / "brain"
        self.work = self.base / "workspace"
        self.work.mkdir()
        core.initialize(self.root)
        core.add(self.root, "Example", self.work, "write", "head")
        self.local = self.root / "workspaces.local.toml"
        self.config = self.root / "brain.toml"
        self.file = self.root / "handoffs/Example.md"
        self.reg = core.Registry(self.root)

    def link(self, source, dest):
        sync.make_link(source, dest)
        self.addCleanup(sync.discard, dest)


class RegistryTests(Sandbox):
    def test_discovery_order(self):
        cfg = self.base / "config.toml"
        cfg.write_text('brain_root = "workspace"', encoding="utf8")
        with mock.patch.object(core, "config_file", return_value=cfg), \
             mock.patch.dict(os.environ, SHARED_BRAIN_HOME=str(self.base)):
            self.assertEqual(core.discover(self.root), self.root)
            self.assertEqual(core.discover(), self.base)
            del os.environ["SHARED_BRAIN_HOME"]
            self.assertEqual(core.discover(), self.work)
            cfg.unlink()
            with mock.patch.object(Path, "cwd", return_value=self.root):
                self.assertEqual(core.discover(), self.root)

    def test_platform_config(self):
        with mock.patch.dict(os.environ, APPDATA=str(self.base), XDG_CONFIG_HOME=str(self.base)):
            for platform, suffix in [("linux", "shared-brain/config.toml"),
                                     ("darwin", "Library/Application Support/SharedBrain/config.toml"),
                                     ("win32", "SharedBrain/config.toml")]:
                with mock.patch.object(sys, "platform", platform), mock.patch.object(Path, "home", return_value=self.base):
                    self.assertEqual(core.config_file(), self.base / suffix)

    def test_index_portability_and_repair(self):
        core.add(self.root, "A", None, "read-only", "content")
        index = self.root / "BRAIN_INDEX.md"
        expected = index.read_bytes()
        self.assertEqual(expected.splitlines()[4:], [
            b"| Project | State | Access | Revision | Snapshot | Card |",
            b"| --- | --- | --- | --- | --- | --- |",
            b"| A | active | read-only | content | [Snapshot](handoffs/A.md) | [Card](projects/A.md) |",
            b"| Example | active | write | head | [Snapshot](handoffs/Example.md) | [Card](projects/Example.md) |",
        ])
        self.assertNotIn(b"\r", expected)
        self.assertNotIn(str(self.base).encode(), expected + self.config.read_bytes())
        self.local.write_text('[[workspaces.Example]]\npath = "../workspace"\naccess = "read-only"\n')
        reg = core.Registry(self.root)
        self.assertEqual(reg.index(), expected)
        self.assertEqual(reg.select(cwd=self.work).access, "read-only")
        index.write_bytes(expected.replace(b"\n", b"\r\n"))
        self.assertTrue(reg.verify())
        self.assertFalse(reg.verify(repair=True))
        self.assertEqual(index.read_bytes(), expected)

    def test_readonly_cannot_escalate(self):
        self.config.write_text(self.config.read_text().replace('"write"', '"read-only"'))
        self.assertEqual(core.Registry(self.root).select(cwd=self.work).access, "read-only")
        self.config.write_text(self.config.read_text().replace('"active"', '"archived"').replace('"read-only"', '"write"'))
        self.assertEqual(core.Registry(self.root).select("Example").access, "read-only")

    def test_private_option_requires_boolean_and_registry_stays_portable(self):
        option = "allow_absolute_paths = false"
        self.assertIn(option, self.reg.raw)
        for invalid in ('"true"', '"false"', "1"):
            self.config.write_text(self.reg.raw.replace(option, "allow_absolute_paths = " + invalid))
            with self.assertRaises(core.BrainError):
                core.Registry(self.root)
        private = self.reg.raw.replace(option, "allow_absolute_paths = true")
        for value in ("Z" + r":\work\repo", r"\\" + r"server\share\repo",
                      "/" + "home/example/repo", "synthetic" + "@example.invalid"):
            self.config.write_text(private + "\n# " + value + "\n")
            self.assertEqual(core.Registry(self.root).verify(), ["Sensitive registry content"])

    def test_deepest_and_ambiguous(self):
        child = self.work / "nested"
        child.mkdir()
        core.add(self.root, "Nested", child, "write", "head")
        self.assertEqual(core.Registry(self.root).select(cwd=child).project, "Nested")
        core.add(self.root, "Other", child, "write", "head")
        with self.assertRaises(core.AmbiguousWorkspaceError):
            core.Registry(self.root).select(cwd=child)

    def test_conflicting_access(self):
        self.local.write_text(self.local.read_text() + self.local.read_text().replace('"write"', '"read-only"'))
        with self.assertRaises(core.AmbiguousWorkspaceError):
            core.Registry(self.root).select(cwd=self.work)

    def test_trusted_ancestor_and_hostile_descendant(self):
        alias = self.base / "alias"
        self.link(self.root, alias)
        self.assertEqual(core.discover(alias), self.root)
        self.assertFalse(core.Registry(core.discover(alias)).verify())
        self.link(self.root, self.work / "escape")
        with self.assertRaises(core.BrainError):
            self.reg.select(cwd=self.work / "escape")
        with self.assertRaises(core.BrainError):
            core.below(self.root, "../outside")
        with self.assertRaises(core.BrainError):
            core.below(self.root, self.base)

    def test_ancestor_alias_above_trust_boundary(self):
        alias = self.base / "alias"
        parent = self.base / "parent"
        parent.mkdir()
        (parent / "child").mkdir()
        self.link(parent, alias)
        self.assertEqual(core.trusted_root(alias / "child"), parent / "child")
        self.local.write_text('[[workspaces.Example]]\npath="../alias/child"\naccess="write"\n')
        reg = core.Registry(self.root)
        for cwd in (alias / "child", parent / "child"):
            self.assertEqual(reg.select(cwd=cwd).project, "Example")

    def test_bounded_identity_read(self):
        self.file.write_bytes(b"a" * (core.READ_LIMIT + 1))
        with self.assertRaises(core.BrainError):
            core.read(self.file)
        self.file.write_bytes(b"safe")
        with mock.patch.object(os.path, "samestat", return_value=False), self.assertRaises(core.BrainError):
            core.read(self.file)

    def test_policy_permissions(self):
        path = self.root / "GLOBAL_RULES.md"
        path.write_bytes(b"Policy")
        self.addCleanup(path.chmod, 0o600)
        self.assertFalse(doctor(self.reg)["policy read-only"])
        path.chmod(0o444)
        self.assertTrue(doctor(self.reg)["policy read-only"])

    def test_reject_invalid_config_and_ids(self):
        for key in ("../Example", ".git", "CON", "x:y", "example"):
            with self.assertRaises(core.BrainError):
                core.add(self.root, key, None, "write", "head")
        self.local.write_text('[adapters]\ncodex="yes"')
        with self.assertRaises(core.BrainError):
            core.Registry(self.root)

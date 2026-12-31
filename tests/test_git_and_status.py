"""Local-only Git plumbing with synthetic history. No network or user config."""
import hashlib
import os
import shutil
import subprocess
import time
import unittest
import zlib
from pathlib import Path
from unittest import mock

from test_core_and_registry import Sandbox, core
from shared_brain import git_ops


class StatusTests(Sandbox):
    def status(self):
        return next(git_ops.rows(self.reg))["status"]

    def test_missing_oversized_archived(self):
        self.assertEqual(self.status(), "NO_GIT")
        self.file.write_bytes(b"x" * 4097)
        self.assertEqual(self.status(), "OVERSIZED")
        self.file.unlink()
        self.assertEqual(self.status(), "MISSING")
        self.reg.projects["Example"]["state"] = "archived"
        self.assertEqual(self.status(), "ARCHIVED")

    def test_timeout_and_missing_binary(self):
        (self.work / ".git").mkdir()
        self.assertEqual(git_ops.inspect(self.work, timeout=0).error, "TIMEOUT")
        with mock.patch.object(subprocess, "run", side_effect=FileNotFoundError):
            self.assertEqual(self.status(), "NO_GIT")

    def test_isolation(self):
        with mock.patch.dict(os.environ, GIT_DIR="unexpected", GIT_CONFIG_COUNT="1"):
            git = git_ops.Git(self.work, time.monotonic() + 1)
        self.assertNotIn("GIT_DIR", git.env)
        self.assertNotIn("GIT_CONFIG_COUNT", git.env)
        self.assertEqual(git.env["GIT_CONFIG_GLOBAL"], os.devnull)
        self.assertEqual(git.env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(git.env["GIT_NO_LAZY_FETCH"], "1")
        for option in ("--no-optional-locks", "core.hooksPath=" + os.devnull,
                       "core.fsmonitor=false", "core.untrackedCache=false"):
            self.assertIn(option, git.base)

    def test_invalid_commondir(self):
        admin = self.work / "admin"
        admin.mkdir()
        (self.work / ".git").write_bytes(b"gitdir: admin\n")
        (admin / "commondir").write_bytes(b"../..\n")
        with self.assertRaises(core.BrainError):
            git_ops.metadata(self.work)


@unittest.skipUnless(shutil.which("git"), "Git binary unavailable")
class RepositoryTests(Sandbox):
    def git(self, *args, data=b""):
        return subprocess.run(["git", *args], cwd=self.work, env=self.env, input=data,
                              capture_output=True, check=True, timeout=10).stdout.decode().strip()

    def setUp(self):
        super().setUp()
        self.env = git_ops.Git(self.work, 0).env
        self.git("init", "--quiet", "--initial-branch=main", "--object-format=sha1")
        self.first = self.snapshot("notes", b"sample\n")
        self.ws = self.reg.select("Example")
        core.checkpoint(self.reg, self.ws, dict(status="Current"), git_ops.Revision(self.first))

    def snapshot(self, name, data, parent=None):
        # Install a tiny fixture directly into the disposable object database.
        path = self.work / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(data)
        blob = self.git("hash-object", "-w", "--stdin", data=data)
        self.git("update-index", "--add", "--cacheinfo", "100644", blob, name)
        tree = self.git("write-tree")
        who = "Fixture <fixture" + "@" + "example.invalid> 1700000000 +0000"
        ancestry = f"parent {parent}\n" if parent else ""
        body = f"tree {tree}\n{ancestry}author {who}\ncommitter {who}\n\nFixture\n".encode()
        raw = f"commit {len(body)}\0".encode() + body
        oid = hashlib.sha1(raw).hexdigest()
        obj = self.work / ".git/objects" / oid[:2] / oid[2:]
        obj.parent.mkdir(exist_ok=True)
        obj.write_bytes(zlib.compress(raw))
        self.git("update-ref", "refs/heads/main", oid)
        return oid

    def test_head_gate_guard(self):
        from shared_brain import diagnostics
        name = "handoffs/Example.md"
        self.snapshot(name, b"## Gates\n- first\n- second\n", self.first)
        path = self.work / name

        def check():
            return diagnostics.check(str(path), "auto", against_head=True)

        path.write_bytes(b"## Gates\n- first\n")
        self.assertEqual([i.code for i in check()], ["GATE_LOSS"])
        path.write_bytes(b"## Gates\n- second\n- first\n- added\n")
        self.assertEqual(check(), [])
        path = path.with_name("New.md")
        path.write_bytes(b"new")
        self.assertEqual(check(), [])

    def test_ready_dirty_stale(self):
        self.assertEqual(git_ops.status(self.reg, "Example", self.ws), "READY")
        (self.work / "notes").write_bytes(b"changed\n")
        self.assertEqual(git_ops.status(self.reg, "Example", self.ws), "DIRTY")
        self.snapshot("second", b"new\n", self.first)
        self.assertEqual(git_ops.status(self.reg, "Example", self.ws), "STALE")

    def test_unpushed_and_behind(self):
        self.git("config", "branch.main.remote", ".")
        self.git("config", "branch.main.merge", "refs/heads/peer")
        self.git("update-ref", "refs/heads/peer", self.first)
        second = self.snapshot("second", b"new\n", self.first)
        core.checkpoint(self.reg, self.ws, dict(status="Next"), git_ops.Revision(second))
        self.assertEqual(git_ops.status(self.reg, "Example", self.ws), "UNPUSHED")
        self.git("update-ref", "refs/heads/peer", second)
        self.git("update-ref", "refs/heads/main", self.first)
        self.git("read-tree", self.first)
        (self.work / "second").unlink()
        core.checkpoint(self.reg, self.ws, dict(status="Previous"), git_ops.Revision(self.first))
        self.assertEqual(git_ops.status(self.reg, "Example", self.ws), "BEHIND")

    def test_content_only(self):
        second = self.snapshot("handoffs/Example.md", b"state\n", self.first)
        third = self.snapshot("ACTIVE_HANDOFF.md", b"latest\n", second)
        self.assertEqual(git_ops.inspect(self.work).head, third)
        (self.work / "ACTIVE_HANDOFF.md").write_bytes(b"changed\n")
        revision = git_ops.inspect(self.work, mode="content")
        self.assertEqual(revision.head, self.first)
        self.assertFalse(revision.dirty)

    def test_linked_worktree(self):
        linked = self.base / "other"
        self.git("worktree", "add", "--detach", str(linked), self.first)
        self.assertEqual(git_ops.inspect(linked).head, self.first)
        common = git_ops.metadata(linked) / "commondir"
        common.write_bytes((str(self.work / ".git") + "\n").encode())
        self.assertEqual(git_ops.inspect(linked).head, self.first)

    def test_linked_worktree_inherits_project(self):
        linked = self.base / "other"
        self.git("worktree", "add", "--detach", str(linked), self.first)
        (linked / "sub").mkdir()
        for cwd in (linked, linked / "sub"):
            ws = self.reg.select(cwd=cwd)
            self.assertEqual((ws.project, ws.path, ws.access, ws.linked), ("Example", linked, "write", True))
        self.assertIn(" WORKTREE", core.context(self.reg, ws, git_ops.inspect(linked)).partition("\n")[0])
        self.assertFalse(self.ws.linked)
        self.local.write_text(self.local.read_text().replace("write", "read-only"))
        self.assertEqual(core.Registry(self.root).select(cwd=linked).access, "read-only")

    def test_linked_access_fails_closed(self):
        linked, peer = self.base / "other", self.base / "peer"
        for path in (linked, peer):
            self.git("worktree", "add", "--detach", str(path), self.first)
        self.local.write_text(self.local.read_text() +
                              '[[workspaces.Example]]\npath="../peer"\naccess="read-only"\n')
        reg = core.Registry(self.root)
        self.assertEqual(reg.select(cwd=linked).access, "read-only")
        with mock.patch.object(Path, "cwd", return_value=linked):
            self.assertEqual(reg.select("Example"), reg.select(cwd=linked))
        real = core.common_dir

        for broken, error in ((peer, PermissionError), (peer, FileNotFoundError), (linked, PermissionError)):
            def denied(path):
                if path == broken:
                    raise error
                return real(path)

            with self.subTest(broken=broken.name, error=error.__name__), \
                 mock.patch.object(core, "common_dir", side_effect=denied), \
                 mock.patch.object(Path, "cwd", return_value=linked):
                if broken == linked:
                    for project in (None, "Example"):
                        with self.assertRaisesRegex(core.BrainError, "metadata is unavailable"):
                            reg.select(project)
                else:
                    self.assertEqual(reg.select().access, "read-only")

    def test_linked_worktree_shared_by_two_projects(self):
        linked, peer = self.base / "other", self.base / "peer"
        for path in (linked, peer):
            self.git("worktree", "add", "--detach", str(path), self.first)
        core.add(self.root, "Peer", peer, "write", "head")
        reg = core.Registry(self.root)
        self.assertEqual(reg.select(cwd=peer).project, "Peer")
        with self.assertRaises(core.AmbiguousWorkspaceError):
            reg.select(cwd=linked)

    def test_unlinked_checkout_gets_no_identity(self):
        linked, copied, clone = (self.base / n for n in ("other", "copied", "clone"))
        self.git("worktree", "add", "--detach", str(linked), self.first)
        copied.mkdir()
        shutil.copy(linked / ".git", copied / ".git")
        (clone / ".git").mkdir(parents=True)
        for cwd in (copied, clone, self.base):
            with self.subTest(cwd=cwd.name), self.assertRaises(core.BrainError):
                self.reg.select(cwd=cwd)

    def test_local_filter_disabled(self):
        for key in ("clean", "process"):
            self.git("config", "filter.fixture." + key, "invalid-filter-command")
        self.git("config", "filter.fixture.required", "true")
        (self.work / ".gitattributes").write_bytes(b"notes filter=fixture\n")
        (self.work / "notes").write_bytes(b"changed\n")
        self.assertTrue(git_ops.inspect(self.work).dirty)

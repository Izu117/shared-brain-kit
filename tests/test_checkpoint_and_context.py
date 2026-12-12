import os
import time
import unicodedata
from unittest import mock

from test_core_and_registry import Sandbox, core
from shared_brain.git_ops import Revision

SAMPLE = "Ti\u1ebfp t\u1ee5c ki\u1ec3m th\u1eed \U0001f680"


class SnapshotTests(Sandbox):
    def setUp(self):
        super().setUp()
        self.w = self.reg.select("Example")
        self.rev = Revision("a" * 40, True)

    def publish(self, **kwargs):
        return core.checkpoint(self.reg, self.w, {"status": "Active", "gates": ["Wait for review"]},
                               self.rev, **kwargs)

    def test_frontmatter_unicode_and_receipt(self):
        payload = dict(status=unicodedata.normalize("NFD", SAMPLE), verified=["Ready"],
                       gates=["Review"], next=["Test"])
        info = core.checkpoint(self.reg, self.w, payload, self.rev)
        data = self.file.read_bytes()
        self.assertEqual(info["sha256"], core.digest(data))
        self.assertEqual(info["bytes"], len(data))
        self.assertEqual(info["lines"], len(data.splitlines()))
        meta, fields = core.parse(data.decode(), "Example")
        self.assertEqual(meta["head"], self.rev.head)
        self.assertTrue(meta["dirty"])
        self.assertIn(SAMPLE, fields["status"])
        self.assertFalse(self.reg.verify())

    def test_compare_and_swap_and_dry_run(self):
        before = self.file.read_bytes()
        self.publish(dry_run=True)
        self.assertEqual(self.file.read_bytes(), before)
        token = core.digest(before)[:12]
        self.publish(if_match=token)
        after = self.file.read_bytes()
        with self.assertRaises(core.BrainError):
            self.publish(if_match=token)
        self.assertEqual(self.file.read_bytes(), after)

    def test_live_and_stale_lock(self):
        lock = self.file.parent / ".Example.lock"
        lock.touch()
        with self.assertRaisesRegex(core.BrainError, "writer"):
            self.publish()
        os.utime(lock, (time.time() - 650,) * 2)
        with self.assertRaisesRegex(core.BrainError, "stale"):
            self.publish()
        self.assertTrue(lock.exists())

    def test_atomic_failure_preserves_original(self):
        before = self.file.read_bytes()
        with mock.patch.object(os, "replace", side_effect=OSError), self.assertRaises(OSError):
            self.publish()
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual(list(self.file.parent.iterdir()), [self.file])

    def test_limits_and_invalid_fields(self):
        for payload in (dict(status=SAMPLE * 250), dict(status="Active", next=["item"] * 45),
                        dict(status="Line\n## Gates"), dict(status="Test", extra="unknown")):
            with self.assertRaises(core.BrainError):
                core.checkpoint(self.reg, self.w, payload, self.rev)

    def test_boundaries(self):
        info = core.checkpoint(self.reg, self.w, dict(status="x", next=["ok"] * 42), self.rev)
        self.assertEqual(info["lines"], 60)
        size = core.checkpoint(self.reg, self.w, dict(status="x"), self.rev)["bytes"]
        info = core.checkpoint(self.reg, self.w, dict(status="x" * (4097 - size)), self.rev)
        self.assertEqual(info["bytes"], 4096)

    def test_audit_and_archive(self):
        self.local.write_text(self.local.read_text().replace("write", "read-only"))
        reg = core.Registry(self.root)
        core.checkpoint(reg, reg.select("Example"), dict(status="Audit"), self.rev)
        self.assertIn(b'access = "read-only"', self.file.read_bytes())
        self.assertFalse(list(self.work.iterdir()))
        reg.projects["Example"]["state"] = "archived"
        with self.assertRaises(core.BrainError):
            core.checkpoint(reg, reg.select("Example"), dict(status="No"), self.rev)

    def test_legacy_and_caps(self):
        self.file.write_bytes(("Status: " + SAMPLE * 90 + "\n**Pending gates:** Review first\n").encode())
        for resume, full, limit in [(False, False, 1024), (True, False, 1536), (True, True, 4096)]:
            text = core.context(self.reg, self.w, self.rev, resume, full)
            self.assertLessEqual(len(text.encode()), limit)
            self.assertNotIn("\ufffd", text)
            self.assertIn("Review first", text)
            self.assertIn(SAMPLE, text)
            if resume:
                self.assertIn("Estimated tokens", text)

    def test_incomplete_warning(self):
        core.checkpoint(self.reg, self.w, dict(status="Active", gates=[SAMPLE * 80]), self.rev)
        for resume, limit in ((False, 1024), (True, 1536)):
            text = core.context(self.reg, self.w, self.rev, resume)
            self.assertIn(core.MARKER, text)
            self.assertLessEqual(len(text.encode()), limit)
            self.assertIn(SAMPLE, text)
        self.assertNotIn(core.MARKER, core.context(self.reg, self.w, self.rev, True, True))

    def test_secrets_never_written_or_echoed(self):
        before = self.file.read_bytes()
        secret = "gh" + "p_" + "X" * 32
        with self.assertRaises(core.BrainError) as caught:
            core.checkpoint(self.reg, self.w, dict(status=secret), self.rev)
        self.assertNotIn(secret, str(caught.exception))
        self.assertEqual(self.file.read_bytes(), before)
        self.file.write_bytes(("Status: " + secret + "\nGates: " + str(self.base)).encode())
        self.assertTrue(self.reg.verify())
        for resume in (False, True):
            text = core.context(self.reg, self.w, self.rev, resume)
            self.assertNotIn(secret, text)
            self.assertNotIn(str(self.base), text)

    def test_custom_forbidden(self):
        self.config.write_text(self.config.read_text().replace("patterns = []", 'patterns = ["restricted-[0-9]+"]'))
        self.reg = core.Registry(self.root)
        self.file.write_bytes(b"Status: restricted-123")
        self.assertTrue(self.reg.verify())
        self.assertNotIn("restricted-123", core.context(self.reg, self.w, self.rev))
        with self.assertRaises(core.BrainError):
            core.checkpoint(self.reg, self.w, dict(status="restricted-123"), self.rev)

    def test_slash_commands_round_trip(self):
        commands = "Use `/resume`, /compact or /help for /v1"
        (self.root / "projects/Example.md").write_text(commands)
        core.checkpoint(self.reg, self.w, dict(status=commands), self.rev)
        self.assertEqual(self.reg.verify(), [])
        for resume in (False, True):
            self.assertIn(commands, core.context(self.reg, self.w, self.rev, resume))

    def test_path_opt_in_and_legacy_default(self):
        paths = " ".join(["Z" + r":\work\repo", r"\\" + r"server\share\repo", "/" + "tmp/demo"])
        status = f"Review {paths} before release"
        (self.root / "projects/Example.md").write_text(status)
        option = "allow_absolute_paths = false"
        self.config.write_text(self.reg.raw.replace(option, "allow_absolute_paths = true"))
        private = core.Registry(self.root)
        core.checkpoint(private, self.w, dict(status=status), self.rev)
        self.assertEqual(private.verify(), [])
        for resume in (False, True):
            self.assertIn(status, core.context(private, self.w, self.rev, resume))

        self.config.write_text(self.reg.raw.replace(option, ""))
        for public in (self.reg, core.Registry(self.root)):
            self.assertEqual(len(public.verify()), 2)
            with self.assertRaises(core.BrainError):
                core.checkpoint(public, self.w, dict(status=status), self.rev)
            for resume in (False, True):
                self.assertIn("Review [REDACTED] [REDACTED] [REDACTED] before release",
                              core.context(public, self.w, self.rev, resume))

    def test_private_paths_do_not_disable_other_rules(self):
        config = self.reg.raw.replace("allow_absolute_paths = false", "allow_absolute_paths = true")
        self.config.write_text(config.replace("patterns = []", 'patterns = ["restricted-[0-9]+"]'))
        private = core.Registry(self.root)
        card = self.root / "projects/Example.md"
        for value in ("synthetic" + "@example.invalid", "gh" + "p_" + "X" * 32,
                      "https://" + "name:example" + "@host.invalid", "password" + "=hidden",
                      "-----BEGIN " + "PRIVATE KEY-----", "restricted-123"):
            with self.subTest(prefix=value[:3]):
                status = "/" + "tmp/demo " + value
                with self.assertRaises(core.BrainError):
                    core.checkpoint(private, self.w, dict(status=status), self.rev)
                card.write_text(status)
                self.file.write_text("Status: " + status)
                self.assertEqual(len(private.verify()), 2)
                for resume in (False, True):
                    text = core.context(private, self.w, self.rev, resume)
                    self.assertNotIn(value, text)
                    self.assertIn("/" + "tmp/demo [REDACTED]", text)

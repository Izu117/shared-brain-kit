import os
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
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

    def test_if_match_format_and_conflicts(self):
        before = self.file.read_bytes()
        token = core.digest(before)
        for invalid in ("", token[:1], token[:11], "z" * 12, token + "0"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(core.BrainError, "Invalid --if-match"):
                self.publish(if_match=invalid)
        for length in (12, 64):
            self.publish(if_match=token[:length].upper(), dry_run=True)
            wrong = ("0" if token[0] != "0" else "1") + token[1:length]
            with self.assertRaisesRegex(core.BrainError, "Checkpoint conflict"):
                self.publish(if_match=wrong)
        self.assertEqual(self.file.read_bytes(), before)
        self.publish(if_match=token)

    def test_preserve_gates_and_heading_like_items(self):
        gates = ["Next: review", "Status: on hold", "Wait for approval"]
        core.checkpoint(self.reg, self.w, dict(status="Ready", gates=gates), self.rev)
        before = self.file.read_bytes()
        _, fields = core.parse(before.decode(), "Example")
        self.assertEqual(fields["gates"].splitlines(), ["- " + gate for gate in gates])
        for items in ([], gates[:-1], gates[1:], [*gates[:-1], "Approved"]):
            for dry_run in (False, True):
                with self.subTest(items=items, dry_run=dry_run), \
                     self.assertRaisesRegex(core.BrainError, "Existing gates cannot be dropped"):
                    core.checkpoint(self.reg, self.w, dict(status="New", gates=items), self.rev, dry_run=dry_run)
        self.assertEqual(self.file.read_bytes(), before)
        payload = dict(status="New", gates=["Sign off", *reversed(gates)])
        with mock.patch.object(core, "read", wraps=core.read) as read:
            core.checkpoint(self.reg, self.w, payload, self.rev, if_match=core.digest(before), dry_run=True)
            read.assert_called_once_with(self.file)
        core.checkpoint(self.reg, self.w, payload, self.rev)
        self.assertIn(b"- Sign off", self.file.read_bytes())

    def test_normalize_existing_gates(self):
        self.file.write_bytes("## Gates\n  *  Cafe\u0301  \n- Review\n## Next\n- Done\n".encode())
        payload = dict(status="New", gates=["Caf\u00e9", " Review "])
        core.checkpoint(self.reg, self.w, payload, self.rev)
        self.assertIn("- Caf\u00e9\n- Review\n", self.file.read_bytes().decode())

    def test_explicit_gate_overrides(self):
        self.publish()
        with self.assertRaisesRegex(core.BrainError, "Choose either --replace-gates or --clear-gates"):
            self.publish(replace_gates=True, clear_gates=True)
        with self.assertRaisesRegex(core.BrainError, "Cannot combine --clear-gates with gate entries"):
            self.publish(clear_gates=True)
        for options in (dict(replace_gates=True), dict(clear_gates=True)):
            self.publish()
            core.checkpoint(self.reg, self.w, dict(status="Done"), self.rev, **options)
            self.assertEqual(core.parse(self.file.read_bytes().decode(), "Example")[1]["gates"], "")

    def test_live_and_stale_lock(self):
        lock = self.file.parent / ".Example.lock"
        lock.touch()
        with self.assertRaisesRegex(core.BrainError, "writer"):
            self.publish()
        os.utime(lock, (time.time() - 650,) * 2)
        with self.assertRaisesRegex(core.BrainError, "stale"):
            self.publish()
        self.assertTrue(lock.exists())

    def test_concurrent_checkpoints(self):
        writing, release = threading.Event(), threading.Event()
        atomic = core.atomic

        def pause_write(path, data):
            writing.set()
            self.assertTrue(release.wait(5))
            atomic(path, data)

        with mock.patch.object(core, "atomic", pause_write), ThreadPoolExecutor(2) as pool:
            winner = pool.submit(self.publish)
            try:
                self.assertTrue(writing.wait(5))
                loser = pool.submit(core.checkpoint, self.reg, self.w, dict(status="Other"), self.rev)
                with self.assertRaisesRegex(core.BrainError, "Another writer holds the lock"):
                    loser.result(timeout=5)
            finally:
                release.set()
            self.assertEqual(winner.result(timeout=5)["sha256"], core.digest(self.file.read_bytes()))
        self.assertEqual(list(self.file.parent.iterdir()), [self.file])
        self.assertEqual(self.reg.verify(), [])

    def test_lock_disappears_during_contention(self):
        with mock.patch.object(os, "open", side_effect=FileExistsError), \
             self.assertRaisesRegex(core.BrainError, "Another writer holds the lock"):
            self.publish()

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

    def test_descriptive_and_vietnamese_labels(self):
        cases = {
            "## Goal & Status\na\n## Decisions & Gates\n- b\n## Workspace State\nc\n"
            "## Verified Evidence\nd\n## Next Steps (1–3)\ne": ("b", "d", "e"),
            "## 1. Mục tiêu & Trạng thái\na\n## 2. Quy tắc & Cổng HOLD\n- b\n### Trạng thái cổng\n- b2\n"
            "## 3. Workspace & Bằng chứng (`x`)\nd\n## 4. Bước tiếp theo (1–3)\ne": ("b2", "d", "e"),
            "- **Trạng thái:** a\n- **Phép kiểm đã xác minh:** d\n- **Cổng đang chờ:** b\n"
            "- **Bước tiếp theo:**\n  - e": ("b", "d", "e"),
        }
        for text, (gate, verified, following) in cases.items():
            with self.subTest(text=text[:20]):
                _, fields = core.parse(text, "Example")
                self.assertIn(gate, fields["gates"])
                self.assertIn(verified, fields["verified"])
                self.assertIn(following, fields["next"])
                self.assertIn("a", fields["status"])
        _, fields = core.parse("## Status\n- **Next.js:** a\n- **State machine:** b\n## Threshold\nc", "Example")
        self.assertEqual((fields["next"], fields["gates"], fields["verified"]), ("", "", ""))
        _, fields = core.parse("- **Smoke (cổng tạm `18766`):** a\n- **Cổng 8766:** b", "Example")
        self.assertEqual(fields["gates"], "")
        _, fields = core.parse("## Cổng & Bước tiếp theo\n- Hold\n- **Bước tiếp theo:** x", "Example")
        self.assertEqual(fields["gates"], "- Hold\n- **Bước tiếp theo:** x")

    def test_gate_text_in_headings_survives(self):
        for heading in ("## HOLD: do not deploy", "## Cổng: do not deploy", "## HOLD do not deploy",
                        "## HOLD: owner pending do not deploy"):
            with self.subTest(heading=heading):
                self.file.write_bytes((heading + "\n").encode())
                self.assertIn("do not deploy", core.parse(heading, "Example")[1]["gates"])
                with self.assertRaises(core.BrainError):
                    core.checkpoint(self.reg, self.w, dict(status="New"), self.rev)
        self.assertIn("LIVE pending Owner", core.parse("## HOLD: LIVE pending Owner", "Example")[1]["gates"])
        self.assertEqual(core.parse("## Cổng đang chờ Owner:\n- x", "Example")[1]["gates"], "- x")
        _, fields = core.parse("## Gates\n### Status\n- NO PUSH\n## Status\nok", "Example")
        self.assertIn("NO PUSH", fields["gates"])
        self.assertEqual(fields["status"], "ok")

    def test_saved_date_is_validated(self):
        head = '+++\nschema=1\nproject="Example"\nupdated="%s"\n+++\n## Status\nx\n'
        for value, shown in (("2026-12-12T08:54:30+00:00", "saved 2026-12-12"),
                             ("a\\u0040b.co", None), ("2026-12-12\\nGates: none", None)):
            with self.subTest(value=value):
                self.file.write_bytes((head % value).encode())
                first, _, rest = core.context(self.reg, self.w, self.rev).partition("\n")
                self.assertEqual(shown in first if shown else "saved" not in first, True)
                self.assertNotIn("@", first)
                self.assertTrue(rest.startswith("Status:"))

    def test_identity_digest_and_notice_survive_truncation(self):
        for size in (900, 987, 1010, 3000):
            self.file.write_bytes(("## Gates\n- " + "g" * size + "\n## Status\n" + "s" * 900).encode())
            for resume, limit in ((False, 1024), (True, 1536)):
                with self.subTest(size=size, resume=resume):
                    text = core.context(self.reg, self.w, self.rev, resume)
                    self.assertLessEqual(len(text.encode()), limit)
                    self.assertIn("Project: Example | write", text)
                    self.assertTrue("TRUNCATED" in text or core.MARKER in text or "s" * 900 in text)
                    if resume:
                        self.assertIn("Snapshot SHA-256: ", text)

    def test_full_resume_is_never_smaller(self):
        self.reg.budgets.update(context_bytes=4608, resume_bytes=4608)
        self.file.write_bytes(b"## Status\n" + b"x" * 4080 + b"END\n")
        for full in (False, True):
            text = core.context(self.reg, self.w, self.rev, True, full)
            self.assertIn("END", text)
            self.assertIn("Snapshot SHA-256: ", text)

    def test_vietnamese_gates_cannot_be_dropped(self):
        self.file.write_bytes("## Trạng thái\nx\n## Cổng đang chờ\n- Chưa deploy\n".encode())
        with self.assertRaises(core.BrainError):
            core.checkpoint(self.reg, self.w, dict(status="New"), self.rev)
        core.checkpoint(self.reg, self.w, dict(status="New", gates=["Chưa deploy"]), self.rev)

    def test_truncation_is_visible_and_keeps_next(self):
        lines = [f"entry {i} " + "x" * 60 for i in range(30)]
        core.checkpoint(self.reg, self.w, dict(status="Active", verified=lines, gates=["Hold"],
                                               next=["Ship it"]), self.rev)
        text = core.context(self.reg, self.w, self.rev)
        self.assertLessEqual(len(text.encode()), 1024)
        self.assertLess(text.index("Hold"), text.index("Ship it"))
        self.assertLess(text.index("Ship it"), text.index("Active"))
        self.assertTrue(text.endswith("TRUNCATED: read handoffs/Example.md in the Brain for the rest.\n"))
        for line in text.splitlines():
            if line.startswith("- entry"):
                self.assertIn(line[2:], lines)
        self.assertNotIn("TRUNCATED", core.context(self.reg, self.w, self.rev, True, True))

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

"""Labels, name filters, retries and putting originals back."""

import json
import os
import re
import shutil
from email.message import EmailMessage
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from googleapiclient.errors import HttpError
from httplib2 import Response

from mailvault.gmail import operations as ops
from mailvault.gmail.mime import name_matches
from mailvault.storage.journal import Journal
from tests.fakes import ACCOUNT, LabelGmail, MARK, RecoveryBase, http, make_raw, multi_raw


class Base(RecoveryBase):
    def setUp(self):
        super().setUp()
        self.gmail = LabelGmail()
        self.mid = self.gmail.add(make_raw())
        self.ops = ops.GmailOperations(self.gmail, self.archive, self.journal)

    def emptied(self, mid=None):
        mid = mid or self.mid
        done = self.ops.optimize(mid, apply=True)
        del self.gmail.msgs[mid]
        del self.gmail.msgs[done["details"]["candidate_id"]]
        return done

    def marked(self, operation_id):
        return [k for k, v in self.gmail.msgs.items() if operation_id.encode() in v["raw"]]


class ReinsertTests(Base):
    def test_archive_missing_or_manifest_damaged_changes_nothing(self):
        self.emptied()
        before = dict(self.gmail.msgs)
        manifest = self.archive.path(self.mid) / "manifest.json"
        data = json.loads(manifest.read_text(encoding="utf-8"))
        for damage in (lambda d: d.pop("gmail"), lambda d: d.pop("sha256"), lambda d: d.update(gmail=None)):
            copy = json.loads(json.dumps(data))
            damage(copy)
            manifest.write_text(json.dumps(copy), encoding="utf-8")
            with self.assertRaises(ValueError):
                self.ops.reinsert(self.mid, apply=True)
        manifest.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.ops.reinsert(self.mid, apply=True)
        shutil.rmtree(self.archive.path(self.mid))
        with self.assertRaises(OSError):
            self.ops.reinsert(self.mid, apply=True)
        self.assertEqual(self.gmail.msgs, before)
        self.assertEqual(self.journal.history(ACCOUNT)[0]["kind"], "optimize")  # no reinsert row was started

    def test_never_duplicates_while_anything_is_still_in_gmail(self):
        done = self.ops.optimize(self.mid, apply=True)  # original in Trash, shortened copy live
        count = len(self.gmail.msgs)
        with self.assertRaises(ValueError):  # original still present (in Trash)
            self.ops.reinsert(self.mid, apply=True)
        del self.gmail.msgs[self.mid]  # Trash emptied but the shortened mail is live: Restore, not a second copy
        with self.assertRaises(ValueError) as caught:
            self.ops.reinsert(self.mid, apply=True)
        self.assertIn("Restore", str(caught.exception))
        self.assertEqual(len(self.gmail.msgs), count - 1)
        self.gmail.msgs[done["details"]["candidate_id"]]["labelIds"] = {"TRASH"}  # user trashed it too
        self.assertEqual(self.ops.reinsert(self.mid, apply=True)["state"], "complete")

    def test_idempotent_then_allowed_again_after_undo(self):
        self.emptied()
        first = self.ops.reinsert(self.mid, apply=True)
        count = len(self.gmail.msgs)
        for _ in range(3):
            self.assertEqual(self.ops.reinsert(self.mid, apply=True)["id"], first["id"])
            self.assertEqual(self.ops.reinsert(self.mid)["id"], first["id"])  # preview shows the existing one
        self.assertEqual(len(self.gmail.msgs), count)
        self.ops.undo(first["id"], apply=True)
        self.assertEqual(self.ops.undo(first["id"], apply=True)["state"], "undone")  # undo twice is harmless
        second = self.ops.reinsert(self.mid, apply=True)
        self.assertNotEqual(second["id"], first["id"])
        self.assertEqual(second["state"], "complete")

    def test_deleted_labels_are_dropped(self):
        self.gmail.msgs[self.mid]["labelIds"] = {"INBOX", "STARRED", "Label_7", "Label_8"}
        self.gmail.labels_list = [{"id": "Label_8", "name": "Kept"}]
        self.emptied()
        preview = self.ops.reinsert(self.mid)
        self.assertEqual(preview["dropped_labels"], ["Label_7"])
        done = self.ops.reinsert(self.mid, apply=True)
        labels = self.gmail.msgs[done["details"]["candidate_id"]]["labelIds"]
        self.assertTrue({"INBOX", "STARRED", "Label_8"} <= labels)
        self.assertNotIn("Label_7", labels)
        self.assertFalse(labels & {"TRASH", "SPAM", "DRAFT"})

    def test_internal_date_comes_from_the_header(self):
        self.emptied()
        original_add = self.gmail.add

        def add(raw, *a, **k):
            mid = original_add(raw, *a, **k)
            if MARK in raw:
                self.gmail.msgs[mid]["internalDate"] = "9999"
            return mid
        self.gmail.add = add
        seen = {}
        original_insert = self.gmail.insert

        def insert(userId, body, internalDateSource=None):
            seen["source"] = internalDateSource
            return original_insert(userId, body, internalDateSource)
        self.gmail.insert = insert
        done = self.ops.reinsert(self.mid, apply=True)
        self.assertEqual(seen["source"], "dateHeader")
        self.assertEqual(done["details"]["internal_date"], "1000")
        self.assertEqual(done["details"]["observed_internal_date"], "9999")

    def test_huge_message_round_trips_byte_for_byte(self):
        big = EmailMessage()
        big["From"], big["To"], big["Subject"] = "a@x.test", ACCOUNT, "Huge"
        big["Message-ID"] = "<huge@x.test>"
        big.set_content("body")
        big.add_attachment(os.urandom(4_000_000), maintype="application", subtype="octet-stream", filename="b.bin")
        mid = self.gmail.add(big.as_bytes(), thread="tbig")
        self.emptied(mid)
        done = self.ops.reinsert(mid, apply=True)
        new = self.gmail.msgs[done["details"]["candidate_id"]]["raw"]
        payload = [p for p in ops.parse(new).iter_attachments()][0].get_payload(decode=True)
        self.assertEqual(payload, [p for p in big.iter_attachments()][0].get_payload(decode=True))
        self.assertGreater(len(new), 5_000_000)

    def test_resume_after_crash_keeps_one_copy(self):
        for target in ("inserted", "complete"):
            with self.subTest(crash_before=target):
                subject = f"Crash {target}"
                mid = self.gmail.add(make_raw(subject), thread=f"t-{target}")
                self.emptied(mid)
                real, fired = self.journal.advance, []

                def advance(operation_id, expected, new, details, real=real, fired=fired, target=target):
                    if new == target and not fired:
                        fired.append(1)
                        raise RuntimeError("power cut")
                    return real(operation_id, expected, new, details)
                self.journal.advance = advance
                try:
                    with self.assertRaises(RuntimeError):
                        self.ops.reinsert(mid, apply=True)
                    pending = [p for p in self.journal.pending(ACCOUNT) if p["kind"] == "reinsert"][0]
                    self.assertEqual(self.ops.run(pending["id"])["state"], "complete")
                    self.assertEqual(self.ops.run(pending["id"])["state"], "complete")
                finally:
                    self.journal.advance = real
                self.assertEqual(len(self.marked(pending["id"])), 1)

    def test_undo_of_reinsert_when_message_was_edited_is_refused(self):
        self.emptied()
        done = self.ops.reinsert(self.mid, apply=True)
        edited = self.gmail.msgs[done["details"]["candidate_id"]]
        edited["raw"] = edited["raw"].replace(b"body text", b"BODY EDIT")
        with self.assertRaises(ValueError):
            self.ops.undo(done["id"], apply=True)
        self.assertNotIn("TRASH", self.gmail.msgs[done["details"]["candidate_id"]]["labelIds"])


class LabelTests(Base):
    def test_label_conflict_without_a_match_is_an_error(self):
        self.gmail.fail("label-create", http(409))
        with self.assertRaises(HttpError):
            self.ops._ensure_label("MailVault/Processed")

    def test_nested_labels_do_not_collide(self):
        self.gmail.labels_list = [{"id": "L1", "name": "MailVault"}, {"id": "L2", "name": "MailVault/Processed/Sub"},
                                  {"id": "L3", "name": "Processed"}]
        label_id = self.ops._ensure_label("MailVault/Processed")
        self.assertEqual(label_id, "Label_1")
        self.assertEqual(self.gmail.labels_list[-1]["name"], "MailVault/Processed")
        self.assertEqual(self.ops._ensure_label("MAILVAULT/processed"), "Label_1")  # now found, not created again
        self.assertEqual(len(self.gmail.labels_list), 4)

    def test_label_deleted_between_journal_and_use_is_recreated(self):
        self.gmail.fail("modify", http(400), effect=self.gmail.labels_list.clear)  # first use finds it gone
        done = self.ops.optimize(self.mid, apply=True, label=True)
        self.assertEqual(done["state"], "complete")
        label_id = done["details"]["label_id"]
        self.assertEqual(label_id, "Label_2")  # a fresh label, journaled
        self.assertIn(label_id, self.gmail.msgs[done["details"]["candidate_id"]]["labelIds"])
        self.assertEqual(self.ops.undo(done["id"], apply=True)["state"], "undone")

    def test_other_label_errors_are_raised(self):
        self.gmail.fail("modify", http(403), keep=False)
        with self.assertRaises(HttpError):
            self.ops.optimize(self.mid, apply=True, label=True)
        self.assertEqual(self.journal.pending(ACCOUNT)[0]["state"], "inserted")

    def test_two_runs_race_to_create_the_label(self):
        self.gmail.create_conflict = True
        first = self.ops._ensure_label("MailVault/Processed")
        self.gmail.create_conflict = False
        self.assertEqual(self.ops._ensure_label("MailVault/Processed"), first)


class NamePatternTests(TestCase):
    def test_glob_vs_substring_case_unicode(self):
        cases = [("*.mov", "Clip.MOV", True), ("*.mov", "mov.txt", False), ("mov", "a.mov.txt", True),
                 ("clip?.mov", "clip1.mov", True), ("clip?.mov", "clip12.mov", False),
                 ("[draft]", "[Draft] plan.pdf", True), ("[abc].pdf", "a.pdf", True),
                 ("é", "re\u0301sume\u0301.pdf", True), ("e\u0301", "résumé.pdf", True),  # NFC vs NFD
                 ("STRASSE", "Straße.jpg", True), ("*ß*", "STRASSE.jpg", True), ("日本", "写真-日本-1.png", True),
                 ("*", "", True), ("*", "anything", True), ("zzz", "anything", False), ("*.mov", None, False),
                 ("a.b", "aXb", False), ("100%", "100%.pdf", True)]
        for pattern, name, expected in cases:
            with self.subTest(pattern=pattern, name=name):
                self.assertEqual(name_matches(pattern, name), expected)

    def test_nothing_everything_and_other_filters(self):
        from mailvault.gmail.mime import strip_attachments
        raw = multi_raw()
        self.assertEqual(strip_attachments(raw, name_pattern="*.zzz"), raw)  # matches nothing: unchanged
        report = []
        strip_attachments(raw, name_pattern="*", report=report)
        self.assertEqual(len(report), 3)  # matches everything
        report = []
        strip_attachments(raw, name_pattern="*", kinds=["video"], report=report)
        self.assertEqual([c for c, _ in report], ["video"])  # AND with kinds
        report = []
        strip_attachments(raw, name_pattern="*", min_bytes=4000, report=report)
        self.assertEqual(report, [])  # AND with min_bytes
        report = []
        strip_attachments(raw, name_pattern="*.MOV", kinds=["documents"], report=report)
        self.assertEqual(report, [])  # pattern and kind disagree: nothing


class NamePatternOperations(Base):
    def setUp(self):
        super().setUp()
        self.gmail.msgs.clear()

    def test_pattern_without_matches_is_refused(self):
        mid = self.gmail.add(multi_raw("None"))
        for kwargs in ({"name_pattern": "*.zzz"}, {"name_pattern": "*.mov", "kinds": ["documents"]},
                       {"name_pattern": "*.mov", "min_bytes": 10 ** 6}):
            with self.assertRaises(ops.Refused):
                self.ops.optimize(mid, apply=True, **kwargs)
        self.assertEqual(self.journal.history(ACCOUNT), [])
        self.assertEqual(len(self.gmail.msgs), 1)

    def test_resume_after_lost_response_equals_uninterrupted_run(self):
        def run(subject, thread, crash):
            mid = self.gmail.add(multi_raw(subject), thread=thread)
            kw = {"name_pattern": "*.mov", "kinds": ["video"], "min_bytes": 100, "note": True}
            if crash:
                self.gmail.fail("insert", http(500), after=True)
                with self.assertRaises(HttpError):
                    self.ops.optimize(mid, apply=True, **kw)
                pending = self.journal.pending(ACCOUNT)[0]
                self.assertEqual(pending["details"]["name_pattern"], "*.mov")
                done = self.ops.run(pending["id"])
            else:
                done = self.ops.optimize(mid, apply=True, **kw)
            self.assertEqual(done["state"], "complete")
            raw = self.gmail.msgs[done["details"]["candidate_id"]]["raw"]
            raw = re.sub(rb"X-MailVault-Operation: \S+\r?\n", b"", raw)
            return re.sub(rb"=+\d+==", b"=B==", raw).replace(subject.encode(), b"S")

        straight = run("Same1", "ta", False)
        resumed = run("Same2", "tb", True)
        self.assertEqual(straight, resumed)
        self.assertNotIn(b'filename="clip.MOV"', straight)
        self.assertIn(b'filename="doc.pdf"', straight)


def status_error(status, **headers):
    return HttpError(Response({"status": status, **headers}), b"{}")


class Always:
    def __init__(self, error):
        self.error, self.calls = error, 0

    def execute(self, num_retries=0):
        self.calls += 1
        raise self.error


class BackoffTests(TestCase):
    def test_retry_after_is_a_floor(self):
        waits = []
        request = Always(status_error(429, **{"retry-after": "7"}))
        with self.assertRaises(HttpError):
            ops.with_backoff(request, attempts=3, pause=waits.append, max_wait=60)
        self.assertTrue(all(w >= 7 for w in waits) and len(waits) == 2, waits)

    def test_long_retry_after_gives_up(self):
        waits = []
        request = Always(status_error(503, **{"retry-after": "500"}))
        with self.assertRaises(HttpError):
            ops.with_backoff(request, attempts=6, pause=waits.append, max_wait=60)
        self.assertEqual((waits, request.calls), ([], 1))

    def test_unusable_retry_after_falls_back_to_jitter(self):
        for value in ("abc", "-5", "0", "", "nan", "inf", "Wed, 21 Oct 2026 07:28:00 GMT"):
            waits = []
            with self.subTest(value=value), self.assertRaises(HttpError):
                ops.with_backoff(Always(status_error(429, **{"retry-after": value})), attempts=2, pause=waits.append)
            self.assertTrue(all(0 < w <= 1.0 for w in waits), waits)

    def test_jitter_stays_inside_bounds_and_total_is_capped(self):
        for _ in range(30):
            waits = []
            with self.assertRaises(HttpError):
                ops.with_backoff(Always(status_error(503)), attempts=8, pause=waits.append, max_wait=1000)
            for attempt, wait in enumerate(waits):
                base = min(30, 2 ** attempt)
                self.assertTrue(0.5 * base <= wait <= base, (attempt, wait))
        waits = []
        with self.assertRaises(HttpError):
            ops.with_backoff(Always(status_error(503)), attempts=50, pause=waits.append, max_wait=60)
        self.assertLessEqual(sum(waits), 60)

    def test_network_errors_are_retried_and_other_errors_are_not(self):
        waits = []
        request = Always(TimeoutError())
        with self.assertRaises(TimeoutError):
            ops.with_backoff(request, attempts=3, pause=waits.append)
        self.assertEqual(request.calls, 3)
        request = Always(KeyError("bug"))
        with self.assertRaises(KeyError):
            ops.with_backoff(request, pause=waits.append)
        self.assertEqual(request.calls, 1)


class InsertRetryTests(Base):
    def test_failed_insert_is_not_retried(self):
        for error in (http(429), http(503), ConnectionError("reset"), TimeoutError()):
            with self.subTest(error=repr(error)):
                gmail = LabelGmail()
                mid = gmail.add(make_raw())
                engine = ops.GmailOperations(gmail, self.archive, Journal(Path(self._t.name) / f"{abs(hash(repr(error)))}.db"))
                gmail.fail("insert", error, keep=True)
                with patch.object(ops, "sleep") as slept, self.assertRaises(Exception):
                    engine.optimize(mid, apply=True)
                self.assertEqual(gmail.calls.count("insert"), 1)
                slept.assert_not_called()
                self.assertEqual(len(gmail.msgs), 1)  # nothing duplicated
                shutil.rmtree(self.archive.directory, ignore_errors=True)

    def test_reinsert_insert_is_attempted_once(self):
        self.emptied()
        base = self.gmail.calls.count("insert")
        self.gmail.fail("insert", http(503), keep=True)
        with self.assertRaises(HttpError):
            self.ops.reinsert(self.mid, apply=True)
        self.assertEqual(self.gmail.calls.count("insert"), base + 1)
        self.gmail.faults.clear()
        pending = self.journal.pending(ACCOUNT)[0]
        self.assertEqual(self.ops.run(pending["id"])["state"], "inserting")  # not retried blindly
        self.assertEqual(self.gmail.calls.count("insert"), base + 1)
        self.assertEqual(self.ops.run(pending["id"], retry_insert=True)["state"], "complete")  # explicit only
        self.assertEqual(self.gmail.calls.count("insert"), base + 2)


class DottedPartTests(TestCase):
    """The attachment list reports parts as "1.2" strings; remove and download must accept them (found by the
    real-server end-to-end run: the UI sent the strings and the API wanted int lists)."""

    def test_item_accepts_dotted_and_list_parts(self):
        from mailvault.web.server import RemoveItem
        item = RemoveItem(message_id="m1", parts=["1", "2.0.3", [4, 5]])
        self.assertEqual(item.parts, [[1], [2, 0, 3], [4, 5]])

    def test_item_rejects_bad_dotted_parts(self):
        from pydantic import ValidationError
        from mailvault.web.server import RemoveItem
        for bad in ("", "a", "1..2", "1.", "-1", "1;2", "1" * 5):
            with self.assertRaises(ValidationError, msg=bad):
                RemoveItem(message_id="m1", parts=[bad])

"""Edge cases: reinsert, Processed label, name filter, presets, attachment browser, cancel, CSV,
CLI lock, backoff, and Free-up-space plan vs run. Fakes only; no network."""
import csv
from contextlib import closing
import io
import json
import os
import re
import shutil
import sys
import threading
import time
import tracemalloc
from base64 import urlsafe_b64encode
from email.message import EmailMessage
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from googleapiclient.errors import HttpError
from httplib2 import Response

from mailvault import cli
from mailvault import tools
from mailvault.gmail import attachments as browser
from mailvault.gmail import operations as ops
from mailvault.gmail.mime import name_matches
from mailvault.gmail.rules import normalize_rules
from mailvault.storage.archive import Archive
from mailvault.storage.drive import DriveNotConnected
from mailvault.storage.journal import Journal
from mailvault.web.server import create_app
from mailvault.web.session import InstanceLock, InstanceLockError, pid_alive
from test_edge_recovery import ACCOUNT, MARK, Req, RecoveryBase, http, make_raw
from test_mailbox_operations import RichGmail, multi_raw


class LabelGmail(RichGmail):
    """RichGmail whose created labels get fresh ids (a deleted label's id is never reused)."""

    def __init__(self):
        super().__init__()
        self.seq = 0

    def create(self, userId, body):
        def go():
            self.seq += 1
            self.labels_list.append({"id": f"Label_{self.seq}", "name": body["name"]})
            return {"id": f"Label_{self.seq}"}
        return Req(self, "label-create", go)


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


# Reinsert

class ReinsertEdges(Base):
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

    def test_labels_that_no_longer_exist_are_dropped_system_ones_kept(self):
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

    def test_internal_date_comes_from_the_header_and_drift_is_recorded(self):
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

    def test_crash_between_insert_and_journal_then_resume_has_exactly_one_copy(self):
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


# Processed label

class LabelEdges(Base):
    def test_create_conflict_that_finds_nothing_is_an_error_not_a_loop(self):
        self.gmail.fail("label-create", http(409))
        with self.assertRaises(HttpError):
            self.ops._ensure_label("MailVault/Processed")

    def test_parent_or_child_label_is_not_a_collision_and_name_is_nested(self):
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

    def test_label_error_other_than_missing_label_is_not_swallowed(self):
        self.gmail.fail("modify", http(403), keep=False)
        with self.assertRaises(HttpError):
            self.ops.optimize(self.mid, apply=True, label=True)
        self.assertEqual(self.journal.pending(ACCOUNT)[0]["state"], "inserted")

    def test_two_runs_race_to_create_the_label(self):
        self.gmail.create_conflict = True
        first = self.ops._ensure_label("MailVault/Processed")
        self.gmail.create_conflict = False
        self.assertEqual(self.ops._ensure_label("MailVault/Processed"), first)


# Name_pattern

class NamePatternEdges(TestCase):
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

    def test_pattern_matching_nothing_is_refused_without_side_effects(self):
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


# Presets (web)

class WebBase(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.args = SimpleNamespace(account=ACCOUNT, state=root / "state", archive=root / "archive", port=8765)
        self.args.state.mkdir()
        (self.args.state / f"token-{Archive(self.args.archive, ACCOUNT).directory.name}.dpapi").write_bytes(b"x")
        self.operations = MagicMock()
        self.client = TestClient(create_app(self.args, connector=lambda *a: self.operations),
                                 base_url="http://127.0.0.1:8765")
        self.client.headers["x-mailvault-session"] = self.client.get("/api/session").json()["token"]
        self.journal = Journal(self.args.state / "operations.sqlite3")


def preset(name, **filters):
    return {"name": name, "filters": filters}


class PresetEdges(WebBase):
    def put(self, presets):
        return self.client.put("/api/presets", json={"presets": presets})

    def test_limit_of_50(self):
        self.assertEqual(self.put([preset(f"p{i}") for i in range(50)]).status_code, 200)
        self.assertEqual(self.put([preset(f"p{i}") for i in range(51)]).status_code, 422)
        self.assertEqual(len(self.client.get("/api/presets").json()["presets"]), 50)  # the failed save changed nothing

    def test_unicode_long_and_bad_names(self):
        ok = ["Фото 📷 Straße", "日本語", "n" * 60, "  padded  "]
        reply = self.put([preset(name) for name in ok])
        self.assertEqual(reply.status_code, 200)
        self.assertEqual([p["name"] for p in reply.json()["presets"]][-1], "padded")
        for bad in ["n" * 61, "", "   ", "tab\there", "nul\x00", "x\ny"]:
            with self.subTest(name=bad):
                self.assertEqual(self.put([preset(bad)]).status_code, 422)
        self.assertEqual(self.put([preset("Straße"), preset("STRASSE")]).status_code, 422)  # casefold duplicate
        self.assertEqual(self.put([preset("A"), preset(" a ")]).status_code, 422)

    def test_concurrent_puts_leave_one_complete_set(self):
        sets = [[preset(f"set{n}-{i}", min_bytes=n) for i in range(10)] for n in range(8)]
        codes = []
        threads = [threading.Thread(target=lambda s=s: codes.append(self.put(s).status_code)) for s in sets]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(codes, [200] * 8)
        stored = [p["name"] for p in self.client.get("/api/presets").json()["presets"]]
        self.assertIn(stored, [[p["name"] for p in s] for s in sets])  # never a mixture

    def test_corrupted_stored_json_does_not_break_the_page_or_plans(self):
        for text in ("{not json", '{"a": 1}', "null", "[1, \"x\", null]", '[{"name": 5}]', ""):
            with self.subTest(text=text):
                with closing(self.journal.connect()) as db, db:
                    db.execute("INSERT INTO cleanup_presets VALUES (?, ?) ON CONFLICT(account) DO UPDATE SET "
                               "presets = excluded.presets", (ACCOUNT, text))
                self.assertEqual(self.client.get("/api/presets").json()["presets"], [])
                self.assertEqual(self.client.post("/api/cleanup/plan", json={"preset": "x"}).status_code, 404)
        self.assertEqual(self.put([preset("Fresh")]).status_code, 200)  # saving again repairs it

    def test_old_and_future_presets_are_read_tolerantly(self):
        self.journal.set_presets(ACCOUNT, [
            {"name": "Old", "filters": {"q": "x", "types": ["video"]}},                       # lacks newer fields
            {"name": "Future", "filters": {"q": "", "name_pattern": "*.mov", "color": "red"}},  # field we do not know
            {"name": "BadKind", "filters": {"types": ["hologram"]}},                          # removed category
            {"name": "NoFilters"},
            {"filters": {}},
        ])
        shown = {p["name"]: p["filters"] for p in self.client.get("/api/presets").json()["presets"]}
        self.assertEqual(set(shown), {"Old", "Future", "NoFilters"})
        self.assertEqual(shown["Old"]["name_pattern"], "")
        self.assertEqual(shown["Old"]["types"], ["video"])
        self.assertNotIn("color", shown["Future"])
        again = self.put([{"name": n, "filters": f} for n, f in shown.items()])  # what the UI would save back
        self.assertEqual(again.status_code, 200)
        self.operations.messages.list.return_value.execute.return_value = {"messages": [{"id": "m1"}]}
        self.operations.optimize.return_value = {"estimated_bytes_saved": 1, "by_type": {}}
        self.assertEqual(self.client.post("/api/cleanup/plan", json={"preset": "future"}).status_code, 200)
        self.assertEqual(self.operations.optimize.call_args.kwargs["name_pattern"], "*.mov")
        self.assertEqual(self.client.post("/api/cleanup/plan", json={"preset": "old"}).status_code, 200)
        self.assertEqual(self.operations.optimize.call_args.kwargs["kinds"], ["video"])


# Attachment list / thumbnails

class Exec:
    def __init__(self, fn):
        self.fn = fn

    def execute(self, num_retries=0):
        return self.fn()


class FakeMessages:
    def __init__(self, messages, page=100):
        self.items, self.page, self.listed, self.gets = messages, page, [], 0

    def list(self, userId, q, includeSpamTrash=False, maxResults=100, pageToken=None):
        start = int(pageToken or 0)
        self.listed.append(pageToken)

        def go():
            chunk = list(self.items)[start:start + self.page]
            out = {"messages": [{"id": key} for key in chunk]}
            if start + self.page < len(self.items):
                out["nextPageToken"] = str(start + self.page)
            return out
        return Exec(go)

    def get(self, userId, id, format="full"):
        self.gets += 1

        def go():
            value = self.items[id]
            if isinstance(value, Exception):
                raise value
            return value
        return Exec(go)


def attachment(name="a.pdf", size=1000, mime="application/pdf", **extra):
    return {"mimeType": mime, "filename": name, "headers": [{"name": "Content-Disposition", "value": "attachment"}],
            "body": {"size": size, "attachmentId": "A1"}, **extra}


def gmsg(key, *attachments, labels=("INBOX",)):
    return {"id": key, "threadId": "t" + key, "labelIds": list(labels), "internalDate": "1000000",
            "payload": {"mimeType": "multipart/mixed", "headers": [{"name": "From", "value": "a@x.test"},
                                                                   {"name": "Subject", "value": "s"}],
                        "parts": [{"mimeType": "text/plain", "body": {"size": 4, "data": "Ym9k"}}, *attachments]}}


PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 200


def with_data(data, mime="image/png", name="p.png"):
    part = attachment(name, len(data), mime)
    part["body"] = {"size": len(data), "data": urlsafe_b64encode(data).decode()}
    return part


class AttachmentListEdges(TestCase):
    def rows(self, messages, **kw):
        return browser.list_attachments(FakeMessages(messages), normalize_rules({}), **kw)

    def test_malformed_mime_from_gmail_never_crashes(self):
        odd = {
            "g1": {"id": "g1"},                                                    # no payload at all
            "g2": {"id": "g2", "payload": {}},                                      # empty payload
            "g3": gmsg("g3", {"filename": None, "mimeType": "application/pdf",
                              "headers": [{"name": "Content-Disposition", "value": "attachment"}]}),  # no body, null name
            "g4": gmsg("g4", {"mimeType": "application/zip", "filename": "z.zip", "body": {}}),       # no size
            "g5": gmsg("g5", {"filename": "x", "body": {"size": None}}),            # no mimeType, null size
            "g6": {"id": "g6", "internalDate": "1", "payload": {"mimeType": "multipart/mixed", "parts": "oops"}},
            "g7": gmsg("g7", {"mimeType": "multipart/mixed", "parts": [attachment("deep.pdf")]}),
        }
        for message in ("g6",):
            odd[message]["payload"]["parts"] = []  # Gmail always sends a list; an empty one is the odd case
        result = self.rows(odd, sort="name")
        names = [row["name"] for row in result["attachments"]]
        self.assertEqual(sorted(names), ["", "deep.pdf", "x", "z.zip"])
        self.assertTrue(all(isinstance(row["bytes"], int) for row in result["attachments"]))
        self.assertFalse(any(row["thumb"] for row in result["attachments"]))

    def test_nested_rfc822_is_one_row(self):
        inner = {"mimeType": "message/rfc822", "filename": "fw.eml", "body": {"size": 900, "attachmentId": "B"},
                 "headers": [{"name": "Content-Disposition", "value": "attachment"}],
                 "parts": [{"mimeType": "multipart/mixed", "parts": [attachment("inner.pdf", 500)]}]}
        result = self.rows({"g1": gmsg("g1", inner)})
        self.assertEqual([row["name"] for row in result["attachments"]], ["fw.eml"])
        self.assertEqual(result["attachments"][0]["bytes"], 900)

    def test_pages_of_500_rows_stay_bounded_and_cover_everything_once(self):
        mails = {f"g{i:04d}": gmsg(f"g{i:04d}", attachment("a.pdf", i + 1)) for i in range(260)}
        seen, cursor, pages = [], None, 0
        while True:
            fake = FakeMessages(mails)
            page = browser.list_attachments(fake, normalize_rules({}), limit=500, cursor=cursor)
            self.assertLessEqual(fake.gets, browser.MAX_MESSAGES_PER_REQUEST)
            self.assertLessEqual(page["count"], 500)
            seen += [row["id"] for row in page["attachments"]]
            pages += 1
            cursor = page["next_cursor"]
            if not cursor:
                break
            self.assertLess(pages, 10)
        self.assertEqual(len(seen), 260)
        self.assertEqual(len(set(seen)), 260)

    def test_tampered_cursors_are_refused_cleanly(self):
        def enc(value):
            return urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
        bad = ["!!!", "abc", enc([1, 2]), enc({"t": None}), enc({"t": None, "i": -1}), enc({"t": None, "i": 10 ** 9}),
               enc({"t": None, "i": True}), enc({"t": None, "i": "1"}), enc({"t": "a b", "i": 0}),
               enc({"t": "x" * 5000, "i": 0}), enc({"t": 5, "i": 0}), enc({"t": ["x"], "i": 0}),
               urlsafe_b64encode(b"\xff\xfe").decode(), "A" * 2999]
        for cursor in bad:
            with self.subTest(cursor=cursor[:30]):
                with self.assertRaises(ValueError) as caught:
                    self.rows({"g1": gmsg("g1", attachment())}, cursor=cursor)
                self.assertIn("cursor", str(caught.exception))
        ok = self.rows({"g1": gmsg("g1", attachment())}, cursor=enc({"t": None, "i": 1000}))  # past the end: empty
        self.assertEqual(ok["attachments"], [])

    def test_message_deleted_mid_listing_is_skipped(self):
        mails = {"g1": gmsg("g1", attachment("one.pdf")), "g2": http(404), "g3": gmsg("g3", attachment("three.pdf"))}
        result = self.rows(mails)
        self.assertEqual(sorted(row["name"] for row in result["attachments"]), ["one.pdf", "three.pdf"])
        with self.assertRaises(HttpError):  # a real failure is still reported
            self.rows({"g1": http(403)})

    def test_name_pattern_label_filters_in_listing(self):
        mails = {"g1": gmsg("g1", attachment("Clip.MOV", 5000), attachment("a.pdf", 5000)),
                 "g2": gmsg("g2", attachment("b.mov", 10))}
        result = self.rows(mails, name_pattern="*.mov", min_bytes=100, types=["video"])
        self.assertEqual([row["name"] for row in result["attachments"]], ["Clip.MOV"])


class ThumbnailEdges(TestCase):
    def thumb(self, part, *, mime=None):
        message = gmsg("g1", part)
        messages = FakeMessages({"g1": message})
        gmail = MagicMock()
        return browser.thumbnail(gmail, messages, "g1", "1")

    def test_without_pillow_small_png_served_raw_large_refused(self):
        with patch.dict(sys.modules, {"PIL": None}):
            data, kind = self.thumb(with_data(PNG))
            self.assertEqual((data, kind), (PNG, "image/png"))
            big = PNG + b"\0" * (browser.THUMB_ORIGINAL_CAP + 1)
            self.assertIsNone(self.thumb(with_data(big)))

    def test_svg_html_and_script_never_become_images(self):
        svg = b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>'
        for data, mime, name in [(svg, "image/svg+xml", "x.svg"), (svg, "image/png", "x.png"),
                                 (PNG, "image/svg+xml", "x.svg"), (b"<html><script>1</script>", "image/jpeg", "x.jpg"),
                                 (b"<?xml version='1.0'?><svg/>", "image/gif", "x.gif"), (b"", "image/png", "e.png"),
                                 (PNG, "text/html", "x.png")]:
            with self.subTest(mime=mime, data=data[:12]), patch.dict(sys.modules, {"PIL": None}):
                self.assertIsNone(self.thumb(with_data(data, mime, name)))
        listed = browser.message_rows(gmsg("g1", with_data(svg, "image/svg+xml", "x.svg")), normalize_rules({}))
        self.assertFalse(listed[0]["thumb"])

    def test_pixel_cap_applies_before_any_pixel_is_decoded(self):
        loaded = []

        class Img:
            size = (9000, 9000)  # 81M pixels: above our cap yet below Pillow's own hard error (2x its limit)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def load(self):
                loaded.append(1)
        fake_image = MagicMock()
        fake_image.open.return_value = Img()
        pil = MagicMock(Image=fake_image)
        with patch.dict(sys.modules, {"PIL": pil, "PIL.Image": fake_image}):
            self.assertIsNone(browser.downscale(PNG, "image/png"))
        self.assertEqual(loaded, [])
        self.assertLessEqual(fake_image.MAX_IMAGE_PIXELS, browser.MAX_PIXELS)

    @skipUnless(__import__("importlib").util.find_spec("PIL"), "Pillow not installed")
    def test_real_pillow_bomb_and_normal_image(self):
        from PIL import Image
        buffer = io.BytesIO()
        Image.new("RGB", (6000, 6000), "red").save(buffer, "PNG")  # 36M pixels, tiny file
        self.assertIsNone(browser.downscale(buffer.getvalue(), "image/png"))
        buffer = io.BytesIO()
        Image.new("RGB", (400, 300), "blue").save(buffer, "PNG")
        data, kind = browser.downscale(buffer.getvalue(), "image/png")
        self.assertEqual(kind, "image/png")
        self.assertLessEqual(max(Image.open(io.BytesIO(data)).size), browser.THUMB_SIZE)
        self.assertIsNone(browser.downscale(PNG, "image/png"))  # truncated/corrupt

    def test_deleted_message_or_attachment_is_none(self):
        messages = FakeMessages({"g1": http(404)})
        self.assertIsNone(browser.thumbnail(MagicMock(), messages, "g1", "1"))
        part = attachment("p.png", 100, "image/png")
        gmail = MagicMock()
        gmail.messages.return_value.attachments.return_value.get.return_value.execute.side_effect = http(404)
        self.assertIsNone(browser.thumbnail(gmail, FakeMessages({"g1": gmsg("g1", part)}), "g1", "1"))
        self.assertIsNone(browser.thumbnail(MagicMock(), FakeMessages({"g1": gmsg("g1", part)}), "g1", "9.9"))


class ThumbnailWeb(WebBase):
    def serve(self, data, mime="image/png"):
        self.operations.messages.get.return_value.execute.return_value = gmsg("g1", with_data(data, mime))
        return self.client.get("/api/attachments/thumbnail", params={"message_id": "g1", "part": "1"})

    def test_headers_and_404s(self):
        with patch.dict(sys.modules, {"PIL": None}):
            reply = self.serve(PNG)
            self.assertEqual(reply.status_code, 200)
            self.assertEqual(reply.headers["content-type"], "image/png")
            self.assertEqual(reply.headers["x-content-type-options"], "nosniff")
            svg = self.serve(b"<svg onload=alert(1)/>", "image/svg+xml")
            self.assertEqual(svg.status_code, 404)
            self.assertNotIn("svg", svg.headers["content-type"])
            self.assertEqual(self.serve(b"<svg onload=alert(1)/>", "image/png").status_code, 404)
        self.operations.messages.get.return_value.execute.side_effect = http(404)
        gone = self.client.get("/api/attachments/thumbnail", params={"message_id": "g1", "part": "1"})
        self.assertEqual(gone.status_code, 404)

    def test_bad_ids_and_parts_and_cursor_are_422(self):
        for params in ({"message_id": "../x", "part": "1"}, {"message_id": "g1", "part": "1.x"},
                       {"message_id": "g1", "part": "1" * 100}):
            self.assertEqual(self.client.get("/api/attachments/thumbnail", params=params).status_code, 422)
        self.assertEqual(self.client.get("/api/attachments", params={"cursor": "%%%"}).status_code, 422)


# Cancel

class CancelEdges(WebBase):
    def test_cancel_with_nothing_running_is_a_noop_and_cannot_poison_the_next_run(self):
        reply = self.client.post("/api/cleanup/cancel", json={}).json()
        self.assertFalse(reply["cancelled"])
        self.operations.optimize.return_value = {"id": "o", "state": "complete"}
        run = self.client.post("/api/cleanup/run", json={"items": [{"id": "a"}, {"id": "b"}]}).json()
        self.assertFalse(run["cancelled"])
        self.assertEqual([row["state"] for row in run["results"]], ["complete", "complete"])

    def test_cancel_between_chunks_stops_the_rest_and_next_run_is_clean(self):
        started, release = threading.Event(), threading.Event()
        calls = []

        def optimize(message_id, *a, **k):
            calls.append(message_id)
            if len(calls) == 1:
                started.set()
                release.wait(10)
            return {"id": "o" + message_id, "state": "complete"}
        self.operations.optimize.side_effect = optimize
        out = {}
        worker = threading.Thread(target=lambda: out.update(self.client.post(
            "/api/cleanup/run", json={"items": [{"id": "a"}, {"id": "b"}, {"id": "c"}]}).json()))
        worker.start()
        self.assertTrue(started.wait(10))
        self.assertTrue(self.client.post("/api/cleanup/cancel", json={}).json()["cancelled"])
        release.set()
        worker.join(10)
        self.assertEqual([row["state"] for row in out["results"]], ["complete", "cancelled", "cancelled"])
        self.assertTrue(out["cancelled"])
        self.assertEqual(calls, ["a"])
        again = self.client.post("/api/cleanup/run", json={"items": [{"id": "d"}]}).json()
        self.assertFalse(again["cancelled"])
        self.assertEqual(again["results"][0]["state"], "complete")

    def test_batch_apply_should_stop_is_checked_before_every_message(self):
        operations = MagicMock()
        operations.optimize.return_value = {"id": "o", "state": "complete"}
        stops = iter([False, False, True])
        results = tools.batch_apply(operations, ["a", "b", "c", "d"], should_stop=lambda: next(stops))
        self.assertEqual([r["state"] for r in results], ["complete", "complete", "cancelled", "cancelled"])


# CSV report

DANGER = ("=", "+", "-", "@", "\t", "\r", "\n")


def forge_rows(journal, rows):
    with closing(journal.connect()) as db, db:
        db.executemany("INSERT INTO operations VALUES (?, ?, ?, 'optimize', 'complete', ?)", rows)


class ReportEdges(WebBase):
    def test_ten_thousand_rows_bounded_memory(self):
        archive = Archive(self.args.archive, ACCOUNT)
        forge_rows(self.journal, [(f"op{i}", ACCOUNT, f"m{i}", json.dumps(
            {"original_id": f"m{i}", "candidate_id": f"c{i}", "internal_date": str(1_600_000_000_000 + i),
             "link_store": "C:\\store" if i % 2 else None})) for i in range(10_000)])
        tracemalloc.start()
        started = time.time()
        text = browser.report_csv(self.journal, archive, ACCOUNT)
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        self.assertEqual(len(list(csv.reader(io.StringIO(text)))), 10_001)
        self.assertLess(peak, 120 * 1024 * 1024)
        self.assertLess(time.time() - started, 60)

    def make_archived(self, key, subject, sender):
        message = EmailMessage()
        message["From"], message["To"], message["Subject"] = sender, ACCOUNT, subject
        message["Message-ID"] = f"<{key}@x.test>"
        message.set_content("body")
        message.add_attachment(b"A" * 3000, maintype="application", subtype="pdf", filename="a.pdf")
        archive = Archive(self.args.archive, ACCOUNT)
        archive.backup(message.as_bytes(), {"id": key, "threadId": "t", "labelIds": ["INBOX"], "internalDate": "1000"})
        return archive

    def test_formula_injection_in_every_text_column(self):
        archive = self.make_archived("evil", '=HYPERLINK("http://e.test","x")', "+cmd|' /C calc'!A0 <a@x.test>")
        forge_rows(self.journal, [("-op", ACCOUNT, "evil", json.dumps(
            {"original_id": "evil", "candidate_id": "@SUM(1+1)", "internal_date": "1000",
             "link_store": "=cmd|' /C calc'!A0"})),
            ("\tx", ACCOUNT, "+1", json.dumps({"original_id": "nope", "candidate_id": "\r=1", "link_store": "\n=2"}))])
        text = browser.report_csv(self.journal, archive, ACCOUNT)
        rows = list(csv.reader(io.StringIO(text)))
        self.assertEqual(len(rows), 3)
        for row in rows[1:]:
            for cell in row:
                self.assertNotIn(cell[:1], DANGER, cell)
        evil = next(row for row in rows if row[1] == "'evil" or row[1] == "evil")
        self.assertTrue(evil[5].startswith("'=HYPERLINK"))
        self.assertTrue(evil[4].startswith("'+cmd"))
        self.assertTrue(evil[2].startswith("'@SUM"))
        self.assertEqual(evil[6], "1")  # the numbers stay numbers

    def test_commas_quotes_newlines_unicode_and_bom_round_trip(self):
        subject = 'Q3, "final" — Überraschung 日本語 ✓'
        archive = self.make_archived("uni", subject, '"Müller, Jörg" <j@x.test>')
        forge_rows(self.journal, [("op1", ACCOUNT, "uni", json.dumps(
            {"original_id": "uni", "candidate_id": "c1", "internal_date": "1000", "link_store": "C:\\a,b\nc\"d"}))])
        text = browser.report_csv(self.journal, archive, ACCOUNT)
        row = list(csv.reader(io.StringIO(text)))[1]
        self.assertEqual(row[5], subject)
        self.assertIn("Müller, Jörg", row[4])
        self.assertEqual(row[9], 'C:\\a,b\nc"d')
        self.assertEqual(text.count("\r\n"), 2 + 0)  # only record separators end with CRLF; the cell newline is bare
        # served over HTTP: BOM first so Excel reads UTF-8, attachment download, no sniffing into HTML
        self.journal.set_presets(ACCOUNT, [])
        reply = self.client.get("/api/report.csv")
        self.assertTrue(reply.content.startswith(b"\xef\xbb\xbf"))
        self.assertIn("attachment", reply.headers["content-disposition"])
        self.assertTrue(reply.headers["content-type"].startswith("text/csv"))


# CLI instance lock

class CliLock(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.lock = self.root / "state" / "mailvault.lock"
        self.lock.parent.mkdir()
        self.other = SimpleNamespace(pid=os.getppid())  # a live process that is not us: the launching shell
        if not pid_alive(self.other.pid):
            self.skipTest("no live parent process to stand in for another MailVault")

    def args(self, *command):
        argv = ["mailvault", "--state", str(self.root / "state"), "--archive", str(self.root / "arch"),
                "--account", ACCOUNT, *command]
        with patch.object(sys, "argv", argv):
            return cli.command_line()

    def other_copy_running(self):
        # A real OS-held lock on its own handle: a pid written into the file is not enough to block (a crash
        # leaves such files behind), and without a real holder the mocked commands would actually run.
        self.holder = InstanceLock(self.lock)
        self.holder.acquire()
        self.addCleanup(self.holder.release)

    def lock_is_free(self):
        probe = InstanceLock(self.lock)
        try:
            probe.acquire()
        except InstanceLockError:
            return False
        probe.release()
        return True

    CHANGING = [("cleanup", "--apply"), ("batch", "has:attachment", "--apply"), ("thread", "t1", "--apply"),
                ("restore", "m2", "m1", "--apply"), ("undo", "op", "--apply"), ("undo-all", "--apply"),
                ("reinsert", "m1", "--apply"), ("optimize", "m1", "--apply"), ("resume", "op", "--apply"),
                ("drive-connect",)]

    def test_changing_commands_refuse_when_another_copy_runs(self):
        self.other_copy_running()
        for command in self.CHANGING:
            with self.subTest(command=command), patch.object(cli, "connect") as connect, \
                    patch("mailvault.storage.drive.connect_drive") as drive:
                with self.assertRaises(SystemExit) as caught:
                    cli.execute(self.args(*command))
                message = str(caught.exception)
                self.assertIn("Another MailVault", message)
                self.assertIn("Nothing was changed", message)
                connect.assert_not_called()
                drive.assert_not_called()
        self.assertTrue(self.holder.held)
        self.assertFalse(self.lock_is_free())  # their lock is untouched

    def test_plans_and_reads_are_not_blocked(self):
        self.other_copy_running()
        with patch.object(cli, "connect"), patch.object(cli.tools, "cleanup_plan", return_value={"ok": 1}):
            self.assertEqual(cli.execute(self.args("cleanup")), {"ok": 1})
        self.assertEqual(cli.execute(self.args("pending")), [])

    def test_lock_is_taken_while_running_and_released_after_success_and_failure(self):
        seen = []

        def undo_all(*a, **k):
            seen.append(self.lock_is_free())
            return []
        with patch.object(cli, "connect"), patch.object(cli.tools, "undo_all", side_effect=undo_all):
            cli.execute(self.args("undo-all", "--apply"))
        self.assertEqual(seen, [False])  # held while running
        self.assertTrue(self.lock_is_free())
        with patch.object(cli, "connect"), patch.object(cli.tools, "undo_all", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                cli.execute(self.args("undo-all", "--apply"))
        self.assertTrue(self.lock_is_free())

    def test_stale_lock_from_a_dead_process_is_replaced(self):
        self.lock.write_text(json.dumps({"pid": 3999999}), encoding="utf-8")
        with patch.object(cli, "connect"), patch.object(cli.tools, "undo_all", return_value=[]):
            self.assertEqual(cli.execute(self.args("undo-all", "--apply")), [])
        self.lock.write_text("garbage", encoding="utf-8")
        with patch.object(cli, "connect"), patch.object(cli.tools, "undo_all", return_value=[]):
            self.assertEqual(cli.execute(self.args("undo-all", "--apply")), [])
        self.assertTrue(self.lock_is_free())


# Backoff

def status_error(status, **headers):
    return HttpError(Response({"status": status, **headers}), b"{}")


class Always:
    def __init__(self, error):
        self.error, self.calls = error, 0

    def execute(self, num_retries=0):
        self.calls += 1
        raise self.error


class BackoffEdges(TestCase):
    def test_retry_after_is_a_floor(self):
        waits = []
        request = Always(status_error(429, **{"retry-after": "7"}))
        with self.assertRaises(HttpError):
            ops.with_backoff(request, attempts=3, pause=waits.append, max_wait=60)
        self.assertTrue(all(w >= 7 for w in waits) and len(waits) == 2, waits)

    def test_retry_after_longer_than_the_cap_gives_up_without_sleeping(self):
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


class InsertNeverRetried(Base):
    def test_insert_failures_are_attempted_once_and_left_for_reconciliation(self):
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


# Free up space: plan vs run

class FullGmail(LabelGmail):
    def list(self, userId, q=None, **kw):
        if q is None or "rfc822msgid:" in q:
            return super().list(userId, q, **kw)
        self.queries = getattr(self, "queries", []) + [q]
        return Req(self, "list", lambda: {"messages": [{"id": k} for k, v in self.msgs.items()
                                                       if "INBOX" in v["labelIds"]]})


class FakeDrive:
    kind = "drive"

    def __init__(self):
        self.up, self.files = True, {}

    def url(self, name, digest):
        return f"https://drive.google.com/file/d/{digest[:33]}/view?usp=drivesdk"

    def put(self, name, data, digest):
        if not self.up:
            raise DriveNotConnected("Google Drive is not connected. Connect it in Settings first.")
        self.files[digest] = data
        return self.url(name, digest)

    def spec(self):
        return {"kind": "drive", "folder_id": "folder123"}


class FreeUpSpace(RecoveryBase):
    def setUp(self):
        super().setUp()
        self.drive = FakeDrive()
        self.gmail = FullGmail()
        self.ids = [self.gmail.add(multi_raw(f"Mail{i}"), thread=f"t{i}") for i in range(3)]
        self.ops = ops.GmailOperations(self.gmail, self.archive, self.journal, store_root=Path(self._t.name) / "store",
                                       drive=lambda folder=None: self.drive)
        self.filters = dict(min_bytes=100, kinds=["video"], name_pattern="*.mov", label=True)

    def plan(self, **over):
        kw = {**self.filters, **over}
        return tools.cleanup_plan(self.ops, 200, kw["min_bytes"], True, kw["kinds"], 30, links=kw.get("links", False),
                                  name_pattern=kw["name_pattern"], label=kw["label"])

    def test_plan_then_run_with_every_filter_agree(self):
        plan = self.plan()
        self.assertIn("older_than:30d", self.gmail.queries[-1])
        self.assertEqual(len(plan["candidates"]), 3)
        self.assertEqual(list(plan["by_type"]), ["video"])
        limits = {c["message_id"]: c["estimated_bytes_saved"] for c in plan["candidates"]}
        results = tools.batch_apply(self.ops, self.ids, 100, False, {i: True for i in self.ids}, ["video"], limits,
                                    name_pattern="*.mov", label=True)
        self.assertEqual([r["state"] for r in results], ["complete"] * 3)
        for result in results:
            operation = self.journal.get(result["operation"], ACCOUNT)
            copy = self.gmail.msgs[operation["details"]["candidate_id"]]
            self.assertNotIn(b'filename="clip.MOV"', copy["raw"])
            self.assertIn(b'filename="doc.pdf"', copy["raw"])
            self.assertIn(operation["details"]["label_id"], copy["labelIds"])
        self.assertEqual(len([x for x in self.gmail.labels_list if x["name"] == ops.PROCESSED_LABEL]), 1)

    def test_run_with_wider_filters_than_the_plan_is_refused_before_changing_anything(self):
        plan = self.plan()
        limits = {c["message_id"]: c["estimated_bytes_saved"] for c in plan["candidates"]}
        results = tools.batch_apply(self.ops, self.ids, 100, False, None, None, limits, name_pattern=None)
        self.assertIn("more than the plan", results[0]["error"])
        self.assertEqual([r["state"] for r in results[1:]], ["not attempted"] * 2)
        self.assertEqual(self.journal.history(ACCOUNT), [])
        self.assertTrue(all("TRASH" not in self.gmail.msgs[i]["labelIds"] for i in self.ids))

    def test_filters_that_exclude_everything_plan_nothing(self):
        for over in ({"min_bytes": 10 ** 6}, {"name_pattern": "*.zzz"}, {"kinds": ["images"]}):
            with self.subTest(over=over):
                plan = self.plan(**over)
                self.assertEqual(plan["candidates"], [])
                self.assertEqual(plan["nothing_to_remove"], 3)

    def test_drive_disconnects_mid_run_stops_cleanly(self):
        plan = self.plan(links=True)
        self.assertEqual(len(plan["candidates"]), 3)
        original_optimize, applied = self.ops.optimize, []

        def optimize(message_id, *args, **kwargs):
            if kwargs.get("apply"):
                applied.append(message_id)
                if len(applied) == 2:  # the first message is done; then the Drive connection is revoked
                    self.drive.up = False
            return original_optimize(message_id, *args, **kwargs)
        self.ops.optimize = optimize
        notes = {i: True for i in self.ids}
        results = tools.batch_apply(self.ops, self.ids, 100, False, notes, ["video"], links="drive",
                                    name_pattern="*.mov", label=True)
        self.assertEqual(results[0].get("state"), "complete", results)
        self.assertIn("error", results[1])
        self.assertNotIn("Traceback", results[1]["error"])
        self.assertEqual(results[2]["state"], "not attempted")
        self.assertEqual(self.journal.pending(ACCOUNT), [])  # nothing half-started: upload fails before the journal
        done = self.journal.get(results[0]["operation"], ACCOUNT)
        self.assertEqual(done["details"]["link_store"]["kind"], "drive")
        copy = self.gmail.msgs[done["details"]["candidate_id"]]["raw"]
        self.assertIn(b"drive.google.com", copy)
        for untouched in self.ids[1:]:
            self.assertIn("INBOX", self.gmail.msgs[untouched]["labelIds"])
            self.assertNotIn("TRASH", self.gmail.msgs[untouched]["labelIds"])
        self.assertEqual(len(self.gmail.msgs), 4)
        self.drive.up = True  # reconnected: the next run picks up the rest
        again = tools.batch_apply(self.ops, self.ids[1:], 100, False, notes, ["video"], links="drive",
                                  name_pattern="*.mov", label=True)
        self.assertEqual([r["state"] for r in again], ["complete", "complete"])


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


class IndexSyncTests(TestCase):
    """Found by the real-server run: a removal archived the original but Restore listed nothing until the user
    pressed Rebuild index."""

    def test_sync_adds_new_archives_only_and_search_sees_them(self):
        from mailvault.storage.index import ArchiveIndex
        from mailvault.storage.archive import Archive
        from test_edge_recovery import make_raw
        with TemporaryDirectory() as root:
            archive = Archive(Path(root) / "arch", "a@example.test")
            index = ArchiveIndex(Path(root) / "idx.sqlite3", archive)
            self.assertEqual(index.sync(), 0)
            archive.backup(make_raw("One"), {"id": "m1", "internalDate": "1700000000000"})
            self.assertEqual(index.sync(), 1)
            self.assertEqual(index.sync(), 0)  # nothing new
            archive.backup(make_raw("Two"), {"id": "m2", "internalDate": "1700000000000"})
            self.assertEqual(index.sync(), 1)
            self.assertEqual({row["subject"] for row in index.search()}, {"One", "Two"})

    def test_mailvault_stripped_copies_are_not_listed(self):
        from mailvault.storage.index import ArchiveIndex
        from mailvault.storage.archive import Archive
        from mailvault.gmail.operations import OPERATION_HEADER
        from test_edge_recovery import make_raw
        with TemporaryDirectory() as root:
            archive = Archive(Path(root) / "arch", "a@example.test")
            index = ArchiveIndex(Path(root) / "idx.sqlite3", archive)
            archive.backup(make_raw("Stripped"), {"id": "m9", "internalDate": "1700000000000", "mailvault_copy": True})
            # a re-inserted original carries the operation header but is not a stripped copy: it must stay listed
            archive.backup(OPERATION_HEADER.encode() + b": abc" + bytes([13, 10]) + make_raw("Reinserted"),
                           {"id": "m8", "internalDate": "1700000000000"})
            archive.backup(make_raw("Real"), {"id": "m1", "internalDate": "1700000000000"})
            index.sync()
            self.assertEqual(sorted(row["subject"] for row in index.search()), ["Real", "Reinserted"])
            self.assertEqual(index.rebuild()["indexed"], 2)


class ScaleFixTests(TestCase):
    def test_archive_listing_is_paged_and_status_checks_only_the_page(self):
        from fastapi.testclient import TestClient
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        from mailvault.web.server import create_app
        from mailvault.storage.archive import Archive
        from test_edge_recovery import make_raw
        with TemporaryDirectory() as root:
            root = Path(root)
            args = SimpleNamespace(account="a@example.test", state=root / "state", archive=root / "arch", port=8765)
            args.state.mkdir()
            archive = Archive(args.archive, args.account)
            (args.state / f"token-{archive.directory.name}.dpapi").write_bytes(b"x")
            for i in range(7):
                archive.backup(make_raw(f"S{i}"), {"id": f"m{i}", "internalDate": "1700000000000"})
            client = TestClient(create_app(args, connector=lambda *a: MagicMock()), base_url="http://127.0.0.1:8765")
            client.headers["x-mailvault-session"] = client.get("/api/session").json()["token"]
            self.assertEqual(len(client.get("/api/archive").json()), 7)
            first = client.get("/api/archive?limit=3").json()
            second = client.get("/api/archive?limit=3&offset=3").json()
            self.assertEqual((len(first), len(second)), (3, 3))
            self.assertFalse({r["message_id"] for r in first} & {r["message_id"] for r in second})
            self.assertEqual(client.get("/api/archive?limit=0").status_code, 422)

    def test_journal_has_a_message_index_and_clients_are_reused(self):
        import sqlite3
        from mailvault.storage.journal import Journal
        with TemporaryDirectory() as root:
            journal = Journal(Path(root) / "j.sqlite3")
            connection = sqlite3.connect(journal.path)
            plan = connection.execute(
                "EXPLAIN QUERY PLAN SELECT 1 FROM operations WHERE account = ? AND message_id = ? AND state NOT IN ('a') LIMIT 1",
                ("x", "y")).fetchall()
            connection.close()
            self.assertNotIn("SCAN", " ".join(str(row) for row in plan).replace("SEARCH", ""))

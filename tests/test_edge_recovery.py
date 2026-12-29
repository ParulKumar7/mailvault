"""Failure injection against the replace / undo / restore state machine with a fake Gmail."""
import shutil
import threading
from base64 import urlsafe_b64decode, urlsafe_b64encode
from email.message import EmailMessage
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from googleapiclient.errors import HttpError
from httplib2 import Response

from mailvault import tools
from mailvault.gmail import operations as ops
from mailvault.gmail.operations import GmailOperations
from mailvault.storage.archive import Archive
from mailvault.storage.journal import Journal

ACCOUNT = "me@example.test"
MARK = b"X-MailVault-Operation"


def make_raw(subject="Hello"):
    m = EmailMessage()
    m["From"] = "a@x.test"
    m["To"] = "me@example.test"
    m["Subject"] = subject
    m["Message-ID"] = f"<{subject}@x.test>"
    m.set_content("body text")
    m.add_attachment(b"A" * 5000, maintype="application", subtype="pdf", filename="a.pdf")
    return m.as_bytes()


def http(status):
    return HttpError(Response({"status": status}), b"{}")


class Req:
    def __init__(self, fake, name, fn):
        self.fake, self.name, self.fn = fake, name, fn

    def execute(self, num_retries=0):
        self.fake.calls.append(self.name)
        for rule in list(self.fake.faults):
            if rule["name"] == self.name and not rule.get("after"):
                if rule.get("skip", 0):
                    rule["skip"] -= 1
                    continue
                if not rule.get("keep"):
                    self.fake.faults.remove(rule)
                if rule.get("effect"):
                    rule["effect"]()  # the side effect happens, then the response is lost
                raise rule["error"]
        result = self.fn()
        for rule in list(self.fake.faults):
            if rule["name"] == self.name and rule.get("after"):
                self.fake.faults.remove(rule)
                raise rule["error"]
        return result


class FakeLabels:
    def __init__(self, gmail):
        self.gmail = gmail
        gmail.label_defs = getattr(gmail, "label_defs", {})

    def list(self, userId):
        return Req(self.gmail, "labels", lambda: {"labels": [{"id": k, "name": v} for k, v in self.gmail.label_defs.items()]})

    def create(self, userId, body):
        def go():
            lid = f"Label_{len(self.gmail.label_defs) + 1}"
            self.gmail.label_defs[lid] = body["name"]
            return {"id": lid, "name": body["name"]}
        return Req(self.gmail, "label_create", go)


class FakeGmail:
    def __init__(self):
        self.msgs, self.calls, self.faults, self.n = {}, [], [], 0
        self.lock = threading.Lock()

    def add(self, raw, labels=("INBOX",), thread="t1"):
        self.n += 1
        mid = f"m{self.n}"
        self.msgs[mid] = {"id": mid, "threadId": thread, "raw": raw, "labelIds": set(labels),
                          "internalDate": "1000"}
        return mid

    def fail(self, name, error, **kw):
        self.faults.append({"name": name, "error": error, **kw})

    def users(self):
        return self

    def messages(self):
        return self

    def threads(self):
        return self

    def getProfile(self, userId):
        return Req(self, "profile", lambda: {"emailAddress": ACCOUNT})

    def get(self, userId, id, format="raw", **_):
        if format == "minimal":  # threads().get
            return Req(self, "thread", lambda: {"messages": [
                {"id": k} for k, v in self.msgs.items() if v["threadId"] == id]})

        def go():
            if id not in self.msgs:
                raise http(404)
            m = self.msgs[id]
            return {"id": id, "threadId": m["threadId"], "labelIds": sorted(m["labelIds"]),
                    "internalDate": m["internalDate"], "sizeEstimate": len(m["raw"]),
                    "raw": urlsafe_b64encode(m["raw"]).decode()}
        return Req(self, "get", go)

    def labels(self):
        return FakeLabels(self)

    def list(self, userId, q=None, pageToken=None, maxResults=100, includeSpamTrash=False, labelIds=None, **_):
        def go():  # like Gmail: Trash and Spam are left out unless asked for; the search text is not interpreted
            found = [{"id": k} for k, v in self.msgs.items()
                     if (includeSpamTrash or not v["labelIds"] & {"TRASH", "SPAM"})
                     and (not labelIds or set(labelIds) <= v["labelIds"])]
            return {"messages": found} if found else {}
        return Req(self, "list", go)

    def insert(self, userId, body, internalDateSource=None):
        def go():
            with self.lock:
                mid = self.add(urlsafe_b64decode(body["raw"]), ("INBOX", "UNREAD"), body["threadId"])
            return {"id": mid}
        return Req(self, "insert", go)

    def modify(self, userId, id, body):
        def go():
            m = self.msgs[id]
            m["labelIds"] |= set(body.get("addLabelIds", []))
            m["labelIds"] -= set(body.get("removeLabelIds", []))
            return {}
        return Req(self, "modify", go)

    def trash(self, userId, id):
        def go():
            self.msgs[id]["labelIds"] = (self.msgs[id]["labelIds"] - {"INBOX"}) | {"TRASH"}
            return {}
        return Req(self, "trash", go)

    def untrash(self, userId, id):
        def go():
            self.msgs[id]["labelIds"] = (self.msgs[id]["labelIds"] - {"TRASH"}) | {"INBOX"}
            return {}
        return Req(self, "untrash", go)


class RecoveryBase(TestCase):
    def setUp(self):
        self._t = TemporaryDirectory()
        self.addCleanup(self._t.cleanup)
        self.gmail = FakeGmail()
        self.mid = self.gmail.add(make_raw())
        self.archive = Archive(Path(self._t.name) / "arch", ACCOUNT)
        self.journal = Journal(Path(self._t.name) / "ops.db")
        self.ops = GmailOperations(self.gmail, self.archive, self.journal)
        patcher = patch.object(ops, "sleep", lambda s: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fail_through_backoff(self, name):
        """A 500 that outlasts with_backoff's retries (it retries idempotent calls)."""
        for _ in range(6):
            self.gmail.fail(name, http(500))

    def copies(self):
        return [k for k, m in self.gmail.msgs.items() if MARK in m["raw"]]

    def assert_invariant(self):
        """Original trashed => archive verified and a stripped copy exists."""
        original = self.gmail.msgs[self.mid]
        if "TRASH" in original["labelIds"]:
            raw, _ = self.archive.read(self.mid)
            self.assertEqual(raw, original["raw"])
            self.assertTrue(self.copies())
            for key in self.copies():
                self.assertNotIn(b"a.pdf", self.gmail.msgs[key]["raw"])

    def assert_not_trashed(self):
        self.assertNotIn("TRASH", self.gmail.msgs[self.mid]["labelIds"])

    def pending(self):
        return self.journal.pending(ACCOUNT)[0]


class ReplaceFailureTests(RecoveryBase):
    def test_429_on_get_is_retried(self):
        self.gmail.fail("get", http(429))
        self.assertEqual(self.ops.optimize(self.mid, apply=True)["state"], "complete")
        self.assert_invariant()

    def test_persistent_500_gives_up_and_nothing_trashed(self):
        self.gmail.fail("get", http(500), keep=True)
        with self.assertRaises(HttpError):
            self.ops.optimize(self.mid, apply=True)
        self.assert_not_trashed()

    def test_timeout_during_insert_never_trashes_original(self):
        self.gmail.fail("insert", TimeoutError("timed out"))
        with self.assertRaises(TimeoutError):
            self.ops.optimize(self.mid, apply=True)
        self.assert_not_trashed()
        self.assertEqual(self.pending()["state"], "inserting")

    def test_lost_insert_response_resume_does_not_duplicate(self):
        def effect():
            self.gmail.insert("me", {"raw": urlsafe_b64encode(
                self.ops._expected_copy(self.pending())).decode(), "threadId": "t1"}).fn()
        self.gmail.fail("insert", TimeoutError("lost"), effect=effect)
        with self.assertRaises(TimeoutError):
            self.ops.optimize(self.mid, apply=True)
        done = self.ops.run(self.pending()["id"], retry_insert=True)
        self.assertEqual(done["state"], "complete")
        self.assertEqual(len(self.copies()), 1)
        self.assert_invariant()

    def test_500_on_trash_then_resume_completes(self):
        self.fail_through_backoff("trash")
        with self.assertRaises(HttpError):
            self.ops.optimize(self.mid, apply=True)
        op = self.pending()
        self.assertEqual(op["state"], "trashing")
        self.assertEqual(self.ops.run(op["id"])["state"], "complete")
        self.assert_invariant()

    def test_crash_after_trash_before_journal_resume_completes(self):
        self.gmail.fail("trash", KeyboardInterrupt(), after=True)
        with self.assertRaises(KeyboardInterrupt):
            self.ops.optimize(self.mid, apply=True)
        self.assertEqual(self.ops.run(self.pending()["id"])["state"], "complete")
        self.assert_invariant()

    def test_ctrl_c_during_verify_leaves_original_active_and_resumable(self):
        self.gmail.fail("get", KeyboardInterrupt(), skip=3)
        with self.assertRaises(KeyboardInterrupt):
            self.ops.optimize(self.mid, apply=True)
        self.assert_not_trashed()
        self.assertEqual(self.ops.run(self.pending()["id"])["state"], "complete")
        self.assert_invariant()

    def test_corrupt_inserted_copy_never_trashes_original(self):
        orig = self.gmail.insert

        def bad(userId, body, internalDateSource=None):
            raw = urlsafe_b64decode(body["raw"]).replace(b"body text", b"BODY TEXT")
            return orig(userId, {**body, "raw": urlsafe_b64encode(raw).decode()})
        self.gmail.insert = bad
        with self.assertRaises(ValueError):
            self.ops.optimize(self.mid, apply=True)
        self.assert_not_trashed()

    def test_disk_full_during_archive_write_blocks_everything(self):
        with patch("mailvault.storage.archive.write_durable", side_effect=OSError(28, "full")):
            with self.assertRaises(OSError):
                self.ops.optimize(self.mid, apply=True)
        self.assertNotIn("insert", self.gmail.calls)
        self.assertEqual(self.journal.history(ACCOUNT), [])
        self.assertFalse(self.archive.path(self.mid).exists())
        self.assertEqual(list(self.archive.directory.iterdir()), [])

    def test_archive_corrupted_before_resume_blocks_trash(self):
        self.fail_through_backoff("trash")
        with self.assertRaises(HttpError):
            self.ops.optimize(self.mid, apply=True)
        (self.archive.path(self.mid) / "original.eml").write_bytes(b"garbage")
        with self.assertRaises(ValueError):
            self.ops.run(self.pending()["id"])
        self.assert_not_trashed()

    def test_archive_missing_before_resume_blocks_trash(self):
        self.fail_through_backoff("trash")
        with self.assertRaises(HttpError):
            self.ops.optimize(self.mid, apply=True)
        shutil.rmtree(self.archive.path(self.mid))
        with self.assertRaises((ValueError, OSError)):
            self.ops.run(self.pending()["id"])
        self.assert_not_trashed()

    def test_message_already_in_trash_is_refused(self):
        self.gmail.msgs[self.mid]["labelIds"] = {"TRASH"}
        with self.assertRaises(ValueError):
            self.ops.optimize(self.mid, apply=True)
        self.assertEqual(self.journal.history(ACCOUNT), [])

    def test_same_message_twice_is_refused(self):
        self.ops.optimize(self.mid, apply=True)
        with self.assertRaises(ValueError):
            self.ops.optimize(self.mid, apply=True)
        self.assertEqual(len(self.copies()), 1)

    def test_same_message_twice_while_pending_is_refused(self):
        self.fail_through_backoff("trash")
        with self.assertRaises(HttpError):
            self.ops.optimize(self.mid, apply=True)
        with self.assertRaises(Exception):
            self.ops.optimize(self.mid, apply=True)
        self.assertEqual(len(self.copies()), 1)

    def test_source_relabelled_mid_run_blocks_trash(self):
        orig = self.gmail.insert

        def insert_then_relabel(userId, body, internalDateSource=None):
            request = orig(userId, body)
            inner = request.fn

            def go():
                result = inner()
                self.gmail.msgs[self.mid]["labelIds"].add("STARRED")
                return result
            request.fn = go
            return request
        self.gmail.insert = insert_then_relabel
        with self.assertRaises(ValueError):
            self.ops.optimize(self.mid, apply=True)
        self.assert_not_trashed()

    def test_concurrent_runs_of_same_operation_do_not_duplicate(self):
        self.fail_through_backoff("trash")
        with self.assertRaises(HttpError):
            self.ops.optimize(self.mid, apply=True)
        op_id = self.pending()["id"]

        def go():
            try:
                self.ops.run(op_id)
            except Exception:
                pass
        threads = [threading.Thread(target=go) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(self.journal.get(op_id, ACCOUNT)["state"], "complete")
        self.assertEqual(len(self.copies()), 1)
        self.assert_invariant()


class UndoRestoreTests(RecoveryBase):
    def done(self):
        return self.ops.optimize(self.mid, apply=True)

    def test_undo_500_on_untrash_then_resume(self):
        op = self.done()
        self.fail_through_backoff("untrash")
        with self.assertRaises(HttpError):
            self.ops.undo(op["id"], apply=True)
        self.assertEqual(self.ops.undo(op["id"], apply=True)["state"], "undone")
        self.assert_not_trashed()

    def test_undo_with_archive_missing_does_not_touch_gmail(self):
        op = self.done()
        shutil.rmtree(self.archive.path(self.mid))
        before = {k: set(v["labelIds"]) for k, v in self.gmail.msgs.items()}
        with self.assertRaises((ValueError, OSError)):
            self.ops.undo(op["id"], apply=True)
        self.assertEqual(before, {k: set(v["labelIds"]) for k, v in self.gmail.msgs.items()})

    def test_undo_twice_is_idempotent(self):
        op = self.done()
        self.ops.undo(op["id"], apply=True)
        self.assertEqual(self.ops.undo(op["id"], apply=True)["state"], "undone")

    def test_undo_all_empty_and_stops_on_error(self):
        self.assertEqual(tools.undo_all(self.ops, self.journal, ACCOUNT, apply=True), [])
        self.done()
        self.fail_through_backoff("untrash")
        res = tools.undo_all(self.ops, self.journal, ACCOUNT, apply=True)
        self.assertIn("error", res[0])

    def test_restore_with_corrupted_archive_is_refused(self):
        op = self.done()
        (self.archive.path(self.mid) / "original.eml").write_bytes(b"junk")
        with self.assertRaises(ValueError):
            self.ops.restore(op["details"]["candidate_id"], self.mid, apply=True)


class VerifyAllAndBatchTests(RecoveryBase):
    def test_verify_all_reports_bad_manifest_json(self):
        self.ops.optimize(self.mid, apply=True)
        (self.archive.path(self.mid) / "manifest.json").write_text("{not json")
        report = tools.verify_all(self.archive)
        self.assertEqual((report["ok"], len(report["failed"])), (0, 1))

    def test_verify_all_survives_missing_eml(self):
        self.ops.optimize(self.mid, apply=True)
        (self.archive.path(self.mid) / "original.eml").unlink()
        self.assertEqual(len(tools.verify_all(self.archive)["failed"]), 1)

    def test_verify_all_empty_archive(self):
        self.assertEqual(tools.verify_all(self.archive), {"checked": 0, "ok": 0, "failed": []})

    def test_batch_with_zero_items(self):
        self.assertEqual(tools.batch_apply(self.ops, []), [])
        self.assertEqual(tools.batch_plan_ids(self.ops, [])["candidates"], [])

    def test_batch_with_1000_items(self):
        class Fast:
            def optimize(self, mid, *a, **k):
                return {"message_id": mid, "estimated_bytes_saved": 1}
        plan = tools.batch_plan_ids(Fast(), [f"x{i}" for i in range(1000)])
        self.assertEqual(len(plan["candidates"]), 1000)

    def test_batch_ctrl_c_propagates_after_completed_items_are_journaled(self):
        second = self.gmail.add(make_raw("Two"), thread="t2")
        self.gmail.fail("get", KeyboardInterrupt(), skip=4 + 3)
        with self.assertRaises(KeyboardInterrupt):
            tools.batch_apply(self.ops, [self.mid, second])
        self.assertEqual(self.journal.history(ACCOUNT)[-1]["state"], "complete")
        self.assertNotIn("TRASH", self.gmail.msgs[second]["labelIds"])

"""Failure injection against the replace / undo / restore state machine with a fake Gmail."""

import shutil
import threading
from base64 import urlsafe_b64decode, urlsafe_b64encode
from unittest.mock import patch

from googleapiclient.errors import HttpError

from mailvault import tools
from tests.fakes import ACCOUNT, RecoveryBase, http, make_raw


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

    def test_ctrl_c_during_verify_is_resumable(self):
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

    def test_ctrl_c_keeps_completed_batch_items(self):
        second = self.gmail.add(make_raw("Two"), thread="t2")
        self.gmail.fail("get", KeyboardInterrupt(), skip=4 + 3)
        with self.assertRaises(KeyboardInterrupt):
            tools.batch_apply(self.ops, [self.mid, second])
        self.assertEqual(self.journal.history(ACCOUNT)[-1]["state"], "complete")
        self.assertNotIn("TRASH", self.gmail.msgs[second]["labelIds"])

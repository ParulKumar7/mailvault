"""rfc822 sizes, undo-all with missing sources, name filter, reinsert, label, backoff, CLI parity, new endpoints."""
import sys
from email.message import EmailMessage
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from googleapiclient.errors import HttpError
from httplib2 import Response

from mailvault import cli
from mailvault import tools
from mailvault.gmail import operations as ops
from mailvault.gmail.mime import clean_name_pattern, name_matches, strip_attachments
from mailvault.storage.archive import Archive
from mailvault.web.server import create_app
from test_edge_recovery import ACCOUNT, MARK, FakeGmail, Req, RecoveryBase, http, make_raw


def multi_raw(subject="Multi", names=("clip.MOV", "doc.pdf", "notes.txt")):
    m = EmailMessage()
    m["From"] = "a@x.test"
    m["To"] = ACCOUNT
    m["Subject"] = subject
    m["Message-ID"] = f"<{subject}@x.test>"
    m.set_content("body")
    for name in names:
        m.add_attachment(b"D" * 3000, maintype="application", subtype="octet-stream", filename=name)
    return m.as_bytes()


class RichGmail(FakeGmail):
    """FakeGmail plus labels, message-level minimal get and rfc822msgid listing."""

    def __init__(self):
        super().__init__()
        self.labels_list = []
        self.create_conflict = False

    def get(self, userId, id, format="raw", **kw):
        if format == "minimal" and id in self.msgs:
            return Req(self, "get", lambda: {"id": id, "labelIds": sorted(self.msgs[id]["labelIds"])})
        if format == "minimal" and id.startswith("m"):
            def gone():
                raise http(404)
            return Req(self, "get", gone)
        return super().get(userId, id, format, **kw)

    def list(self, userId, q=None, **_):
        if q is None:  # labels().list
            return Req(self, "label-list", lambda: {"labels": list(self.labels_list)})
        needle = q.removeprefix("rfc822msgid:").encode()
        return Req(self, "list", lambda: {"messages": [{"id": k} for k, v in self.msgs.items() if needle in v["raw"]]})

    def insert(self, userId, body, internalDateSource=None):
        body = {"threadId": "tNEW", **body}
        return super().insert(userId, body, internalDateSource)

    def labels(self):
        return self

    def create(self, userId, body):
        def go():
            if self.create_conflict:  # another process created it first
                self.labels_list.append({"id": "Label_9", "name": body["name"]})
                raise http(409)
            self.labels_list.append({"id": "Label_1", "name": body["name"]})
            return {"id": "Label_1"}
        return Req(self, "label-create", go)


class Base(RecoveryBase):
    def setUp(self):
        super().setUp()
        self.gmail = RichGmail()
        self.mid = self.gmail.add(make_raw())
        self.ops = ops.GmailOperations(self.gmail, self.archive, self.journal)


class MimeTests(TestCase):
    def test_forwarded_message_reports_real_bytes(self):
        inner = EmailMessage()
        inner["Subject"] = "inner"
        inner.set_content("x" * 400)
        outer = EmailMessage()
        outer["Subject"] = "fw"
        outer.set_content("body")
        outer.add_attachment(inner, filename="fwd.eml")
        report = []
        strip_attachments(outer.as_bytes(), report=report)
        self.assertEqual(report[0][0], "other")
        self.assertGreater(report[0][1], 400)

    def test_name_pattern_glob_substring_case_and_validation(self):
        self.assertTrue(name_matches("*.mov", "Clip.MOV"))
        self.assertTrue(name_matches("holiday", "My-HOLIDAY-1.jpg"))
        self.assertFalse(name_matches("*.mov", "a.mov.txt"))
        self.assertIsNone(clean_name_pattern("   "))
        with self.assertRaises(ValueError):
            clean_name_pattern("x" * 101)
        with self.assertRaises(ValueError):
            clean_name_pattern("a\nb")

    def test_strip_only_matching_names(self):
        raw = multi_raw()
        report = []
        out = strip_attachments(raw, name_pattern="*.mov", report=report)
        self.assertEqual(len(report), 1)
        self.assertNotIn(b"clip.MOV", out)
        self.assertIn(b"doc.pdf", out)
        with self.assertRaises(ValueError):  # an explicitly selected part with another name is refused
            strip_attachments(raw, {(0 + 2,)}, name_pattern="*.mov")


class BackoffTests(TestCase):
    def test_retries_with_jitter_and_caps_total_wait(self):
        waits = []

        class Always:
            def __init__(self, error):
                self.error, self.calls = error, 0

            def execute(self, num_retries=0):
                self.calls += 1
                raise self.error

        request = Always(http(429))
        with self.assertRaises(HttpError):
            ops.with_backoff(request, attempts=10, pause=waits.append, max_wait=5)
        self.assertLess(sum(waits), 5)
        self.assertEqual(request.calls, len(waits) + 1)
        rate = HttpError(Response({"status": 403}), b'{"error": {"errors": [{"reason": "rateLimitExceeded"}]}}')
        request = Always(rate)
        with self.assertRaises(HttpError):
            ops.with_backoff(request, attempts=3, pause=waits.append)
        self.assertEqual(request.calls, 3)
        request = Always(http(404))
        with self.assertRaises(HttpError):
            ops.with_backoff(request, pause=waits.append)
        self.assertEqual(request.calls, 1)


class UndoAllTests(Base):
    def test_missing_source_is_recorded_and_older_operations_continue(self):
        second = self.gmail.add(make_raw("Second"), thread="t2")
        self.ops.optimize(self.mid, apply=True)
        self.ops.optimize(second, apply=True)
        del self.gmail.msgs[second]  # Trash emptied: the newer operation's source is gone
        results = tools.undo_all(self.ops, self.journal, ACCOUNT, apply=True)
        self.assertEqual(results[0]["result"], "source missing")
        self.assertEqual(results[1]["result"], "undone")
        self.assertNotIn("TRASH", self.gmail.msgs[self.mid]["labelIds"])


class NameFilterOperationTests(Base):
    def test_filter_is_journaled_and_only_matching_removed(self):
        mid = self.gmail.add(multi_raw())
        plan = self.ops.optimize(mid, name_pattern="*.mov")
        self.assertEqual(list(plan["by_type"]), ["video"])
        done = self.ops.optimize(mid, apply=True, name_pattern="*.mov")
        self.assertEqual(done["details"]["name_pattern"], "*.mov")
        copy = self.gmail.msgs[done["details"]["candidate_id"]]["raw"]
        self.assertNotIn(b"clip.MOV", copy)
        self.assertIn(b"doc.pdf", copy)

    def test_plan_vs_run_guard_with_pattern(self):
        mid = self.gmail.add(multi_raw())
        with patch.object(self.ops, "optimize", wraps=self.ops.optimize) as spy:
            result = tools.batch_apply(self.ops, [mid], limits={mid: 1}, name_pattern="*.mov")
        self.assertIn("more than the plan", result[0]["error"])
        self.assertEqual(spy.call_args.kwargs["name_pattern"], "*.mov")

    def test_invalid_pattern_refused(self):
        with self.assertRaises(ValueError):
            self.ops.optimize(self.mid, name_pattern="x" * 101)


class ReinsertTests(Base):
    def emptied(self):
        done = self.ops.optimize(self.mid, apply=True)
        del self.gmail.msgs[self.mid]
        del self.gmail.msgs[done["details"]["candidate_id"]]
        return done

    def test_reinsert_is_verified_idempotent_and_undoable(self):
        self.emptied()
        preview = self.ops.reinsert(self.mid)
        self.assertTrue(preview["can_reinsert"])
        done = self.ops.reinsert(self.mid, apply=True)
        self.assertEqual(done["state"], "complete")
        new = self.gmail.msgs[done["details"]["candidate_id"]]
        self.assertIn(b"a.pdf", new["raw"])  # the archived original, attachment included
        self.assertIn(MARK, new["raw"])
        self.assertIn("INBOX", new["labelIds"])
        count = len(self.gmail.msgs)
        again = self.ops.reinsert(self.mid, apply=True)
        self.assertEqual(again["id"], done["id"])
        self.assertEqual(len(self.gmail.msgs), count)
        self.assertTrue(self.ops.undo(done["id"])["can_undo"])
        self.assertEqual(self.ops.undo(done["id"], apply=True)["state"], "undone")
        self.assertIn("TRASH", new["labelIds"])

    def test_refused_while_original_still_in_gmail(self):
        self.ops.optimize(self.mid, apply=True)
        self.gmail.msgs[self.mid]["labelIds"] = {"INBOX"}  # present again (e.g. restored from Trash by the user)
        with self.assertRaises(ValueError):
            self.ops.reinsert(self.mid, apply=True)

    def test_lost_insert_response_resumes_without_duplicate(self):
        self.emptied()
        self.gmail.fail("insert", http(500), after=True)
        with self.assertRaises(HttpError):
            self.ops.reinsert(self.mid, apply=True)
        pending = self.journal.pending(ACCOUNT)[0]
        self.assertEqual(pending["state"], "inserting")
        before = len(self.gmail.msgs)
        self.assertEqual(self.ops.run(pending["id"])["state"], "complete")
        self.assertEqual(len(self.gmail.msgs), before)

    def test_corrupt_archive_blocks_reinsert(self):
        self.emptied()
        (self.archive.path(self.mid) / "original.eml").write_bytes(b"junk")
        with self.assertRaises(ValueError):
            self.ops.reinsert(self.mid, apply=True)

    def test_status_restorable_vs_needs_reinsert(self):
        done = self.ops.optimize(self.mid, apply=True)
        found = tools.restore_status(self.ops, self.journal, ACCOUNT, [self.mid])
        self.assertEqual(found[self.mid]["status"], "restorable")
        del self.gmail.msgs[self.mid]
        del self.gmail.msgs[done["details"]["candidate_id"]]
        found = tools.restore_status(self.ops, self.journal, ACCOUNT, [self.mid])
        self.assertEqual(found[self.mid]["status"], "needs_reinsert")


class LabelTests(Base):
    def test_label_created_journaled_and_not_copied_back_by_undo(self):
        done = self.ops.optimize(self.mid, apply=True, label=True)
        self.assertEqual(done["details"]["add_label"], "MailVault/Processed")
        copy = self.gmail.msgs[done["details"]["candidate_id"]]
        self.assertIn(done["details"]["label_id"], copy["labelIds"])
        self.assertEqual(self.ops.undo(done["id"], apply=True)["state"], "undone")
        self.assertNotIn(done["details"]["label_id"], self.gmail.msgs[self.mid]["labelIds"])

    def test_existing_label_reused_and_creation_race_handled(self):
        self.gmail.labels_list.append({"id": "Label_5", "name": "mailvault/processed"})
        self.assertEqual(self.ops._ensure_label("MailVault/Processed"), "Label_5")
        self.gmail.labels_list.clear()
        self.gmail.create_conflict = True
        self.assertEqual(self.ops._ensure_label("MailVault/Processed"), "Label_9")


class CliParityTests(TestCase):
    def test_parser_accepts_filters_on_cleanup_and_batch(self):
        for command in (["cleanup"], ["batch", "has:attachment"]):
            argv = ["mailvault", "--account", ACCOUNT, *command, "--types", "video,archives",
                    "--older-than-days", "30", "--name-pattern", "*.mov", "--min-bytes", "5"]
            with patch.object(sys, "argv", argv):
                args = cli.command_line()
            self.assertEqual((args.types, args.older_than_days, args.name_pattern, args.min_bytes),
                             (["video", "archives"], 30, "*.mov", 5))

    def test_bad_types_rejected(self):
        with patch.object(sys, "argv", ["mailvault", "--account", ACCOUNT, "cleanup", "--types", "bogus"]):
            with self.assertRaises(SystemExit):
                cli.command_line()

    def test_cleanup_plan_uses_filters(self):
        operations = MagicMock()
        operations.messages.list.return_value.execute.return_value = {"messages": [{"id": "m1"}]}
        operations.optimize.return_value = {"estimated_bytes_saved": 1, "by_type": {}}
        tools.cleanup_plan(operations, 5, 0, True, ["video"], 30, name_pattern="*.mov")
        self.assertIn("older_than:30d", operations.messages.list.call_args.kwargs["q"])
        kwargs = operations.optimize.call_args.kwargs
        self.assertEqual((kwargs["kinds"], kwargs["name_pattern"]), (["video"], "*.mov"))


class WebTests(TestCase):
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

    def test_storage_and_permissions(self):
        self.operations.gmail.getProfile.return_value.execute.return_value = {"messagesTotal": 7}
        storage = self.client.get("/api/storage").json()
        self.assertEqual(storage["estimated_trash_bytes"], 0)
        self.assertIn("Space is freed only after you empty Gmail Trash", storage["explain"])
        permissions = self.client.get("/api/permissions").json()
        self.assertEqual([item["service"] for item in permissions["scopes"]], ["Gmail"])
        self.assertTrue(permissions["scopes"][0]["does_not_allow"])
        self.assertIn("PC", permissions["data_stays_on_this_pc"])

    def test_cancel_stops_cleanup_run_and_new_plan_resets(self):
        self.assertFalse(self.client.post("/api/cleanup/cancel").json()["cancelled"])  # nothing running: no stale flag
        run = self.client.post("/api/cleanup/run", json={"items": [{"id": "a"}, {"id": "b"}]})
        self.assertEqual(run.status_code, 200)
        self.operations.messages.list.return_value.execute.return_value = {"messages": []}
        self.client.post("/api/cleanup/plan", json={})
        self.operations.optimize.return_value = {"id": "o", "state": "complete"}
        run = self.client.post("/api/cleanup/run", json={"items": [{"id": "a"}]}).json()
        self.assertFalse(run["cancelled"])

    def test_name_pattern_validation_and_passthrough(self):
        self.assertEqual(self.client.post("/api/cleanup/plan", json={"name_pattern": "x" * 101}).status_code, 422)
        self.operations.messages.list.return_value.execute.return_value = {"messages": [{"id": "m1"}]}
        self.operations.optimize.return_value = {"estimated_bytes_saved": 1, "by_type": {}}
        self.client.post("/api/cleanup/plan", json={"name_pattern": " *.MOV ", "label": True})
        kwargs = self.operations.optimize.call_args.kwargs
        self.assertEqual((kwargs["name_pattern"], kwargs["label"]), ("*.MOV", True))
        self.operations.optimize.return_value = {"id": "o", "state": "complete"}
        self.client.post("/api/cleanup/run", json={"items": [{"id": "a"}], "name_pattern": "*.mov"})
        self.assertEqual(self.operations.optimize.call_args.kwargs["name_pattern"], "*.mov")

    def test_preset_stores_name_pattern_and_plan_uses_it(self):
        body = {"presets": [{"name": "Movies", "filters": {"name_pattern": "*.mov"}}]}
        saved = self.client.put("/api/presets", json=body).json()
        self.assertEqual(saved["presets"][0]["filters"]["name_pattern"], "*.mov")
        self.operations.messages.list.return_value.execute.return_value = {"messages": [{"id": "m1"}]}
        self.operations.optimize.return_value = {"estimated_bytes_saved": 1, "by_type": {}}
        self.client.post("/api/cleanup/plan", json={"preset": "movies"})
        self.assertEqual(self.operations.optimize.call_args.kwargs["name_pattern"], "*.mov")
        too_long = {"presets": [{"name": "X", "filters": {"name_pattern": "y" * 101}}]}
        self.assertEqual(self.client.put("/api/presets", json=too_long).status_code, 422)

    def test_reinsert_endpoint_and_remove_name_pattern(self):
        self.operations.reinsert.return_value = {"state": "complete"}
        reply = self.client.post("/api/messages/reinsert", json={"original_id": "m1", "apply": True})
        self.assertEqual(reply.json(), {"state": "complete"})
        self.operations.reinsert.assert_called_once_with("m1", apply=True)
        self.assertEqual(self.client.post("/api/messages/reinsert", json={"original_id": "../x"}).status_code, 422)
        self.operations.optimize.return_value = {"estimated_bytes_saved": 1, "by_type": {}}
        self.client.post("/api/attachments/remove/preview", json={
            "items": [{"message_id": "m1", "parts": [[1]]}], "name_pattern": "*.mov"})
        self.assertEqual(self.operations.optimize.call_args.kwargs["name_pattern"], "*.mov")

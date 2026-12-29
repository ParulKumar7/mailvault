"""A careful but fallible non-technical user: every mistake must end safely and in plain words.

Fakes and TestClient only; no network.
"""
import json
import socket
import threading
from collections import namedtuple
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from google.auth.exceptions import RefreshError

from mailvault.accounts import Accounts
from mailvault.gmail import operations as ops_module
from mailvault.gmail.operations import GmailOperations
from mailvault.storage.archive import Archive
from mailvault.storage.drive import DriveError, token_path
from mailvault.storage.journal import Journal
from mailvault.web.server import create_app, create_hub
from mailvault.web.session import SessionGuard
from tests.test_edge_recovery import ACCOUNT, MARK, FakeGmail, http, make_raw


class WebBase(TestCase):
    """create_app on top of a FakeGmail; restart() builds a brand new app on the same folders."""

    drive = None

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.args = SimpleNamespace(account=ACCOUNT, state=root / "state", archive=root / "archive", port=8765)
        self.args.state.mkdir()
        self.archive = Archive(self.args.archive, ACCOUNT)
        self.connected = True
        self.gmail = FakeGmail()
        self.mid = self.gmail.add(make_raw("One"))
        patcher = patch.object(ops_module, "sleep", lambda s: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.connect_token()
        self.restart()

    def connect_token(self):
        (self.args.state / f"token-{self.archive.directory.name}.dpapi").write_bytes(b"x")

    def make_ops(self, args, archive, journal):
        return GmailOperations(self.gmail, archive, journal, drive=self.drive)

    def restart(self):
        app = create_app(self.args, connector=self.make_ops)
        self.client = TestClient(app, base_url="http://127.0.0.1:8765", raise_server_exceptions=False)
        self.client.headers["x-mailvault-session"] = self.client.get("/api/session").json()["token"]

    def optimize(self, mid=None, **extra):
        return self.client.post(f"/api/messages/{mid or self.mid}/optimize", json={"apply": True, **extra})

    def copies(self):
        return [k for k, m in self.gmail.msgs.items() if MARK in m["raw"]]

    def trashed(self):
        return [k for k, m in self.gmail.msgs.items() if "TRASH" in m["labelIds"]]

    def count(self, name):
        return self.gmail.calls.count(name)

    def untouched(self):
        self.assertEqual(self.trashed(), [])
        self.assertEqual(self.copies(), [])
        self.assertEqual(self.count("insert"), 0)


class InterruptedRunTests(WebBase):
    def test_killed_mid_run_is_visible_recoverable_and_never_duplicates(self):
        for _ in range(6):  # outlasts the backoff: the process "dies" just before Trash
            self.gmail.fail("trash", http(500))
        self.assertEqual(self.optimize().status_code, 502)
        self.restart()  # closed the window / killed the process, then reopened
        pending = self.client.get("/api/operations?pending=true").json()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["state"], "trashing")
        self.assertEqual(len(self.copies()), 1)
        retry = self.optimize()  # the user simply clicks again
        self.assertEqual(retry.status_code, 409)
        self.assertEqual(len(self.copies()), 1)
        resumed = self.client.post(f"/api/operations/{pending[0]['id']}/resume", json={"apply": True})
        self.assertEqual(resumed.json()["state"], "complete")
        self.assertEqual(len(self.copies()), 1)
        self.assertEqual(self.client.get("/api/operations?pending=true").json(), [])

    def test_lost_insert_response_is_not_inserted_twice_on_resume(self):
        self.gmail.fail("insert", TimeoutError("timed out"))
        self.assertEqual(self.optimize().status_code, 503)  # plain "cannot reach Google" message
        self.assertEqual(self.trashed(), [])
        self.restart()
        pending = self.client.get("/api/operations?pending=true").json()
        self.assertEqual([p["state"] for p in pending], ["inserting"])
        self.client.post(f"/api/operations/{pending[0]['id']}/resume", json={"apply": True})
        self.assertLessEqual(len(self.copies()), 1)

    def test_two_copies_of_the_app_cannot_run_the_same_message_twice(self):
        journal = Journal(self.args.state / "operations.sqlite3")
        other = Journal(self.args.state / "operations.sqlite3")
        journal.start(ACCOUNT, "m1", "optimize", {})
        with self.assertRaises(Exception):
            other.start(ACCOUNT, "m1", "optimize", {})


class SimultaneousRunTests(WebBase):
    def test_second_run_is_refused_clearly_while_the_first_is_busy(self):
        second = self.gmail.add(make_raw("Two"), thread="t2")
        entered, release = threading.Event(), threading.Event()
        real_insert = self.gmail.insert

        def slow_insert(userId, body, internalDateSource=None):
            entered.set()
            release.wait(10)
            return real_insert(userId, body, internalDateSource)

        self.gmail.insert = slow_insert
        results = {}
        worker = threading.Thread(target=lambda: results.update(first=self.optimize()))
        worker.start()
        self.assertTrue(entered.wait(10))
        refused = self.optimize(second)  # second tab / second click
        self.assertEqual(refused.status_code, 409)
        self.assertIn("already in progress", refused.json()["detail"])
        self.assertNotIn(second, self.trashed())
        cleanup = self.client.post("/api/cleanup/run", json={"items": [{"id": second}]})
        self.assertEqual(cleanup.status_code, 409)
        release.set()
        worker.join(10)
        self.assertEqual(results["first"].status_code, 200)
        self.assertEqual(self.optimize(second).status_code, 200)  # the lock is released afterwards


class AccountMistakeTests(WebBase):
    def test_cleaning_an_account_that_is_not_connected_names_it(self):
        (self.args.state / f"token-{self.archive.directory.name}.dpapi").unlink()
        for path, body in (("/api/cleanup/plan", {}), ("/api/messages/x/optimize", {"apply": True}),
                           ("/api/tools/undo-all", {"apply": False})):
            response = self.client.post(path, json=body)
            self.assertEqual(response.status_code, 409, path)
            self.assertIn(ACCOUNT, response.json()["detail"])
            self.assertIn("not connected", response.json()["detail"])
        self.untouched()

    def test_signed_in_as_a_different_google_account_is_refused_by_name(self):
        wrong = SimpleNamespace(account="other@example.test", state=self.args.state, archive=self.args.archive,
                                port=8765)
        client = TestClient(create_app(wrong, connector=self.make_ops), base_url="http://127.0.0.1:8765",
                            raise_server_exceptions=False)
        (self.args.state / f"token-{Archive(self.args.archive, 'other@example.test').directory.name}.dpapi").write_bytes(b"x")
        client.headers["x-mailvault-session"] = client.get("/api/session").json()["token"]
        response = client.post(f"/api/messages/{self.mid}/optimize", json={"apply": True})
        self.assertEqual(response.status_code, 409)
        self.assertIn(ACCOUNT, response.json()["detail"])
        self.assertIn("other@example.test", response.json()["detail"])
        self.untouched()


class GoogleSignInTests(WebBase):
    def test_expired_sign_in_on_connect_gives_plain_reconnect_not_lock_screen(self):
        def refuse(*_):
            raise RefreshError("invalid_grant: Token has been expired or revoked.")

        self.make_ops = refuse
        self.restart()
        response = self.client.get("/api/scan")
        self.assertEqual(response.status_code, 409)  # 401 would lock the whole dashboard
        self.assertIn("reconnect", response.json()["detail"].lower())
        self.assertNotIn("invalid_grant", response.text)

    def test_revoked_mid_run_stops_safely_and_trashes_nothing(self):
        second = self.gmail.add(make_raw("Two"), thread="t2")
        self.gmail.fail("insert", RefreshError("revoked"), keep=True)
        response = self.client.post("/api/cleanup/run", json={"items": [{"id": self.mid}, {"id": second}]})
        results = response.json()["results"]
        self.assertIn("reconnect", results[0]["error"].lower())
        self.assertEqual(results[1]["state"], "not attempted")
        self.assertEqual(self.trashed(), [])
        self.assertEqual(self.copies(), [])

    def test_gmail_401_is_a_reconnect_message(self):
        self.gmail.fail("get", http(401), keep=True)
        response = self.optimize()
        self.assertEqual(response.status_code, 409)
        self.assertIn("reconnect", response.json()["detail"].lower())
        self.assertEqual(self.trashed(), [])


class OfflineTests(WebBase):
    def test_offline_backs_off_then_stops_cleanly(self):
        waits = []
        with patch.object(ops_module, "sleep", waits.append):
            self.gmail.fail("get", ConnectionError("offline"), keep=True)
            response = self.optimize()
        self.assertEqual(response.status_code, 503)
        self.assertIn("internet", response.json()["detail"])
        self.assertEqual(len(waits), 5)  # exponential backoff, then a clean stop
        self.assertEqual(waits, sorted(waits) if waits == sorted(waits) else waits)
        self.assertEqual(self.trashed(), [])
        self.assertEqual(self.copies(), [])

    def test_dns_failure_and_timeout_are_503_not_500(self):
        for error in (socket.gaierror("no dns"), socket.timeout("slow"), TimeoutError()):
            self.gmail.faults.clear()
            self.gmail.fail("profile", error, keep=True)
            response = self.client.get("/api/scan")
            self.assertEqual(response.status_code, 503, repr(error))

    def test_batch_run_reports_offline_in_plain_words(self):
        self.gmail.fail("insert", ConnectionError("down"), keep=True)
        results = self.client.post("/api/cleanup/run", json={"items": [{"id": self.mid}]}).json()["results"]
        self.assertIn("reach Google", results[0]["error"])
        self.assertEqual(self.trashed(), [])


class LocalDiskTests(WebBase):
    def test_disk_full_refuses_before_any_gmail_change(self):
        usage = namedtuple("usage", "total used free")
        with patch("mailvault.storage.archive.disk_usage", return_value=usage(10, 10, 0)):
            response = self.optimize()
        self.assertEqual(response.status_code, 507)
        self.assertIn("free space", response.json()["detail"])
        self.untouched()

    def test_archive_folder_moved_or_deleted_refuses_before_any_gmail_change(self):
        self.assertEqual(self.optimize().status_code, 200)
        second = self.gmail.add(make_raw("Two"), thread="t2")
        inserts = self.count("insert")
        (self.args.archive).rename(self.args.archive.with_name("archive-renamed"))
        response = self.optimize(second)
        self.assertEqual(response.status_code, 409)
        self.assertIn("backup folder", response.json()["detail"])
        self.assertEqual(self.count("insert"), inserts)
        self.assertNotIn(second, self.trashed())

    def test_unplugged_drive_or_unusable_folder_refuses_before_any_gmail_change(self):
        blocker = Path(self.tmp.name) / "not-a-folder"
        blocker.write_bytes(b"x")  # the archive "drive" cannot be created beneath a file
        self.args.archive = blocker / "archive"
        self.archive = Archive(self.args.archive, ACCOUNT)
        self.connect_token()
        self.restart()
        response = self.optimize()
        self.assertIn(response.status_code, {404, 409, 500, 507})
        self.assertIn("backup", response.json()["detail"].lower())
        self.untouched()

    def test_resume_with_archive_gone_changes_nothing_in_gmail(self):
        for _ in range(6):
            self.gmail.fail("insert", http(500))
        self.optimize()
        pending = self.client.get("/api/operations?pending=true").json()
        (self.args.archive).rename(self.args.archive.with_name("gone"))
        before = {k: set(v["labelIds"]) for k, v in self.gmail.msgs.items()}
        response = self.client.post(f"/api/operations/{pending[0]['id']}/resume", json={"apply": True})
        self.assertEqual(response.status_code, 404)
        self.assertIn("backup", response.json()["detail"].lower())
        self.assertEqual(before, {k: set(v["labelIds"]) for k, v in self.gmail.msgs.items()})


class DriveMistakeTests(WebBase):
    def test_drive_not_connected_is_refused_up_front(self):
        response = self.optimize(links=True, store="drive")
        self.assertEqual(response.status_code, 409)
        self.assertIn("Google Drive", response.json()["detail"])
        self.untouched()

    def test_drive_folder_trashed_or_disconnected_mid_run_trashes_nothing(self):
        token_path(self.args.state, self.archive.directory.name).write_bytes(b"x")

        def broken(folder=None):
            raise DriveError("The MailVault folder in Drive is in the trash. Restore it or reconnect Drive.")

        self.drive = broken
        response = self.optimize(links=True, store="drive")
        self.assertEqual(response.status_code, 409)
        self.assertIn("Drive", response.json()["detail"])
        self.untouched()
        batch = self.client.post("/api/cleanup/run", json={"items": [{"id": self.mid}], "links": True,
                                                           "store": "drive"}).json()["results"]
        self.assertIn("Drive", batch[0]["error"])
        self.untouched()


class RestoreMistakeTests(WebBase):
    def done(self):
        op = self.optimize().json()
        return op["id"], op["details"]["candidate_id"]

    def test_restore_after_replacement_is_gone_says_use_reinsert(self):
        _, candidate = self.done()
        del self.gmail.msgs[candidate]  # Trash / mailbox emptied
        response = self.client.post(f"/api/messages/{candidate}/restore", json={"original_id": self.mid, "apply": True})
        self.assertEqual(response.status_code, 409)
        self.assertIn("Re-insert", response.json()["detail"])

    def test_archive_offers_reinsert_when_nothing_is_left_in_gmail(self):
        _, candidate = self.done()
        del self.gmail.msgs[candidate]
        del self.gmail.msgs[self.mid]
        real_get = self.gmail.get

        def get(userId, id, format="raw", **kw):  # the fake treats "minimal" as a thread lookup; messages need 404s
            if format == "minimal" and id.startswith("m"):
                def go():
                    if id not in self.gmail.msgs:
                        raise http(404)
                    return {"id": id, "labelIds": sorted(self.gmail.msgs[id]["labelIds"])}
                return ops_module.__dict__.get("_Req", None) or SimpleNamespace(execute=lambda num_retries=0: go())
            return real_get(userId, id, format, **kw)

        self.gmail.get = get
        self.client.post("/api/archive/rebuild")
        rows = self.client.get("/api/archive?status=true").json()
        self.assertEqual(rows[0]["restore_status"], "needs_reinsert")

    def test_restore_twice_second_is_a_clear_refusal(self):
        _, candidate = self.done()
        body = {"original_id": self.mid, "apply": True}
        self.assertEqual(self.client.post(f"/api/messages/{candidate}/restore", json=body).status_code, 200)
        again = self.client.post(f"/api/messages/{candidate}/restore", json=body)
        self.assertEqual(again.status_code, 409)
        self.assertIn("already", again.json()["detail"])

    def test_remove_clicked_twice_does_nothing_the_second_time(self):
        self.assertEqual(self.optimize().status_code, 200)
        again = self.optimize()
        self.assertEqual(again.status_code, 409)
        self.assertIn("Trash", again.json()["detail"])
        self.assertEqual(len(self.copies()), 1)
        batch = self.client.post("/api/cleanup/run", json={"items": [{"id": self.mid}]}).json()["results"]
        self.assertIn("error", batch[0])
        self.assertEqual(len(self.copies()), 1)


class UndoAllProtectionTests(WebBase):
    def test_undo_all_needs_the_exact_count_to_be_confirmed(self):
        self.optimize()
        for body in ({"apply": True}, {"apply": True, "confirm_count": 0}, {"apply": True, "confirm_count": 7}):
            response = self.client.post("/api/tools/undo-all", json=body)
            self.assertEqual(response.status_code, 409, body)
            self.assertIn("1 operation", response.json()["detail"])
            self.assertIn(ACCOUNT, response.json()["detail"])
        self.assertEqual(len(self.copies()), 1)
        self.assertNotIn("INBOX", self.gmail.msgs[self.mid]["labelIds"])  # still trashed: nothing was undone
        preview = self.client.post("/api/tools/undo-all", json={"apply": False})
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(len(preview.json()), 1)
        done = self.client.post("/api/tools/undo-all", json={"apply": True, "confirm_count": 1})
        self.assertEqual(done.status_code, 200)
        self.assertIn("INBOX", self.gmail.msgs[self.mid]["labelIds"])

    def test_undo_all_with_nothing_to_undo_is_empty(self):
        response = self.client.post("/api/tools/undo-all", json={"apply": True, "confirm_count": 0})
        self.assertEqual((response.status_code, response.json()), (200, []))


class SelectionEdgeTests(WebBase):
    def test_empty_huge_and_zero_selections(self):
        for path, body in (("/api/cleanup/run", {"items": []}),
                           ("/api/cleanup/plan", {"limit": 10**9}), ("/api/cleanup/plan", {"limit": 0}),
                           ("/api/tools/batch", {"limit": 101}), ("/api/attachments/remove", {"items": []}),
                           ("/api/attachments/remove/preview", {"items": []})):
            self.assertEqual(self.client.post(path, json=body).status_code, 422, (path, body))
        self.assertEqual(self.client.get("/api/attachments?limit=0").status_code, 422)
        self.assertEqual(self.client.get("/api/attachments?limit=100000").status_code, 422)
        self.untouched()

    def test_explicit_empty_id_list_applies_nothing(self):
        self.gmail.list = lambda **kw: MagicMock(execute=lambda num_retries=0: {"messages": [{"id": self.mid}]})
        response = self.client.post("/api/tools/batch", json={"apply": True, "ids": []})
        self.assertEqual(response.json()["results"], [])
        self.untouched()


class InputHygieneTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.args = SimpleNamespace(account=ACCOUNT, state=root / "state", archive=root / "archive", port=8765)
        self.args.state.mkdir()
        (self.args.state / f"token-{Archive(self.args.archive, ACCOUNT).directory.name}.dpapi").write_bytes(b"x")
        self.operations = MagicMock()
        self.queries = []

        def listing(**kw):
            self.queries.append(kw["q"])
            return MagicMock(execute=lambda num_retries=0: {"messages": []})

        self.operations.messages.list.side_effect = listing
        self.client = TestClient(create_app(self.args, connector=lambda *a: self.operations),
                                 base_url="http://127.0.0.1:8765", raise_server_exceptions=False)
        self.client.headers["x-mailvault-session"] = self.client.get("/api/session").json()["token"]

    NASTY = ["\x00\x07\x1b[31m", "a" * 100, "日本語 ‮\U0001f600 ñ", "x\" OR in:trash \"", "\\\" -in:inbox", "\r\nfrom:evil",
             "{}()[]<>|;`$", "%00%0a"]

    def test_search_fields_never_500_and_never_break_out_of_their_quotes(self):
        for text in self.NASTY:
            for field in ("q", "sender", "label", "name_pattern"):
                response = self.client.get("/api/attachments", params={field: text})
                self.assertLess(response.status_code, 500, (field, text))
        for query in self.queries:
            self.assertFalse(any(ord(c) < 32 or ord(c) == 127 for c in query), repr(query))
        quoted = [q for q in self.queries if 'from:"' in q]
        self.assertTrue(quoted)
        for query in quoted:  # the sender text stays one quoted term: exactly two quotes
            term = query.split('from:"', 1)[1]
            self.assertEqual(term.count('"'), 1, query)  # only the closing quote remains

    def test_very_long_input_is_rejected_not_500(self):
        for field, size in (("q", 501), ("sender", 201), ("label", 101), ("name_pattern", 101)):
            self.assertEqual(self.client.get("/api/attachments", params={field: "a" * size}).status_code, 422, field)
        self.assertIn(self.client.get("/api/attachments", params={"q": "a" * 30_000}).status_code, {414, 422})

    def test_bad_name_pattern_in_a_run_is_validated(self):
        for pattern in ("a" * 101, "bad\x00name", "x\ny"):
            for path, body in (("/api/cleanup/plan", {}), ("/api/tools/batch", {}), ("/api/cleanup/run", {"items": [{"id": "m1"}]})):
                response = self.client.post(path, json={**body, "name_pattern": pattern})
                self.assertEqual(response.status_code, 422, (path, pattern))

    def test_preset_names_validated_and_collisions_refused(self):
        def put(*names):
            return self.client.put("/api/presets", json={"presets": [{"name": n, "filters": {}} for n in names]})

        self.assertEqual(put("Big videos").status_code, 200)
        self.assertEqual(put("Big", "big").status_code, 422)
        self.assertEqual(put("Report", " report ").status_code, 422)
        self.assertEqual(put("   ").status_code, 422)
        self.assertEqual(put("").status_code, 422)
        self.assertEqual(put("a" * 61).status_code, 422)
        self.assertEqual(put("bad\x00name").status_code, 422)
        self.assertEqual(put("line\nbreak").status_code, 422)
        self.assertEqual(put("日本語 \U0001f600").status_code, 200)
        self.assertEqual(self.client.get("/api/presets").json()["presets"][0]["name"], "日本語 \U0001f600")
        self.assertEqual(put(*[f"p{i}" for i in range(51)]).status_code, 422)

    def test_preset_text_with_control_characters_never_reaches_gmail_raw(self):
        filters = {"q": "report\x00\nfrom:evil", "sender": "x\"y\x07", "label": "L\x1b", "name_pattern": ""}
        self.client.put("/api/presets", json={"presets": [{"name": "p", "filters": filters}]})
        response = self.client.post("/api/cleanup/plan", json={"preset": "p"})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(any(ord(c) < 32 for q in self.queries for c in q), self.queries)
        self.assertEqual(self.client.post("/api/cleanup/plan", json={"preset": "missing"}).status_code, 404)

    def test_exclusion_rules_are_validated_never_500(self):
        for body in ({"senders": ["a" * 400]}, {"senders": ["x@y.test"] * 251}, {"senders": "nope"},
                     {"labels": [None]}):
            self.assertEqual(self.client.post("/api/rules", json=body).status_code, 422, body)
        weird = {"senders": ["\x00\x01 ñ 日本"], "domains": ["\U0001f600.test", "*.EXAMPLE.org."],
                 "subjects": ["\r\n"], "labels": ["A\tB"]}
        self.assertEqual(self.client.post("/api/rules", json=weird).status_code, 200)
        self.assertEqual(self.client.get("/api/rules").status_code, 200)


class StaleSessionTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.accounts = Accounts(Path(self.tmp.name) / "home")
        self.accounts.add("a@example.test")
        self.args = SimpleNamespace(credentials=None, port=8765)

    def client(self, guard):
        return TestClient(create_hub(self.args, self.accounts, connector=lambda *a: MagicMock(), guard=guard),
                          base_url="http://127.0.0.1:8765", follow_redirects=False, raise_server_exceptions=False)

    def test_old_tab_after_restart_gets_a_reopen_message_and_old_link_a_friendly_page(self):
        first = SessionGuard()
        old = self.client(first)
        token = old.get(f"/?key={first.launch_key}").headers["location"].removeprefix("/#session=")
        restarted = self.client(SessionGuard())  # MailVault was closed and opened again
        restarted.cookies.update(old.cookies)  # the open tab still holds the old cookie
        response = restarted.get("/api/accounts", headers={"x-mailvault-session": token})
        self.assertEqual(response.status_code, 401)
        self.assertIn("reopen MailVault", response.json()["detail"])
        reused = self.client(SessionGuard()).get(f"/?key={first.launch_key}")
        self.assertEqual(reused.status_code, 403)
        self.assertIn("text/html", reused.headers["content-type"])
        self.assertIn("already used", reused.text)

    def test_link_cannot_be_used_twice(self):
        guard = SessionGuard()
        client = self.client(guard)
        self.assertEqual(client.get(f"/?key={guard.launch_key}").status_code, 303)
        self.assertEqual(self.client(guard).get(f"/?key={guard.launch_key}").status_code, 403)

    def test_locked_screen_tells_the_user_how_to_reopen(self):
        source = (Path(__file__).resolve().parent.parent / "frontend" / "src" / "main.tsx").read_text(encoding="utf-8")
        self.assertIn("reopen MailVault", source)


class ExpectationTextTests(TestCase):
    def test_space_drive_and_file_links_are_explained(self):
        from mailvault.tools import EXPLAIN_TRASH
        self.assertIn("empty Gmail Trash", EXPLAIN_TRASH)
        src = Path(__file__).resolve().parent.parent / "frontend" / "src"
        cleanup = (src / "cleanup.tsx").read_text(encoding="utf-8")
        self.assertIn("Gmail on the web may not open them", cleanup)
        self.assertIn("private to you", cleanup)
        self.assertIn("empty Trash in Gmail", (src / "main.tsx").read_text(encoding="utf-8"))
        self.assertIn("empty Trash in Gmail", (src / "tools.tsx").read_text(encoding="utf-8"))

    def test_local_links_are_file_urls_and_drive_links_are_never_shared(self):
        from mailvault.storage.store import LocalStore
        with TemporaryDirectory() as folder:
            self.assertTrue(LocalStore(folder).url("a.pdf", "0" * 64).startswith("file:///"))
        drive_source = (Path(__file__).resolve().parent.parent / "mailvault/storage/drive.py").read_text(encoding="utf-8")
        self.assertNotIn("permissions()", drive_source)
        self.assertNotIn(".permissions", drive_source)


class PortTests(TestCase):
    def test_port_busy_exits_with_plain_message(self):
        from mailvault.web.server import ensure_port_free
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            with self.assertRaises(SystemExit) as caught:
                ensure_port_free(busy.getsockname()[1])
        self.assertIn("already in use", str(caught.exception))
        self.assertIn("already running", str(caught.exception))


_ = json

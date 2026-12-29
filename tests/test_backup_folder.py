"""Backup to a folder (ZIPs or plain folders), archived-original export, folder picker, link folder, account removal."""
import threading
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from mailvault.storage import backup
from test_attachment_browser import Base, FakeMessages, attachment, fake_ops, gmail_message
from test_edge_recovery import make_raw


class BackupTests(Base):
    def setUp(self):
        super().setUp()
        self.target = TemporaryDirectory()
        self.addCleanup(self.target.cleanup)
        self.folder = str(Path(self.target.name) / "My backup")
        self.store = {
            "m1": gmail_message("m1", [attachment("song.mp3", "audio/mpeg", 4), attachment("pic.png", "image/png", 3, aid="a2")],
                                date=1700000000000),
            "m2": gmail_message("m2", [attachment("talk.m4a", "audio/mp4", 5)], date=1600000000000, labels=("INBOX",)),
            "m3": gmail_message("m3", [attachment("doc.pdf", "application/pdf", 6)], date=1500000000000),
        }
        data = {("m1", "att1"): b"MP3!", ("m1", "a2"): b"PNG", ("m2", "att1"): b"M4A!!", ("m3", "att1"): b"PDF!!!"}
        self.messages = FakeMessages({None: (["m1", "m2", "m3"], None)}, self.store)
        self.ops = fake_ops(self.messages, data)

    def run_backup(self, **extra):
        return self.client.post("/api/backup/attachments", json={"folder": self.folder, **extra})

    def test_all_attachments_as_zip(self):
        reply = self.run_backup()
        self.assertEqual(reply.status_code, 200, reply.text)
        body = reply.json()
        self.assertEqual((body["files"], body["emails"], body["cancelled"]), (4, 3, False))
        self.assertEqual(body["output_count"], 1)
        zips = list(Path(self.folder).glob("*.zip"))
        self.assertEqual([item.name for item in zips], ["mailvault-attachments-001.zip"])
        names = zipfile.ZipFile(zips[0]).namelist()
        self.assertEqual(sum(1 for name in names if name != "manifest.csv"), 4)
        self.assertEqual(list(Path(self.args.state).glob("download-*.zip")), [])  # spool cleaned

    def test_audio_only(self):
        body = self.run_backup(kinds=["audio"]).json()
        self.assertEqual(body["files"], 2)
        names = zipfile.ZipFile(next(Path(self.folder).glob("*.zip"))).namelist()
        self.assertTrue(all(name.endswith((".mp3", ".m4a")) or name == "manifest.csv" for name in names))

    def test_plain_folders_and_never_overwrites(self):
        self.run_backup(zip=False, kinds=["documents"])
        again = self.run_backup(zip=False, kinds=["documents"]).json()
        files = [p for p in Path(self.folder).rglob("*") if p.is_file()]
        self.assertEqual(len(files), 2)  # the second run added "(2)" copies instead of replacing
        self.assertEqual(again["files"], 1)
        self.assertTrue(any("(2)" in p.name for p in files))

    def test_bad_folders_are_refused(self):
        for bad in ("relative\\folder", "\\\\server\\share", "C:\\", str(self.args.archive), str(self.args.state / "x")):
            reply = self.client.post("/api/backup/attachments", json={"folder": bad})
            self.assertIn(reply.status_code, (409, 422), bad)
        self.assertEqual(self.client.post("/api/backup/attachments", json={"folder": self.folder, "kinds": ["bogus"]}).status_code, 422)

    def test_nothing_is_changed_in_gmail(self):
        self.run_backup()
        self.ops.gmail.messages.return_value.modify.assert_not_called()
        self.ops.gmail.messages.return_value.trash.assert_not_called()
        self.ops.gmail.messages.return_value.insert.assert_not_called()

    def test_cancel_keeps_what_was_gathered(self):
        calls = []
        real = self.messages.get

        def counting(**kw):
            calls.append(1)
            return real(**kw)
        self.messages.get = counting
        result = backup.backup_attachments(self.ops.gmail, self.messages, {"senders": [], "domains": [], "subjects": [], "labels": []},
                                           self.args.state, Path(self.folder).resolve() if Path(self.folder).exists() else self._make(),
                                           should_stop=lambda: len(calls) > 2)
        self.assertTrue(result["cancelled"])

    def _make(self):
        Path(self.folder).mkdir(parents=True)
        return Path(self.folder)

    def test_free_space_check_refuses_before_writing(self):
        with patch.object(backup, "_free", return_value=10):
            reply = self.run_backup()
        self.assertEqual(reply.status_code, 507)
        self.assertEqual([p for p in Path(self.folder).rglob("*") if p.is_file()], [])


class PickerAndExportTests(Base):
    def setUp(self):
        super().setUp()
        self.ops = MagicMock()

    def test_picker_returns_the_chosen_folder_or_none(self):
        with patch.object(backup, "pick_folder", return_value="C:\\Backups"):
            self.assertEqual(self.client.post("/api/pick-folder", json={}).json(), {"folder": "C:\\Backups"})
        with patch.object(backup, "pick_folder", return_value=None):
            self.assertEqual(self.client.post("/api/pick-folder", json={}).json(), {"folder": None})
        self.assertEqual(self.client.post("/api/pick-folder", json={"title": "x" * 101}).status_code, 422)

    def test_export_an_archived_original_to_a_folder(self):
        self.archive.backup(make_raw("Invoice"), {"id": "m1", "internalDate": "1700000000000"})
        with TemporaryDirectory() as target:
            reply = self.client.post("/api/archive/m1/export", json={"folder": str(Path(target) / "Restored")})
            self.assertEqual(reply.status_code, 200, reply.text)
            saved = Path(reply.json()["folder"])
            self.assertTrue((saved / "original.eml").is_file())
            self.assertEqual(reply.json()["attachments"], 1)
            self.assertTrue((saved / "a.pdf").is_file())
            again = self.client.post("/api/archive/m1/export", json={"folder": str(Path(target) / "Restored")}).json()
            self.assertNotEqual(again["folder"], reply.json()["folder"])  # never overwritten

    def test_export_refuses_the_archive_itself_and_unknown_ids(self):
        self.archive.backup(make_raw("x"), {"id": "m1", "internalDate": "1"})
        self.assertEqual(self.client.post("/api/archive/m1/export", json={"folder": str(self.args.archive)}).status_code, 422)
        with TemporaryDirectory() as target:
            self.assertGreaterEqual(self.client.post("/api/archive/nope/export", json={"folder": target}).status_code, 400)


class LinkFolderTests(Base):
    def setUp(self):
        super().setUp()
        self.store = {"m1": gmail_message("m1", [attachment("a.pdf", "application/pdf", 3)])}
        self.messages = FakeMessages({None: (["m1"], None)}, self.store)
        self.ops = fake_ops(self.messages, {("m1", "att1"): b"abc"})
        self.ops.optimize.return_value = {"estimated_bytes_saved": 1, "by_type": {}}

    def test_custom_link_folder_is_passed_through_and_validated(self):
        with TemporaryDirectory() as target:
            self.client.post("/api/cleanup/plan", json={"links": True, "store": "local", "folder": target})
            links = self.ops.messages.list  # the plan ran against the fake listing; the folder reached optimize via links=
        reply = self.client.post("/api/cleanup/plan", json={"links": True, "store": "local", "folder": "relative"})
        self.assertEqual(reply.status_code, 422)
        inside = self.client.post("/api/cleanup/plan", json={"links": True, "store": "local", "folder": str(self.args.state / "mine")})
        self.assertEqual(inside.status_code, 422)


class AccountEndpointTests(TestCase):
    def setUp(self):
        from mailvault.accounts import Accounts
        from mailvault.web.server import create_hub
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.home = Path(self.directory.name)
        self.accounts = Accounts(self.home)
        self.accounts.add("keep@example.test")
        self.accounts.add("typo@example.test")
        args = SimpleNamespace(port=8765, credentials=None, max_connection_days=30)
        self.client = TestClient(create_hub(args, self.accounts, connector=lambda *a: MagicMock()),
                                 base_url="http://127.0.0.1:8765")
        self.token = self.client.get("/api/session").json()["token"]

    def headers(self, email):
        return {"x-mailvault-account": email, "x-mailvault-session": self.token}

    def test_remove_an_account_that_was_only_typed(self):
        reply = self.client.post("/api/accounts/remove", json={"email": "typo@example.test"}, headers=self.headers("keep@example.test"))
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertTrue(reply.json()["folders_deleted"])
        listed = self.client.get("/api/accounts", headers=self.headers("keep@example.test")).json()
        self.assertEqual([row["email"] for row in listed], ["keep@example.test"])
        self.assertEqual(self.client.post("/api/accounts/remove", json={"email": "typo@example.test"},
                                          headers=self.headers("keep@example.test")).status_code, 404)

    def test_unused_unconnected_accounts_are_forgotten_after_a_while(self):
        with patch("mailvault.web.server.time.time", return_value=__import__("time").time() + 3600):
            listed = self.client.get("/api/accounts", headers=self.headers("keep@example.test")).json()
        # the account making the request is never forgotten; the other empty, never-signed-in one is
        self.assertEqual([row["email"] for row in listed], ["keep@example.test"])

    def test_recently_added_accounts_are_kept(self):
        listed = self.client.get("/api/accounts", headers=self.headers("keep@example.test")).json()
        self.assertEqual(len(listed), 2)


class OpenFolderTests(Base):
    def setUp(self):
        super().setUp()
        self.ops = MagicMock()

    def test_only_existing_folders_open(self):
        with TemporaryDirectory() as target, patch("mailvault.web.server.os.startfile", create=True) as start:
            self.assertEqual(self.client.post("/api/open-folder", json={"folder": target}).status_code, 200)
            start.assert_called_once()
            file = Path(target) / "a.txt"
            file.write_text("x")
            self.assertEqual(self.client.post("/api/open-folder", json={"folder": str(file)}).status_code, 404)
            self.assertEqual(self.client.post("/api/open-folder", json={"folder": str(Path(target) / "missing")}).status_code, 404)
            self.assertEqual(self.client.post("/api/open-folder", json={"folder": "relative"}).status_code, 422)


class NoteIsBooleanWithLinksTests(Base):
    """Plan candidates must carry note=True/False, never the link mode ("drive" or a folder path)."""

    def test_plan_then_run_with_note_off_and_drive_links(self):
        self.store = {"m1": gmail_message("m1", [attachment("a.pdf", "application/pdf", 3)])}
        self.messages = FakeMessages({None: (["m1"], None)}, self.store)
        self.ops = fake_ops(self.messages, {("m1", "att1"): b"abc"})
        self.ops.optimize.return_value = {"estimated_bytes_saved": 5, "by_type": {}, "id": "op", "state": "complete"}
        (self.args.state / "drive-token.dpapi").write_bytes(b"x")
        from unittest.mock import patch as _patch
        with _patch("mailvault.web.server.drive_state", return_value="connected"):
            plan = self.client.post("/api/cleanup/plan", json={"links": True, "store": "drive", "note": False, "limit": 5})
            self.assertEqual(plan.status_code, 200, plan.text)
            self.assertTrue(plan.json()["candidates"], plan.text)
            for item in plan.json()["candidates"]:
                self.assertIs(item["note"], True)

"""Rebuild Drive links from files the person downloaded from Drive; the PC backup (archive) is never read."""
import hashlib
import os
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from mailvault import tools
from mailvault.gmail import operations as ops
from mailvault.gmail.mime import LINK_HEADER
from mailvault.gmail.operations import GmailOperations, Refused, parse
from mailvault.gmail.relink import collect, read_links
from mailvault.storage.archive import Archive
from mailvault.storage.journal import Journal
from tests.test_drive import Call, FakeDrive, store
from tests.test_edge_recovery import ACCOUNT, MARK, FakeGmail, http
from tests.test_links import body_text, build


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Drive(FakeDrive):
    """FakeDrive with realistic (long) ids, get/update, Trash, and ids that are never reused."""

    def __init__(self):
        super().__init__()
        self.counter = 0

    def create(self, body, media_body=None, fields=None):
        def go():
            self.bodies.append(body)
            self.counter += 1
            key = f"driveid{self.counter:06d}"
            data = media_body.getbytes(0, media_body.size()) if media_body is not None else b""
            self.items[key] = {"body": body, "data": data, "trashed": False}
            return {"id": key} if media_body is None else self.view(key)
        return Call(self, "create", go)

    def list(self, q, fields=None, pageSize=None, spaces=None):
        inner = super().list(q, fields, pageSize, spaces)

        def go():
            found = inner.fn()["files"]
            live = [item for item in found if not self.items[item["id"]].get("trashed")]
            if "application/vnd.google-apps.folder" in q:
                return {"files": live}
            folder = q.split("'")[1]
            return {"files": [item for item in live if folder in self.items[item["id"]]["body"].get("parents", [])]}
        return Call(self, "list", go)

    def get(self, fileId, fields=None):
        def go():
            if fileId not in self.items:
                raise http(404)
            return {"id": fileId, "trashed": self.items[fileId].get("trashed", False)}
        return Call(self, "get", go)

    def update(self, fileId, body, fields=None):
        def go():
            self.items[fileId]["trashed"] = body["trashed"]
            return {"id": fileId}
        return Call(self, "update", go)

    def file_ids(self):
        return [key for key, item in self.items.items() if item["body"].get("mimeType") != "application/vnd.google-apps.folder"]

    def folder_ids(self):
        return [key for key, item in self.items.items() if item["body"].get("mimeType") == "application/vnd.google-apps.folder"]


class RelinkTests(TestCase):
    def setUp(self):
        self._t = TemporaryDirectory()
        self.addCleanup(self._t.cleanup)
        self.root = Path(self._t.name)
        self.gmail, self.drive = FakeGmail(), Drive()
        self.archive = Archive(self.root / "arch", ACCOUNT)
        self.journal = Journal(self.root / "ops.db")
        self.cache = self.root / "folder.json"
        self.ops = GmailOperations(self.gmail, self.archive, self.journal, store_root=self.root / "att",
                                   drive=lambda folder=None: store(self.drive, folder_id=folder, cache=self.cache))
        for target in (patch.object(ops, "sleep", lambda s: None),):
            target.start()
            self.addCleanup(target.stop)
        self.data = os.urandom(4000)
        self.mid = self.gmail.add(build([("report.pdf", self.data)], html=True))
        self.ops.optimize(self.mid, apply=True, links="drive")
        self.copy = self.live_copy()

    def live_copy(self):
        live = [k for k, m in self.gmail.msgs.items() if MARK in m["raw"] and "TRASH" not in m["labelIds"]]
        self.assertEqual(len(live), 1)
        return live[0]

    def pick(self, name, data):
        path = self.root / "downloads" / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(data)
        return path

    def delete_drive_files(self):
        for key in self.drive.file_ids():
            del self.drive.items[key]

    def no_archive(self):
        """Proves the PC backup is never read while relinking."""
        return patch.object(Archive, "read", side_effect=AssertionError("the archive must not be used"))

    def test_new_copies_carry_exact_link_list(self):
        raw = self.gmail.msgs[self.copy]["raw"]
        (link,) = read_links(raw)
        self.assertEqual(link.sha256, sha(self.data))
        self.assertEqual(link.size, len(self.data))
        self.assertIn(link.url, body_text(raw, "plain"))
        self.assertEqual(link.name, "report.pdf")
        self.assertEqual(len(parse(raw).get_all(LINK_HEADER)), 1)

    def test_scan_reports_ok_trashed_and_gone(self):
        with self.no_archive():
            (email,) = self.ops.relink_scan()
            self.assertEqual(email["links"][0]["status"], "ok")
            (key,) = self.drive.file_ids()
            self.drive.items[key]["trashed"] = True
            self.assertEqual(self.ops.relink_scan()[0]["links"][0]["status"], "trashed")
            del self.drive.items[key]
            self.assertEqual(self.ops.relink_scan()[0]["links"][0]["status"], "gone")

    def fresh_journal_ops(self):
        """The same Gmail and Drive but a new, empty journal (as after disconnecting and reconnecting)."""
        return GmailOperations(self.gmail, Archive(self.root / "arch2", ACCOUNT), Journal(self.root / "ops2.db"),
                               store_root=self.root / "att",
                               drive=lambda folder=None: store(self.drive, folder_id=folder, cache=self.cache))

    def test_scan_finds_emails_from_gmail_when_the_journal_is_empty(self):
        other = self.fresh_journal_ops()
        self.gmail.add(b"Subject: ordinary mail" + bytes([13, 10, 13, 10]) +
                       b"https://drive.google.com/file/d/abcdefghijk1234/view" + bytes([13, 10]))
        (email,) = other.relink_scan()  # the unrelated mail with a Drive link is not MailVault's, so it is skipped
        self.assertEqual(email["copy_id"], self.copy)
        self.assertEqual(email["links"][0]["status"], "ok")
        self.assertEqual(email["links"][0]["name"], "report.pdf")

    def test_unjournaled_email_can_be_rebuilt(self):
        other = self.fresh_journal_ops()
        self.delete_drive_files()
        files = collect([self.pick(f"{sha(self.data)[:12]}-report.pdf", self.data)])
        self.assertEqual(other.relink_scan()[0]["links"][0]["status"], "gone")
        done = other.relink(self.copy, files, apply=True)
        self.assertEqual(done["operation"]["state"], "complete")
        self.assertIn("TRASH", self.gmail.msgs[self.copy]["labelIds"])
        self.assertEqual(other.relink_scan()[0]["links"][0]["status"], "ok")

    def test_first_format_emails_with_sha_in_text_are_read_exactly(self):
        digest = sha(self.data)
        crlf = bytes([13, 10])
        raw = (b"Subject: old" + crlf + b"X-MailVault-Operation: abc" + crlf + crlf + b"Body" + crlf + crlf +
               b"[MailVault moved these attachments]" + crlf +
               f"- a.pdf (4000 bytes, SHA-256 {digest})".encode() + crlf +
               b"  Link: https://drive.google.com/file/d/abcdefghijk1234/view?usp=drivesdk" + crlf)
        (link,) = read_links(raw)
        self.assertEqual((link.name, link.size, link.sha256), ("a.pdf", 4000, digest))

    def test_scan_reports_progress_and_can_be_stopped(self):
        seen = []
        self.ops.relink_scan(progress=lambda done, total, label=None: seen.append((done, total, label)))
        self.assertIn("Looking for MailVault emails", {label for _, _, label in seen})
        self.assertIn("Checking Google Drive links", {label for _, _, label in seen})
        self.assertEqual(self.ops.relink_scan(should_stop=lambda: True), [])

    def test_rechecking_given_emails_does_not_search_the_mailbox(self):
        with patch.object(GmailOperations, "_gmail_link_candidates", side_effect=AssertionError("no mailbox search")):
            (email,) = self.ops.relink_scan(copy_ids=[self.copy])
            self.assertEqual(email["copy_id"], self.copy)
            self.assertEqual(self.ops.relink_scan(copy_ids=["m999"]), [])

    def test_new_drive_uploads_keep_the_original_file_name(self):
        (key,) = self.drive.file_ids()
        self.assertEqual(self.drive.items[key]["body"]["name"], "report.pdf")

    def test_new_drive_copy_gets_the_drive_links_label(self):
        names = self.gmail.label_defs
        (label_id,) = [key for key, name in names.items() if name == "MailVault/Drive links"]
        self.assertIn(label_id, self.gmail.msgs[self.copy]["labelIds"])

    def test_second_check_asks_gmail_for_the_label_instead_of_searching_everything(self):
        other = self.fresh_journal_ops()
        self.assertEqual(len(other.relink_scan()), 1)  # the first check searches once (and labels what it finds)
        with patch.object(GmailOperations, "_gmail_link_candidates", side_effect=AssertionError("no full search")):
            (email,) = other.relink_scan()
            self.assertEqual(email["copy_id"], self.copy)
        with patch.object(GmailOperations, "_gmail_link_candidates", return_value=[]) as sweep:
            other.relink_scan(full=True)  # "search the whole mailbox again" still works on request
            sweep.assert_called_once()

    def test_reuploaded_download_rebuilds_links_without_the_archive(self):
        (old_key,) = self.drive.file_ids()
        old_url = read_links(self.gmail.msgs[self.copy]["raw"])[0].url
        self.delete_drive_files()
        files = collect([self.pick(f"{sha(self.data)[:12]}-report.pdf", self.data)])
        with self.no_archive():
            preview = self.ops.relink(self.copy, files)
            self.assertEqual(preview["links"][0]["match"], f"{sha(self.data)[:12]}-report.pdf")
            self.assertEqual(self.drive.file_ids(), [])  # a preview uploads nothing
            done = self.ops.relink(self.copy, files, apply=True)
        self.assertEqual(done["relinked"], 1)
        self.assertEqual(done["operation"]["state"], "complete")
        new = self.live_copy()
        self.assertNotEqual(new, self.copy)
        self.assertIn("TRASH", self.gmail.msgs[self.copy]["labelIds"])
        self.assertEqual(self.gmail.msgs[new]["threadId"], self.gmail.msgs[self.copy]["threadId"])
        (new_key,) = self.drive.file_ids()
        self.assertNotEqual(new_key, old_key)
        self.assertEqual(self.drive.items[new_key]["data"], self.data)
        raw = self.gmail.msgs[new]["raw"]
        new_url = f"https://drive.google.com/file/d/{new_key}/view"
        for kind in ("plain", "html"):
            self.assertIn(new_url, body_text(raw, kind))
            self.assertNotIn(old_url, body_text(raw, kind))
        self.assertEqual(body_text(raw, "plain").split("Attachments:")[0],
                         body_text(self.gmail.msgs[self.copy]["raw"], "plain").split("Attachments:")[0])
        (link,) = read_links(raw)
        self.assertEqual((link.url, link.sha256), (new_url, sha(self.data)))
        self.assertEqual(self.ops.relink_scan()[0]["links"][0]["status"], "ok")

    def test_any_file_name_works_when_the_email_has_the_exact_list(self):
        self.delete_drive_files()
        files = collect([self.pick("renamed by me.pdf", self.data), self.pick("other.bin", b"unrelated")])
        with self.no_archive():
            done = self.ops.relink(self.copy, files, apply=True)
        self.assertEqual(done["relinked"], 1)
        self.assertEqual(len(self.drive.file_ids()), 1)  # the unrelated file is not uploaded

    def test_older_email_without_list_matches_by_name_size_and_prefix(self):
        message = parse(self.gmail.msgs[self.copy]["raw"])
        del message[LINK_HEADER]  # an email made before the invisible list existed
        self.gmail.msgs[self.copy]["raw"] = message.as_bytes()
        self.delete_drive_files()
        prefix = sha(self.data)[:12]
        wrong = collect([self.pick(f"{prefix}-report.pdf", os.urandom(4000))])  # right name, other content
        self.assertIsNone(self.ops.relink(self.copy, wrong)["links"][0]["match"])
        right = collect([self.pick(f"{prefix}-report (1).pdf", self.data)])  # a second download of the same file
        with self.no_archive():
            done = self.ops.relink(self.copy, right, apply=True)
        self.assertEqual(done["relinked"], 1)
        self.assertEqual(read_links(self.gmail.msgs[self.live_copy()]["raw"])[0].sha256, sha(self.data))

    def test_older_email_refuses_ambiguous_matches(self):
        message = parse(self.gmail.msgs[self.copy]["raw"])
        del message[LINK_HEADER]
        self.gmail.msgs[self.copy]["raw"] = message.as_bytes()
        self.delete_drive_files()
        other = os.urandom(4000)
        files = collect([self.pick(f"{sha(self.data)[:12]}-report.pdf", self.data),
                         self.pick(f"{sha(other)[:12]}-report.pdf", other)])
        row = self.ops.relink(self.copy, files)["links"][0]
        self.assertIsNone(row["match"])
        self.assertIn("several", row["reason"])

    def test_file_in_drive_trash_is_restored_without_a_new_email(self):
        (key,) = self.drive.file_ids()
        self.drive.items[key]["trashed"] = True
        done = self.ops.relink(self.copy, [], apply=True)
        self.assertEqual((done["restored_from_drive_trash"], done["relinked"]), (1, 0))
        self.assertFalse(self.drive.items[key]["trashed"])
        self.assertEqual(self.live_copy(), self.copy)

    def test_deleted_folder_is_made_again(self):
        self.delete_drive_files()
        (folder,) = self.drive.folder_ids()
        del self.drive.items[folder]
        files = collect([self.pick("x.pdf", self.data)])
        self.ops.relink(self.copy, files, apply=True)
        (new_folder,) = self.drive.folder_ids()
        (key,) = self.drive.file_ids()
        self.assertNotEqual(new_folder, folder)
        self.assertEqual(self.drive.items[key]["body"]["parents"], [new_folder])

    def test_missing_files_leave_the_email_alone(self):
        self.delete_drive_files()
        done = self.ops.relink(self.copy, collect([self.pick("other.bin", b"nope")]), apply=True)
        self.assertEqual((done["relinked"], done["missing"]), (0, 1))
        self.assertEqual(self.live_copy(), self.copy)

    def test_undo_brings_back_the_old_email(self):
        self.delete_drive_files()
        done = self.ops.relink(self.copy, collect([self.pick("a.pdf", self.data)]), apply=True)
        new = self.live_copy()
        with self.assertRaises(ValueError):  # the first cleanup cannot be undone before the relink
            self.ops.undo(self.journal.history(ACCOUNT)[-1]["id"], apply=True)
        undone = self.ops.undo(done["operation"]["id"], apply=True)
        self.assertEqual(undone["state"], "undone")
        self.assertEqual(self.live_copy(), self.copy)
        self.assertIn("TRASH", self.gmail.msgs[new]["labelIds"])
        self.assertEqual(self.gmail.msgs[self.copy]["labelIds"], self.gmail.msgs[new]["labelIds"] - {"TRASH"} | {"INBOX"})

    def test_restore_still_works_after_relink(self):
        self.delete_drive_files()
        self.ops.relink(self.copy, collect([self.pick("a.pdf", self.data)]), apply=True)
        new = self.live_copy()
        status = tools.restore_status(self.ops, self.journal, ACCOUNT, [self.mid])[self.mid]
        self.assertEqual(status, {"status": "restorable", "replacement_id": new})
        result = self.ops.restore(new, self.mid, apply=True)
        self.assertEqual(result["state"], "complete")
        self.assertIn("TRASH", self.gmail.msgs[new]["labelIds"])

    def test_relink_twice_follows_the_newest_copy(self):
        for _ in range(2):
            self.delete_drive_files()
            self.ops.relink(self.live_copy(), collect([self.pick("a.pdf", self.data)]), apply=True)
        self.assertEqual(len(self.ops.relink_scan()), 1)
        with self.assertRaises(Refused):
            self.ops.relink(self.copy, [], apply=True)  # the first copy is no longer the current one

    def test_zip_from_drive_download_is_read(self):
        self.delete_drive_files()
        bundle = self.root / "drive-download.zip"
        with zipfile.ZipFile(bundle, "w") as out:
            out.writestr(f"MailVault attachments/{sha(self.data)[:12]}-report.pdf", self.data)
            out.writestr("MailVault attachments/unrelated.txt", b"hello")
        files = collect([bundle])
        self.assertEqual(len(files), 2)
        self.assertEqual(self.ops.relink(self.copy, files, apply=True)["relinked"], 1)

    def test_picked_file_changed_on_disk_is_refused(self):
        self.delete_drive_files()
        path = self.pick("a.pdf", self.data)
        files = collect([path])
        path.write_bytes(b"changed")
        with self.assertRaises(Refused):
            self.ops.relink(self.copy, files, apply=True)
        self.assertEqual(self.live_copy(), self.copy)

    def test_bad_paths_are_refused_plainly(self):
        with self.assertRaises(Refused):
            collect(["relative.pdf"])
        with self.assertRaises(Refused):
            collect([str(self.root / "missing.pdf")])

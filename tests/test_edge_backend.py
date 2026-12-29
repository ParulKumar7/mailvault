import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock

from googleapiclient.errors import HttpError
from httplib2 import Response

from mailvault import tools
from mailvault.gmail.mime import strip_attachments
from mailvault.gmail.operations import parse
from mailvault.gmail.rules import ProtectedMessage, normalize_rules, protect
from mailvault.gmail.scan import scan_mailbox
from mailvault.storage.archive import Archive

UTF8_RAW = (b"From: a@example.test\r\nSubject: caf\xc3\xa9 \xe2\x82\xac\r\nMIME-Version: 1.0\r\n"
            b"Content-Type: multipart/mixed; boundary=XX\r\n\r\n--XX\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\nContent-Transfer-Encoding: 8bit\r\n\r\n"
            b"h\xc3\xa9llo\r\n--XX\r\nContent-Type: application/pdf; name=a.pdf\r\n"
            b"Content-Disposition: attachment; filename=a.pdf\r\nContent-Transfer-Encoding: base64\r\n\r\n"
            b"QUJD\r\n--XX--\r\n")


class RawUtf8HeaderTests(TestCase):
    def test_raw_utf8_subject_is_not_mangled_by_stripping(self):
        stripped = strip_attachments(UTF8_RAW)
        self.assertIn("Subject: caf\xc3\xa9 \xe2\x82\xac".encode("latin-1"), stripped)
        self.assertNotIn(b"unknown-8bit", stripped)

    def test_raw_utf8_subject_survives_operation_header_stamp(self):
        outgoing = parse(strip_attachments(UTF8_RAW))
        outgoing["X-MailVault-Operation"] = "abc"
        self.assertNotIn(b"unknown-8bit", outgoing.as_bytes())


class TrashReportTests(TestCase):
    def test_trash_already_emptied_does_not_crash_report(self):
        journal = MagicMock()
        journal.history.return_value = [
            {"state": "complete", "message_id": "gone"}, {"state": "complete", "message_id": "here"}]
        operations = MagicMock()

        def get(userId, id, format):
            request = MagicMock()
            if id == "gone":
                request.execute.side_effect = HttpError(Response({"status": 404}), b"")
            else:
                request.execute.return_value = {"labelIds": ["TRASH"], "sizeEstimate": 7}
            return request
        operations.messages.get.side_effect = get
        operations.gmail.getProfile.return_value.execute.return_value = {"messagesTotal": 3}
        report = tools.trash_report(operations, journal, "a@example.test")
        self.assertEqual(report["trashed_by_mailvault_bytes"], 7)


class RuleNormalisationTests(TestCase):
    def message(self, sender):
        from email.message import EmailMessage
        message = EmailMessage()
        message["From"] = sender
        message["Subject"] = "hello"
        return message

    def test_domain_rule_written_with_at_or_wildcard_still_protects(self):
        for text in ("@example.com", "*.example.com", " Example.COM. "):
            rules = normalize_rules({"domains": [text]})
            with self.assertRaises(ProtectedMessage, msg=text):
                protect(self.message("Bob <bob@mail.example.com>"), [], rules)

    def test_sender_rule_written_as_display_address_still_protects(self):
        rules = normalize_rules({"senders": ["Bob <BOB@example.com>"]})
        with self.assertRaises(ProtectedMessage):
            protect(self.message("bob@example.com"), [], rules)


class ScanMissingDriveTests(TestCase):
    def test_scan_with_unreachable_archive_drive_does_not_raise_stopiteration(self):
        messages = MagicMock()
        messages.list.return_value.execute.return_value = {"messages": []}
        import string
        free = next(f"{letter}:/" for letter in reversed(string.ascii_uppercase)
                    if not Path(f"{letter}:/").exists())
        report = scan_mailbox(messages, archive_path=Path(free) / "backups" / "archive")
        self.assertIn("local_free_bytes", report)


class DuplicatesCorruptArchiveTests(TestCase):
    def test_one_corrupt_backup_does_not_abort_duplicate_report(self):
        from tests.test_tools import sample
        with TemporaryDirectory() as directory:
            archive = Archive(Path(directory), "a@example.test")
            for name in ("m0", "m1", "m2"):
                archive.backup(sample((5000,), same=True), {"id": name})
            (archive.path("m1") / "original.eml").write_bytes(b"tampered")
            groups = tools.find_duplicates(archive)
            self.assertEqual(groups[0]["copies"], 2)

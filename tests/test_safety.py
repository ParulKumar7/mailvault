from email.message import EmailMessage
from errno import ENOSPC
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from mailvault.gmail.mime import strip_attachments
from mailvault.gmail.rules import ProtectedMessage, normalize_rules, protect
from mailvault.storage.archive import Archive
from mailvault.storage.journal import Journal


class ProtectionTests(TestCase):
    def test_sensitive_filename_and_subject(self):
        message = EmailMessage()
        message["Subject"] = "Quarterly review"
        message.set_content("See attachment.")
        message.add_attachment(b"fixture", maintype="application", subtype="pdf",
                               filename="bank_statement_october.pdf")
        with self.assertRaises(ProtectedMessage):
            protect(message, [], normalize_rules({}))

    def test_sender_domain_and_account_isolation(self):
        message = EmailMessage()
        message["From"] = "Example <alerts@sub.example.test>"
        message["Subject"] = "October update"
        with TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "ops.db")
            journal.set_rules("First@example.test", {"domains": [" Example.Test "]})
            with self.assertRaises(ProtectedMessage):
                protect(message, [], journal.rules("first@example.test"))
            protect(message, [], journal.rules("second@example.test"))

    def test_inline_signature_is_protected(self):
        message = EmailMessage()
        message.set_content("-----BEGIN PGP SIGNED MESSAGE-----\nfixture")
        message.add_attachment(b"fixture", maintype="application", subtype="octet-stream")
        with self.assertRaisesRegex(ValueError, "OpenPGP"):
            strip_attachments(message.as_bytes())

    def test_disk_full_creates_no_verified_backup(self):
        with TemporaryDirectory() as directory:
            archive = Archive(Path(directory), "first@example.test")
            with patch("mailvault.storage.archive.disk_usage", return_value=SimpleNamespace(free=1)):
                with self.assertRaises(OSError) as error:
                    archive.backup(b"raw EML", {"id": "m1"})
                self.assertEqual(error.exception.errno, ENOSPC)
            self.assertFalse(archive.path("m1").exists())

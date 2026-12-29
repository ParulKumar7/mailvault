import ctypes
import sys
from email.message import EmailMessage
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from mailvault.accounts import Accounts, _overlaps, normalize_email
from mailvault.storage.archive import Archive
from mailvault.web.server import create_hub


def mail(subject):
    message = EmailMessage()
    message["Subject"] = subject
    message.set_content("hi")
    return message.as_bytes()


class AccountRegistryTests(TestCase):
    def test_each_account_gets_its_own_folders(self):
        with TemporaryDirectory() as directory:
            accounts = Accounts(Path(directory))
            one = accounts.add("One@Example.com")
            two = accounts.add("two@example.com")
            self.assertNotEqual(one["state"], two["state"])
            self.assertTrue(Path(one["archive"]).is_dir())
            self.assertEqual([item["email"] for item in accounts.list()], ["one@example.com", "two@example.com"])

    def test_rejects_duplicates_bad_email_relative_and_shared_folders(self):
        with TemporaryDirectory() as directory:
            accounts = Accounts(Path(directory))
            accounts.add("one@example.com", folder=str(Path(directory) / "shared"))
            with self.assertRaises(ValueError):
                accounts.add("one@example.com")
            with self.assertRaises(ValueError):
                accounts.add("two@example.com", folder=str(Path(directory) / "shared"))
            with self.assertRaises(ValueError):
                accounts.add("two@example.com", folder="relative/path")
            with self.assertRaises(ValueError):
                normalize_email("../../evil")
            with self.assertRaises(ValueError):
                normalize_email("a b@example.com")


class HubTests(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        root = Path(self.directory.name)
        self.accounts = Accounts(root / "home")
        for email, subject in (("a@example.test", "Alpha mail"), ("b@example.test", "Beta mail")):
            entry = self.accounts.add(email)
            Archive(Path(entry["archive"]), email).backup(mail(subject), {"id": "m1"})
        args = SimpleNamespace(credentials=None, port=8765)
        self.client = TestClient(create_hub(args, self.accounts, connector=lambda *a: MagicMock()),
                                 base_url="http://127.0.0.1:8765")
        self.token = self.client.get("/api/session").json()["token"]

    def tearDown(self):
        self.directory.cleanup()

    def call(self, path, account=None, **kwargs):
        headers = {"x-mailvault-session": self.token}
        if account:
            headers["x-mailvault-account"] = account
        return self.client.get(path, headers=headers, **kwargs)

    def test_accounts_do_not_see_each_others_backups(self):
        for email, subject in (("a@example.test", "Alpha mail"), ("b@example.test", "Beta mail")):
            self.assertEqual(self.client.post("/api/archive/rebuild", headers={
                "x-mailvault-session": self.token, "x-mailvault-account": email}, json={}).status_code, 200)
            found = self.call("/api/archive", email).json()
            self.assertEqual([item["subject"] for item in found], [subject])

    def test_default_is_first_account_and_session_names_it(self):
        self.assertEqual(self.client.get("/api/session").json()["account"], "a@example.test")
        self.assertEqual(self.call("/api/session", "b@example.test").json()["account"], "b@example.test")

    def test_unknown_account_is_404_and_token_still_required(self):
        self.assertEqual(self.call("/api/archive", "nobody@example.test").status_code, 404)
        self.assertEqual(self.client.get("/api/archive").status_code, 403)

    def test_add_account_through_api(self):
        response = self.client.post("/api/accounts", headers={"x-mailvault-session": self.token},
                                    json={"email": "c@example.test"})
        self.assertEqual(response.status_code, 200)
        listed = self.call("/api/accounts").json()
        self.assertEqual([item["email"] for item in listed], ["a@example.test", "b@example.test", "c@example.test"])
        self.assertEqual(self.call("/api/session", "c@example.test").json()["account"], "c@example.test")


class RemoveAccountTests(TestCase):
    def test_empty_account_is_forgotten_and_its_folders_deleted(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from mailvault.accounts import Accounts
        with TemporaryDirectory() as root:
            accounts = Accounts(Path(root))
            entry = accounts.add("typo@example.test")
            result = accounts.remove("typo@example.test")
            self.assertTrue(result["folders_deleted"])
            self.assertEqual(accounts.list(), [])
            self.assertFalse(Path(entry["state"]).exists())

    def test_account_with_backups_is_unregistered_but_its_data_is_kept(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from mailvault.accounts import Accounts
        with TemporaryDirectory() as root:
            accounts = Accounts(Path(root))
            entry = accounts.add("real@example.test")
            backup = Path(entry["archive"]) / "abc" / "m1"
            backup.mkdir(parents=True)
            (backup / "manifest.json").write_text("{}")
            result = accounts.remove("real@example.test")
            self.assertFalse(result["folders_deleted"])
            self.assertTrue(backup.exists())
            self.assertEqual(accounts.list(), [])

    def test_unknown_account_and_custom_folders(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from mailvault.accounts import AccountError, Accounts
        with TemporaryDirectory() as root, TemporaryDirectory() as custom:
            accounts = Accounts(Path(root))
            with self.assertRaises(AccountError):
                accounts.remove("nobody@example.test")
            accounts.add("c@example.test", folder=str(Path(custom) / "mine"))
            accounts.remove("c@example.test")
            self.assertTrue(Path(custom).exists())  # a folder the user chose is never deleted by MailVault
            self.assertTrue((Path(custom) / "mine").exists())

    @skipUnless(sys.platform == "win32", "Windows short names")
    def test_short_folder_names_count_as_the_same_folder(self):
        with TemporaryDirectory() as root:
            long = Path(root).resolve() / "a folder with a long name"
            long.mkdir()
            buffer = ctypes.create_unicode_buffer(512)
            ctypes.windll.kernel32.GetShortPathNameW(str(long), buffer, 512)
            short = Path(buffer.value)
            if short.name == long.name:
                self.skipTest("this drive has short names turned off")
            self.assertTrue(_overlaps(short / "archive", long))
            self.assertTrue(_overlaps(long, short / "archive"))

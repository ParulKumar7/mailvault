"""First run with no accounts, and 'Sign in with Google' (the address comes from Google, not typed)."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from mailvault.accounts import Accounts
from mailvault.auth import SignInError
from mailvault.web.server import create_hub


class FakeCredentials:
    def __init__(self, label="t"):
        self.label = label

    def to_json(self):
        return '{"token": "%s"}' % self.label


def plain(value, decrypt=False):  # stands in for DPAPI so tests can read the file back
    return value


class SignInTests(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.accounts = Accounts(Path(self.directory.name) / "home")
        self.calls = []
        self.result = ("new.person@example.com", FakeCredentials())
        self.patch = patch("mailvault.auth.protect_token", plain)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.directory.cleanup()

    def client(self):
        def signer(path):
            self.calls.append(path)
            if isinstance(self.result, Exception):
                raise self.result
            return self.result
        hub = create_hub(SimpleNamespace(credentials=Path("client.json"), port=8765), self.accounts,
                         connector=lambda *a: MagicMock(), signer=signer)
        client = TestClient(hub, base_url="http://127.0.0.1:8765")
        token = client.get("/api/session").json()["token"]
        return client, token

    def token_file(self, email):
        entry = self.accounts.get(email)
        found = list(Path(entry.state).glob("token-*.dpapi"))
        return found[0] if found else None

    def test_starts_with_no_accounts_and_serves_lobby(self):
        client, token = self.client()
        session = client.get("/api/session").json()
        self.assertTrue(session["no_accounts"])
        self.assertIsNone(session["account"])
        self.assertEqual(client.get("/api/accounts", headers={"X-MailVault-Session": token}).json(), [])
        self.assertIn(client.get("/").status_code, (200, 503))

    def test_lobby_api_needs_session_token(self):
        client, _ = self.client()
        self.assertEqual(client.get("/api/accounts").status_code, 403)
        self.assertEqual(client.post("/api/accounts/google").status_code, 403)
        self.assertEqual(self.calls, [])

    def test_sign_in_adds_the_google_address_and_saves_token(self):
        client, token = self.client()
        response = client.post("/api/accounts/google", headers={"X-MailVault-Session": token})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["email"], "new.person@example.com")
        self.assertTrue(response.json()["added"])
        self.assertEqual(self.token_file("new.person@example.com").read_text(), '{"token": "t"}')
        # The normal per-account dashboard takes over now.
        session = client.get("/api/session", headers={"X-MailVault-Account": "new.person@example.com"}).json()
        self.assertEqual(session["account"], "new.person@example.com")
        self.assertTrue(session["connection_saved"])

    def test_sign_in_for_known_account_replaces_token_without_duplicate(self):
        self.accounts.add("new.person@example.com")
        client, token = self.client()
        for label in ("one", "two"):
            self.result = ("New.Person@example.com", FakeCredentials(label))
            response = client.post("/api/accounts/google", headers={"X-MailVault-Session": token,
                                                                     "X-MailVault-Account": "new.person@example.com"})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertFalse(response.json()["added"])
        self.assertEqual(len(self.accounts.list()), 1)
        self.assertEqual(self.token_file("new.person@example.com").read_text(), '{"token": "two"}')

    def test_cancelled_sign_in_adds_nothing(self):
        client, token = self.client()
        self.result = SignInError("Google sign-in was cancelled or not finished within 5 minutes. Try again.")
        response = client.post("/api/accounts/google", headers={"X-MailVault-Session": token})
        self.assertEqual(response.status_code, 400)
        self.assertIn("cancelled", response.json()["detail"])
        self.assertEqual(self.accounts.list(), [])

    def test_token_write_failure_rolls_back_new_account(self):
        client, token = self.client()
        with patch("mailvault.auth.protect_token", side_effect=OSError("disk full")):
            response = client.post("/api/accounts/google", headers={"X-MailVault-Session": token})
        self.assertEqual(response.status_code, 500)
        self.assertEqual(self.accounts.list(), [])

    def test_second_sign_in_while_one_is_open_is_refused(self):
        client, token = self.client()
        lobby_lock_holder = []

        def slow(path):
            second = client.post("/api/accounts/google", headers={"X-MailVault-Session": token})
            lobby_lock_holder.append(second.status_code)
            return self.result
        hub = create_hub(SimpleNamespace(credentials=None, port=8765), self.accounts,
                         connector=lambda *a: MagicMock(), signer=slow)
        client = TestClient(hub, base_url="http://127.0.0.1:8765")
        token = client.get("/api/session").json()["token"]
        self.assertEqual(client.post("/api/accounts/google", headers={"X-MailVault-Session": token}).status_code, 200)
        self.assertEqual(lobby_lock_holder, [409])


class RejectedTokenTests(TestCase):
    """A saved sign-in Google rejects (expired/revoked) is removed, so Settings shows Connect again."""

    def test_gmail_token_rejected_by_google_is_removed(self):
        from google.auth.exceptions import RefreshError
        from mailvault import cli
        with TemporaryDirectory() as directory:
            state = Path(directory)
            archive = cli.Archive(state / "archive", "a@example.test")
            token = state / f"token-{archive.directory.name}.dpapi"
            token.write_bytes(b"x")
            args = SimpleNamespace(state=state, credentials=None, max_connection_days=30)
            rejected = RefreshError("invalid_grant: Token has been expired or revoked.")
            with patch("mailvault.auth.authorize", side_effect=rejected):
                with self.assertRaises(RefreshError):
                    cli.connect(args, archive, MagicMock())
            self.assertFalse(token.exists())

    def test_gmail_token_kept_on_other_errors(self):
        from google.auth.exceptions import RefreshError
        from mailvault import cli
        with TemporaryDirectory() as directory:
            state = Path(directory)
            archive = cli.Archive(state / "archive", "a@example.test")
            token = state / f"token-{archive.directory.name}.dpapi"
            token.write_bytes(b"x")
            args = SimpleNamespace(state=state, credentials=None, max_connection_days=30)
            with patch("mailvault.auth.authorize", side_effect=RefreshError("temporarily_unavailable")):
                with self.assertRaises(RefreshError):
                    cli.connect(args, archive, MagicMock())
            self.assertTrue(token.exists())

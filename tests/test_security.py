import json
import os
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from mailvault.accounts import AccountError, Accounts, clean_folder, normalize_email
from mailvault.auth import connection_state, disconnect, protect_token
from mailvault.web.server import create_hub
from mailvault.web.session import SecurityLog, SessionGuard


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class SessionGuardTests(TestCase):
    def test_launch_key_is_single_use(self):
        guard = SessionGuard()
        self.assertIsNotNone(guard.redeem(guard.launch_key))
        self.assertIsNone(guard.redeem(guard.launch_key))

    def test_idle_and_absolute_expiry(self):
        clock = Clock()
        guard = SessionGuard(idle=60, absolute=300, clock=clock)
        sid = guard.redeem(guard.launch_key)
        clock.now += 50
        self.assertTrue(guard.check(sid))
        clock.now += 61
        self.assertFalse(guard.check(sid))  # idle
        self.assertFalse(guard.token_ok(guard.current_token() or "x"))
        guard2 = SessionGuard(idle=1000, absolute=100, clock=clock)
        sid2 = guard2.redeem(guard2.launch_key)
        for _ in range(3):
            clock.now += 40
        self.assertFalse(guard2.check(sid2))  # absolute, even though active

    def test_repeated_failures_lock_out_then_recover(self):
        clock = Clock()
        guard = SessionGuard(clock=clock, max_failures=3, lockout=60)
        guard.redeem(guard.launch_key)
        for _ in range(3):
            guard.token_ok("wrong")
        self.assertTrue(guard.limited())
        clock.now += 61
        self.assertFalse(guard.limited())

    def test_log_never_contains_secrets(self):
        with TemporaryDirectory() as directory:
            log = SecurityLog(Path(directory) / "security.log")
            guard = SessionGuard(log=log)
            sid = guard.redeem(guard.launch_key)
            guard.token_ok("wrong-token-value")
            guard.end()
            text = (Path(directory) / "security.log").read_text()
            for secret in (guard.launch_key, sid, "wrong-token-value"):
                self.assertNotIn(secret, text)
            self.assertIn("login", text)


class GuardedHubTests(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.accounts = Accounts(Path(self.directory.name) / "home")
        self.accounts.add("a@example.test")
        self.accounts.add("b@example.test")
        self.guard = SessionGuard(max_failures=50)
        args = SimpleNamespace(credentials=None, port=8765)
        self.client = TestClient(create_hub(args, self.accounts, connector=lambda *a: MagicMock(), guard=self.guard),
                                 base_url="http://127.0.0.1:8765", follow_redirects=False)

    def tearDown(self):
        self.directory.cleanup()

    def login(self):
        response = self.client.get(f"/?key={self.guard.launch_key}")
        self.assertEqual(response.status_code, 303)
        self.assertIn("HttpOnly", response.headers["set-cookie"])
        self.assertIn("SameSite=Strict", response.headers["set-cookie"])
        location = response.headers["location"]
        self.assertTrue(location.startswith("/#session="))  # fragment: never sent to any server
        token = location.removeprefix("/#session=")
        self.assertEqual(self.client.get("/api/session", headers={"x-mailvault-session": token}).json()["token"], token)
        return token

    def test_api_is_locked_before_login(self):
        self.assertEqual(self.client.get("/api/session").status_code, 401)
        self.assertEqual(self.client.get("/api/accounts").status_code, 401)

    def test_bad_or_reused_launch_key_is_refused(self):
        self.assertEqual(self.client.get("/?key=wrong").status_code, 403)
        self.login()
        self.assertEqual(self.client.get(f"/?key={self.guard.launch_key}").status_code, 403)

    def test_cookie_alone_is_not_enough(self):
        token = self.login()
        self.assertEqual(self.client.get("/api/accounts").status_code, 401)  # token header missing
        self.assertEqual(self.client.get("/api/accounts", headers={"x-mailvault-session": token}).status_code, 200)

    def test_cookie_alone_cannot_fetch_the_token(self):
        # Browsers send 127.0.0.1 cookies to every port, so another local service could see the cookie.
        token = self.login()
        thief = TestClient(create_hub(SimpleNamespace(credentials=None, port=8765), self.accounts, guard=self.guard),
                           base_url="http://127.0.0.1:8765", cookies=dict(self.client.cookies))
        response = thief.get("/api/session")
        self.assertEqual(response.status_code, 401)
        self.assertNotIn(token, response.text)
        self.assertEqual(thief.get("/api/session", headers={"x-mailvault-session": "guess"}).status_code, 401)

    def test_other_process_with_token_but_no_cookie_is_refused(self):
        token = self.login()
        other = TestClient(create_hub(SimpleNamespace(credentials=None, port=8765), self.accounts, guard=self.guard),
                           base_url="http://127.0.0.1:8765")
        self.assertEqual(other.get("/api/accounts", headers={"x-mailvault-session": token}).status_code, 401)

    def test_logout_ends_session(self):
        token = self.login()
        headers = {"x-mailvault-session": token}
        self.assertEqual(self.client.post("/api/logout", headers=headers).status_code, 204)
        self.assertEqual(self.client.get("/api/session", headers=headers).status_code, 401)

    def test_mutations_need_an_account_and_duplicates_are_rejected(self):
        token = self.login()
        headers = {"x-mailvault-session": token}
        self.assertEqual(self.client.post("/api/rules", headers=headers, json={}).status_code, 400)
        two = [("x-mailvault-session", token), ("x-mailvault-account", "a@example.test"),
               ("x-mailvault-account", "b@example.test")]
        self.assertEqual(self.client.post("/api/rules", headers=two, json={}).status_code, 400)
        ok = {**headers, "x-mailvault-account": "b@example.test"}
        self.assertEqual(self.client.post("/api/rules", headers=ok, json={}).status_code, 200)

    def test_unknown_account_does_not_reveal_before_auth(self):
        response = self.client.get("/api/archive", headers={"x-mailvault-account": "nobody@example.test"})
        self.assertEqual(response.status_code, 401)  # locked first, not 404

    def test_wrong_host_rejected(self):
        self.assertEqual(self.client.get("/", headers={"host": "evil.test"}).status_code, 403)


class ConnectionExpiryTests(TestCase):
    def test_state_by_age(self):
        with TemporaryDirectory() as directory:
            token = Path(directory) / "token.dpapi"
            self.assertEqual(connection_state(token), "none")
            token.write_bytes(b"x")
            self.assertEqual(connection_state(token, 30), "connected")
            old = time.time() - 40 * 86400
            os.utime(token, (old, old))
            self.assertEqual(connection_state(token, 30), "expired")

    def test_disconnect_revokes_and_always_deletes(self):
        with TemporaryDirectory() as directory:
            token = Path(directory) / "token.dpapi"
            token.write_bytes(protect_token(json.dumps({"refresh_token": "r-secret"}).encode()))
            seen = []
            result = disconnect(token, urlopen=lambda request, timeout: seen.append(request.data) or MagicMock(
                __enter__=lambda s: s, __exit__=lambda *a: False))
            self.assertEqual(result, {"revoked": True, "removed": True})
            self.assertIn(b"r-secret", seen[0])
            self.assertFalse(token.exists())

    def test_disconnect_deletes_even_when_google_unreachable(self):
        with TemporaryDirectory() as directory:
            token = Path(directory) / "token.dpapi"
            token.write_bytes(protect_token(json.dumps({"refresh_token": "r"}).encode()))

            def fail(request, timeout):
                raise OSError("offline")
            self.assertEqual(disconnect(token, urlopen=fail), {"revoked": False, "removed": True})
            self.assertFalse(token.exists())


class AccountHardeningTests(TestCase):
    def test_overlapping_and_aliased_folders_are_rejected(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            accounts = Accounts(root / "home")
            accounts.add("a@example.test", folder=str(root / "a"))
            for bad in (str(root / "A") + os.sep, str(root / "x" / ".." / "a"), str(root / "a" / "archive" / "sub")):
                with self.assertRaises(AccountError, msg=bad):
                    accounts.add("b@example.test", folder=bad)
            with self.assertRaises(AccountError):
                accounts.add("b@example.test", folder=str(root / "b"), archive=str(root / "a"))

    def test_unsafe_paths_are_rejected(self):
        for bad in ("\\\\server\\share\\x", "\\\\?\\C:\\x", "relative\\dir", "C:\\", "C:\\x\\CON"):
            with self.assertRaises(AccountError, msg=bad):
                clean_folder(bad, "Folder")

    def test_home_and_program_folders_are_refused(self):
        with TemporaryDirectory() as directory:
            accounts = Accounts(Path(directory) / "home")
            with self.assertRaises(AccountError):
                accounts.add("a@example.test", folder=str(Path(directory) / "home"))
            with self.assertRaises(AccountError):
                accounts.add("a@example.test", folder=str(Path(__file__).resolve().parent.parent))

    def test_relative_home_is_resolved(self):
        self.assertTrue(Accounts(Path("some") / "relative").home.is_absolute())

    def test_corrupt_registry_reports_clearly_and_no_orphans(self):
        with TemporaryDirectory() as directory:
            accounts = Accounts(Path(directory) / "home")
            accounts.add("a@example.test")
            accounts.file.write_text("{not json")
            with self.assertRaises(AccountError):
                accounts.list()
            self.assertEqual(sorted(p.name for p in accounts.home.glob("*.tmp")), [])

    def test_email_validation(self):
        for bad in ("a..b@example.com", ".a@example.com", "a.@example.com", "a@b", "a b@example.com", "../x@example.com"):
            with self.assertRaises(AccountError, msg=bad):
                normalize_email(bad)
        self.assertEqual(normalize_email(" First.Last+tag@Example.com "), "first.last+tag@example.com")

    def test_stale_lock_is_recovered(self):
        with TemporaryDirectory() as directory:
            accounts = Accounts(Path(directory) / "home")
            accounts.home.mkdir()
            accounts.lock.write_text("x")
            old = time.time() - 120
            os.utime(accounts.lock, (old, old))
            accounts.add("a@example.test")
            self.assertEqual(len(accounts.list()), 1)

    def test_legacy_registration_conflict_is_reported(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            accounts = Accounts(root / "home")
            accounts.register_existing("a@example.test", root / "s1", root / "s1" / "archive")
            accounts.register_existing("a@example.test", root / "s1", root / "s1" / "archive")
            with self.assertRaises(AccountError):
                accounts.register_existing("a@example.test", root / "s2", root / "s2" / "archive")

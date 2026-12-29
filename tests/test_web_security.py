"""Dashboard server security: host/origin isolation, session lifecycle, paths, escaping, limits, instance lock."""

import asyncio
import json
import os
import re
import subprocess
import sys
import time
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch, MagicMock

from fastapi.testclient import TestClient

from mailvault import cli
from mailvault import tools
from mailvault.accounts import AccountError, Accounts, clean_folder
from mailvault.gmail import attachments as browser
from mailvault.gmail.mime import name_matches, strip_attachments
from mailvault.storage.archive import Archive
from mailvault.web.session import (InstanceLock, InstanceLockError, LOG_LIMIT, LockSet, SecurityLog, SessionGuard,
                               pid_alive)
from mailvault.storage.store import LocalStore, sanitize_name
from mailvault.web.server import create_hub

ROOT = Path(__file__).resolve().parent.parent
PORT = 8765


def asgi(app, method="GET", path="/", headers=(), query=b"", body=b""):
    """Raw ASGI call so duplicate or odd headers reach the app exactly as sent."""
    scope = {"type": "http", "method": method, "path": path, "raw_path": path.encode(), "query_string": query,
             "headers": [(k.lower().encode(), v.encode()) for k, v in headers], "scheme": "http", "http_version": "1.1",
             "server": ("127.0.0.1", PORT), "client": ("127.0.0.1", 50000), "root_path": ""}
    sent, queue = [], [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        return queue.pop(0) if queue else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    start = next(m for m in sent if m["type"] == "http.response.start")
    return start["status"], {k.decode(): v.decode() for k, v in start["headers"]}


class HubCase(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.accounts = Accounts(Path(self.directory.name) / "home")
        self.accounts.add("a@example.test")
        self.guard = SessionGuard(max_failures=1000)
        args = SimpleNamespace(credentials=None, port=PORT)
        self.hub = create_hub(args, self.accounts, connector=lambda *a: MagicMock(), guard=self.guard)
        self.client = TestClient(self.hub, base_url=f"http://127.0.0.1:{PORT}", follow_redirects=False)

    def tearDown(self):
        self.directory.cleanup()

    def login(self):
        token = self.client.get(f"/?key={self.guard.launch_key}").headers["location"].removeprefix("/#session=")
        return {"x-mailvault-session": token, "x-mailvault-account": "a@example.test"}


class IsolationTests(HubCase):
    PATHS = ["/", "/assets/index.js", "/api/session", "/api/report.csv", "/api/attachments/thumbnail?message_id=a&part=1",
             "/api/archive/abc/eml", "/?key=x", "/anything"]
    HOSTS = ["127.0.0.1:8765.", "127.0.0.1.:8765", "LOCALHOST:8765", "localhost:8765", "127.0.0.1", "127.0.0.1:8766",
             "[::1]:8765", "0x7f.1:8765", "127.1:8765", "127.0.0.1:8765, evil.test", "evil.test",
             "127.0.0.1:08765", "127.0.0.1:8765@evil.test", "evil.test@127.0.0.1:8765", "127.0.0.1:8765x", ""]

    def test_odd_hosts_refused_on_every_route_before_and_after_login(self):
        for stage in ("before", "after"):
            if stage == "after":
                self.login()
            for host in self.HOSTS:
                for path in self.PATHS:
                    status = self.client.get(path, headers={"host": host}).status_code
                    self.assertEqual(status, 403, (stage, host, path))

    def test_duplicate_host_or_origin_headers_refused(self):
        good = ("host", f"127.0.0.1:{PORT}")
        self.assertEqual(asgi(self.hub, headers=[good, good])[0], 403)
        self.assertEqual(asgi(self.hub, headers=[good, ("host", "evil.test")])[0], 403)
        origin = ("origin", f"http://127.0.0.1:{PORT}")
        self.assertEqual(asgi(self.hub, "POST", "/api/logout", headers=[good, origin, origin])[0], 403)
        self.assertEqual(asgi(self.hub, "POST", "/api/logout", headers=[good, origin, ("origin", "http://evil.test")])[0], 403)

    def test_origin_and_fetch_site_checked_on_all_methods_and_static(self):
        headers = self.login()
        for origin in ("null", "http://localhost:8765", f"http://127.0.0.1:{PORT}.", f"https://127.0.0.1:{PORT}",
                       "http://evil.test", f"http://127.0.0.1:{PORT}/", ""):
            for method in ("GET", "POST", "PUT", "DELETE", "OPTIONS"):
                for path in ("/", "/assets/x.js", "/api/accounts", "/api/report.csv"):
                    response = self.client.request(method, path, headers={**headers, "origin": origin})
                    self.assertEqual(response.status_code, 403, (origin, method, path))
        for site in ("cross-site", "same-site", "bogus"):
            for path in ("/", "/assets/x.js", "/api/report.csv"):
                self.assertEqual(self.client.get(path, headers={**headers, "sec-fetch-site": site}).status_code, 403)

    def test_cors_is_never_permissive(self):
        headers = self.login()
        for extra in ({}, {"origin": f"http://127.0.0.1:{PORT}"}):
            for method, path in (("GET", "/api/accounts"), ("OPTIONS", "/api/accounts"), ("GET", "/"), ("OPTIONS", "/")):
                response = self.client.request(method, path, headers={**headers, **extra,
                                                                      "access-control-request-method": "POST"})
                self.assertFalse([k for k in response.headers if k.lower().startswith("access-control-")], (extra, path))
        response = self.client.options("/api/accounts", headers={"origin": "http://evil.test",
                                                                 "access-control-request-method": "POST"})
        self.assertEqual(response.status_code, 403)
        self.assertFalse([k for k in response.headers if k.lower().startswith("access-control-")])

    def test_cookie_flags_on_login_and_logout(self):
        launched = self.client.get(f"/?key={self.guard.launch_key}")
        cookie = launched.headers["set-cookie"]
        for flag in ("HttpOnly", "SameSite=Strict", "Path=/", "Max-Age="):
            self.assertIn(flag, cookie)
        self.assertNotIn("Domain", cookie)
        token = launched.headers["location"].removeprefix("/#session=")
        out = self.client.post("/api/logout", headers={"x-mailvault-session": token}).headers["set-cookie"]
        for flag in ("HttpOnly", "SameSite=Strict", "Path=/", "Max-Age=0"):
            self.assertIn(flag, out)

    def test_every_state_changing_route_needs_cookie_token_and_same_origin(self):
        headers = self.login()
        routes = [("POST", "/api/accounts"), ("POST", "/api/disconnect"), ("POST", "/api/connect"),
                  ("POST", "/api/drive/connect"), ("POST", "/api/drive/disconnect"), ("POST", "/api/rules"),
                  ("POST", "/api/archive/rebuild"), ("POST", "/api/operations/x/resume"),
                  ("POST", "/api/operations/x/undo"), ("POST", "/api/messages/x/optimize"),
                  ("POST", "/api/messages/reinsert"), ("POST", "/api/messages/x/restore"), ("PUT", "/api/presets"),
                  ("POST", "/api/cleanup/plan"), ("POST", "/api/cleanup/cancel"), ("POST", "/api/cleanup/run"),
                  ("POST", "/api/attachments/remove"), ("POST", "/api/attachments/remove/preview"),
                  ("POST", "/api/tools/batch"), ("POST", "/api/tools/thread"), ("POST", "/api/tools/undo-all"),
                  ("POST", "/api/tools/bundle/export"), ("POST", "/api/tools/bundle/import"),
                  ("POST", "/api/tools/bundle/verify"), ("DELETE", "/api/presets")]
        no_token = {k: v for k, v in headers.items() if k != "x-mailvault-session"}
        for method, path in routes:
            # missing or wrong token: 401, so a stale dashboard tab stops itself
            self.assertEqual(self.client.request(method, path, headers=no_token, json={}).status_code, 401, path)
            self.assertEqual(self.client.request(method, path, headers={**headers, "x-mailvault-session": "bad"},
                                                 json={}).status_code, 401, path)
            self.assertEqual(self.client.request(method, path, headers={**headers, "origin": "http://evil.test"},
                                                 json={}).status_code, 403, path)
            self.assertEqual(self.client.request(method, path, headers={**headers, "sec-fetch-site": "cross-site"},
                                                 json={}).status_code, 403, path)
        other = TestClient(self.hub, base_url=f"http://127.0.0.1:{PORT}")  # token but no cookie
        for method, path in routes:
            self.assertEqual(other.request(method, path, headers=headers, json={}).status_code, 401, path)

    def test_security_headers_and_csp(self):
        headers = self.login()
        for path in ("/", "/api/session", "/api/accounts"):
            response = self.client.get(path, headers=headers)
            csp = response.headers["content-security-policy"]
            for part in ("default-src 'self'", "object-src 'none'", "base-uri 'none'", "frame-ancestors 'none'",
                         "form-action 'self'"):
                self.assertIn(part, csp)
            self.assertNotIn("unsafe-eval", csp)
            self.assertEqual(response.headers["x-content-type-options"], "nosniff")
            self.assertEqual(response.headers["x-frame-options"], "DENY")
            self.assertEqual(response.headers["referrer-policy"], "no-referrer")
            self.assertEqual(response.headers["cache-control"], "no-store")
        asset = next((ROOT / "frontend" / "dist" / "assets").glob("*.js"), None)
        if asset:
            self.assertIn("default-src 'self'", self.client.get(f"/assets/{asset.name}").headers["content-security-policy"])

    def test_static_route_serves_only_frontend_dist(self):
        self.login()
        attempts = []
        for name in ("mailvault/web/server.py", "requirements.txt", "README.md", "token-cli.dpapi"):
            attempts += [f"/assets/../../{name}", f"/assets/..%2f..%2f{name}", f"/assets/%2e%2e/%2e%2e/{name}",
                         f"/assets/..%5c..%5c{name}", f"/assets/....//....//{name}", f"/{name}",
                         f"/frontend/dist/../../{name}", f"/assets/%252e%252e/{name}", "/assets/C:/Windows/win.ini",
                         "/assets/index.html::$DATA", f"/assets/\\..\\..\\{name}"]
        attempts += [f"/{path.name}" for path in ROOT.glob("client_secret*.json")]
        for path in attempts:
            response = self.client.get(path)
            for needle in (b"create_app", b"google-api-python-client", b"client_secret", b"[fonts]"):
                self.assertNotIn(needle, response.content, path)

    def test_request_limits(self):
        headers = self.login()
        self.assertEqual(self.client.post("/api/cleanup/plan", headers=headers,
                                          content=b"{" + b" " * 1_100_000 + b"}").status_code, 413)
        self.assertEqual(self.client.get("/api/archive?sender=" + "a" * 9000, headers=headers).status_code, 414)
        self.assertEqual(self.client.post("/api/cleanup/plan", headers={**headers, "content-length": "abc"},
                                          content=b"{}").status_code, 413)
        # a chunked body would bypass the size cap, so it is refused
        status, _ = asgi(self.hub, "POST", "/api/rules", headers=[("host", f"127.0.0.1:{PORT}"),
                                                                  ("transfer-encoding", "chunked")])
        self.assertEqual(status, 411)

    def test_deeply_nested_json_is_not_a_server_error(self):
        headers = self.login()
        body = b"[" * 400_000 + b"]" * 400_000
        response = self.client.post("/api/rules", headers={**headers, "content-type": "application/json"}, content=body)
        self.assertIn(response.status_code, {400, 422})
        self.assertNotIn("Traceback", response.text)

    def test_errors_do_not_leak_paths(self):
        headers = self.login()
        home = str(self.accounts.home)
        missing = str(Path(self.directory.name) / "nope")
        bodies = [
            self.client.get("/api/archive/nothere", headers=headers).text,
            self.client.get("/api/archive/..%2f..%2fx/eml", headers=headers).text,
            self.client.post("/api/tools/bundle/verify", headers=headers, json={"directory": missing}).text,
            self.client.post("/api/tools/bundle/import", headers=headers, json={"directory": missing}).text,
            self.client.get("/api/session", headers=headers).text,
        ]
        for text in bodies:
            self.assertNotIn(self.directory.name, text)
            self.assertNotIn(home, text)
            self.assertNotIn("Traceback", text)
            self.assertNotIn("client_secret", text)

    def test_session_endpoint_never_returns_credentials(self):
        headers = self.login()
        text = self.client.get("/api/session", headers=headers).text + self.client.get("/api/accounts", headers=headers).text
        for word in ("refresh_token", "client_secret", "dpapi", "launch"):
            self.assertNotIn(word, text)
        self.assertNotIn(self.guard.launch_key, text)


class SessionLifecycleTests(TestCase):
    def test_wrong_cookie_counts_toward_lockout(self):
        guard = SessionGuard(max_failures=3, lockout=60)
        guard.redeem(guard.launch_key)
        for guess in ("x", "", "y"):
            self.assertFalse(guard.check(guess))
        self.assertTrue(guard.limited())

    def test_stale_cookie_after_restart_is_not_a_failure(self):
        guard = SessionGuard(max_failures=2)
        for _ in range(5):
            self.assertFalse(guard.check("old-cookie-from-previous-run"))
        self.assertFalse(guard.limited())

    def test_cookie_failures_lock_out_through_the_hub(self):
        with TemporaryDirectory() as directory:
            accounts = Accounts(Path(directory) / "home")
            accounts.add("a@example.test")
            guard = SessionGuard(max_failures=3, lockout=60)
            hub = create_hub(SimpleNamespace(credentials=None, port=PORT), accounts, guard=guard)
            good = TestClient(hub, base_url=f"http://127.0.0.1:{PORT}", follow_redirects=False)
            good.get(f"/?key={guard.launch_key}")
            thief = TestClient(hub, base_url=f"http://127.0.0.1:{PORT}", cookies={"mv_session": "guess"})
            codes = [thief.get("/api/session").status_code for _ in range(5)]
            self.assertEqual(codes[:3], [401, 401, 401])
            self.assertEqual(codes[3], 429)
            self.assertEqual(good.get("/api/session").status_code, 429)

    def test_rotation_and_expiry_invalidate_everything(self):
        now = [1000.0]
        guard = SessionGuard(idle=60, absolute=600, clock=lambda: now[0])
        sid = guard.redeem(guard.launch_key)
        token = guard.current_token()
        self.assertNotEqual(sid, token)
        self.assertIsNone(guard.redeem(guard.launch_key))
        now[0] += 61
        self.assertFalse(guard.check(sid))
        self.assertFalse(guard.token_ok(token))
        self.assertEqual(guard.current_token(), "")
        self.assertFalse(guard.check(sid))

    def test_activity_extends_idle_but_not_absolute(self):
        now = [0.0]
        guard = SessionGuard(idle=100, absolute=250, clock=lambda: now[0])
        sid = guard.redeem(guard.launch_key)
        for _ in range(2):
            now[0] += 90
            self.assertTrue(guard.check(sid))
        now[0] += 90
        self.assertFalse(guard.check(sid))

    def test_non_ascii_values_do_not_crash_comparisons(self):
        guard = SessionGuard()
        guard.redeem(guard.launch_key)
        self.assertFalse(guard.token_ok("é" * 40))
        self.assertFalse(guard.check("é"))
        self.assertIsNone(SessionGuard().redeem("é"))

    def test_launch_key_is_single_use_under_concurrency(self):
        from concurrent.futures import ThreadPoolExecutor
        guard = SessionGuard(max_failures=10_000)
        with ThreadPoolExecutor(16) as pool:
            results = list(pool.map(lambda _: guard.redeem(guard.launch_key), range(64)))
        self.assertEqual(len([r for r in results if r]), 1)

    def test_comparisons_use_constant_time_compare(self):
        source = ((ROOT / "mailvault/web/session.py").read_text(encoding="utf-8")
                  + (ROOT / "mailvault/web/server.py").read_text(encoding="utf-8"))
        self.assertGreaterEqual(source.count("compare_digest("), 4)
        self.assertNotRegex(source, r"\.token\s*==|launch_key\s*==|==\s*self\.token|==\s*get_token")


class SecurityLogTests(TestCase):
    def test_injection_stays_on_one_json_line_and_log_rotates(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "security.log"
            log = SecurityLog(path)
            log.write("denied", 'x"}\n{"time":"forged","event":"login"}\r\n' + "A" * 5000)
            lines = path.read_text().splitlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0])["event"], "denied")
            self.assertLessEqual(len(json.loads(lines[0])["detail"]), 200)
            path.write_text("x" * (LOG_LIMIT + 1))
            log.write("login", "again")
            self.assertTrue(path.with_name("security.log.1").is_file())
            self.assertLess(path.stat().st_size, 1000)


class InstanceLockTests(TestCase):
    def test_second_copy_is_refused_and_released_lock_can_be_retaken(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "mailvault.lock"
            first = InstanceLock(path)
            first.acquire()
            self.assertEqual(json.loads(path.read_text())["pid"], os.getpid())  # readable while locked
            with self.assertRaises(InstanceLockError) as refused:
                InstanceLock(path).acquire()  # a second handle, even in the same process, is refused by the OS
            self.assertIn(f"process {os.getpid()}", str(refused.exception))
            first.release()
            second = InstanceLock(path)
            second.acquire()
            second.release()

    def test_stale_and_garbage_lock_files_do_not_block(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "mailvault.lock"
            for junk in (json.dumps({"pid": os.getpid() + 1}), "", "not json", '{"pid": "x"}', "[1]"):
                path.write_text(junk)  # left behind by a crash: no process holds the OS lock
                lock = InstanceLock(path, alive=lambda pid: True)
                lock.acquire()
                self.assertEqual(json.loads(path.read_text())["pid"], os.getpid())
                lock.release()

    def test_simultaneous_starts_have_exactly_one_winner(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "mailvault.lock"
            go = Path(directory) / "go"
            code = ("import sys, time; from pathlib import Path; from mailvault.web.session import InstanceLock, InstanceLockError\n"
                    "go = Path(sys.argv[2])\n"
                    "while not go.exists(): time.sleep(0.001)\n"
                    "lock = InstanceLock(Path(sys.argv[1]))\n"
                    "try:\n    lock.acquire()\nexcept InstanceLockError:\n    sys.exit(7)\n"
                    "time.sleep(1.5); lock.release(); sys.exit(0)\n")
            racers = [subprocess.Popen([sys.executable, "-c", code, str(path), str(go)], cwd=ROOT) for _ in range(6)]
            time.sleep(1.0)  # let every process start and wait at the line
            go.write_text("go")
            codes = sorted(racer.wait(timeout=60) for racer in racers)
            self.assertEqual(codes, [0, 7, 7, 7, 7, 7])

    def test_failed_pid_record_gives_the_lock_back(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "mailvault.lock"
            with patch("mailvault.web.session.os.fsync", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    InstanceLock(path).acquire()
            again = InstanceLock(path)
            again.acquire()  # nothing was left holding it
            again.release()

    def test_stale_tab_gets_401_so_it_stops_instead_of_tripping_the_lockout(self):
        with TemporaryDirectory() as directory:
            accounts = Accounts(Path(directory) / "home")
            accounts.add("a@example.test")
            guard = SessionGuard(max_failures=10, lockout=60)
            hub = create_hub(SimpleNamespace(credentials=None, port=PORT), accounts, guard=guard)
            client = TestClient(hub, base_url=f"http://127.0.0.1:{PORT}", follow_redirects=False)
            token = client.get(f"/?key={guard.launch_key}").headers["location"].removeprefix("/#session=")
            stale = client.get("/api/progress", headers={"x-mailvault-session": "token-from-an-old-session"})
            self.assertEqual(stale.status_code, 401)
            self.assertEqual(client.get("/api/session", headers={"x-mailvault-session": token}).status_code, 200)

    def test_pid_alive(self):
        self.assertTrue(pid_alive(os.getpid()))
        self.assertFalse(pid_alive(0))
        self.assertFalse(pid_alive(0x7FFFFFF0))

    def test_a_real_second_process_is_refused(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "mailvault.lock"
            holder = InstanceLock(path)
            holder.acquire()
            try:
                code = ("import sys; from pathlib import Path; from mailvault.web.session import InstanceLock, InstanceLockError\n"
                        "try:\n    InstanceLock(Path(sys.argv[1])).acquire()\nexcept InstanceLockError:\n    sys.exit(7)\n")
                done = subprocess.run([sys.executable, "-c", code, str(path)], cwd=ROOT, capture_output=True)
                self.assertEqual(done.returncode, 7)
            finally:
                holder.release()

    def test_dashboard_takes_the_lock_before_serving(self):
        text = (ROOT / "mailvault/web/server.py").read_text(encoding="utf-8")
        self.assertLess(text.index("locks.hold(registry.home)"), text.index("uvicorn.run("))
        self.assertIn("locks=locks", text)
        self.assertIn("locks.release_all()", text)


class AccountFolderLockTests(TestCase):
    """The dashboard locks its home AND each account folder it opens; the CLI locks its home (if any) AND the
    account's state folder. So `python -m mailvault --state <account folder>` meets a running dashboard."""

    def setUp(self):
        self._t = TemporaryDirectory()
        self.addCleanup(self._t.cleanup)
        root = Path(self._t.name)
        self.accounts = Accounts(root / "home")
        self.accounts.add("a@example.test", str(root / "custom-a"), None)  # custom folder outside the home
        self.state = Path(self.accounts.get("a@example.test").state)
        self.locks = LockSet()
        self.addCleanup(self.locks.release_all)
        self.locks.hold(self.accounts.home)
        hub = create_hub(SimpleNamespace(credentials=None, port=PORT), self.accounts, locks=self.locks)
        self.client = TestClient(hub, base_url=f"http://127.0.0.1:{PORT}", raise_server_exceptions=False)
        # No request here: the first request opens (and locks) the account.

    def open_account(self):
        return self.client.get("/api/session", headers={"x-mailvault-account": "a@example.test"})

    def cli_with_state_only(self):
        code = ("import sys; from pathlib import Path; from mailvault.web.session import LockSet, InstanceLockError\n"
                "locks = LockSet()\n"
                "try:\n    locks.hold(Path(sys.argv[1]))\nexcept InstanceLockError:\n    sys.exit(7)\n"
                "locks.release_all()\n")
        return subprocess.run([sys.executable, "-c", code, str(self.state)], cwd=ROOT, capture_output=True).returncode

    def test_cli_with_only_state_is_refused_once_the_dashboard_opened_the_account(self):
        self.assertEqual(self.open_account().status_code, 200)
        self.assertEqual(self.cli_with_state_only(), 7)

    def test_dashboard_waits_while_a_cli_run_holds_the_account_folder(self):
        cli = InstanceLock(self.state / "mailvault.lock")  # stands in for a CLI process changing this account
        cli.acquire()
        try:
            busy = self.open_account()
            self.assertEqual(busy.status_code, 409)
            self.assertIn("command is running", busy.json()["detail"])
        finally:
            cli.release()
        self.assertEqual(self.open_account().status_code, 200)  # works once the CLI run finished

    def test_cli_execute_takes_home_and_state_locks(self):
        seen = []

        def probe(*a, **k):
            for folder in (self.accounts.home, self.state):
                other = InstanceLock(Path(folder) / "mailvault.lock")
                try:
                    other.acquire()
                    other.release()
                    seen.append(False)
                except InstanceLockError:
                    seen.append(True)
            return []
        self.locks.release_all()  # no dashboard for this one
        argv = ["mailvault", "--home", str(self.accounts.home), "--account", "a@example.test", "undo-all", "--apply"]
        with patch.object(sys, "argv", argv), patch.object(cli, "connect"), \
                patch.object(cli.tools, "undo_all", side_effect=probe):
            cli.execute(cli.command_line())
        self.assertEqual(seen, [True, True])

    def test_same_folder_is_held_once_per_process(self):
        self.assertEqual(self.open_account().status_code, 200)
        self.assertEqual(len(self.locks.held), 2)  # home + account folder
        self.locks.hold(self.accounts.home)  # already held: no second OS lock, no error
        self.locks.hold(self.state)
        self.assertEqual(self.open_account().status_code, 200)
        self.assertEqual(len(self.locks.held), 2)


class PathSafetyTests(TestCase):
    def test_folder_names_windows_specials_are_refused(self):
        bad = [r"C:\Users\x\file.txt:stream", r"C:\Users\x\back:up", r"C:\Users\x\folder.", r"C:\Users\x\sub .\x",
               r"C:\Users\x\CON", r"C:\Users\x\con.txt", r"C:\Users\x\NUL ", r"C:\Users\x\COM1.backup",
               r"\\server\share\x", r"\\?\C:\x", r"\\.\PhysicalDrive0", "//server/share", "C:\\", "relative\\dir",
               r"..\x", "C:\\Users\\x\\" + "a" * 250, "C:\\Users\\x\nname", r"C:\Windows\System32"]
        for value in bad:
            with self.assertRaises(AccountError, msg=value):
                clean_folder(value, "Folder")
        self.assertEqual(clean_folder(r"C:\Users\Public\MailVault backups", "Folder").name, "MailVault backups")

    @skipUnless(os.name == "nt", "Windows junctions")
    def test_junction_into_windows_folder_is_refused(self):
        with TemporaryDirectory() as directory:
            link = Path(directory) / "link"
            made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), os.environ["SystemRoot"]], capture_output=True)
            if made.returncode:
                self.skipTest("cannot create a junction here")
            try:
                with self.assertRaises(AccountError):
                    clean_folder(str(link / "sub"), "Folder")
            finally:
                os.rmdir(link)

    def test_attachment_names_cannot_escape_or_hit_special_devices(self):
        names = ["../../evil.txt", "..\\..\\evil.txt", "a/b/c.txt", "C:\\Windows\\x.dll", "con", "NUL.txt", "aux.tar.gz",
                 "com1", "file.txt:stream", "file.txt::$DATA", "trail.", "trail ", ". .", "...", "x" * 400 + ".pdf",
                 "\\\\server\\share\\f.txt", "a\x00b.txt", "PROGRA~1", "lpt9.", "evil\r\nBcc: x@y"]
        store = LocalStore("C:/some/root")
        for name in names:
            cleaned = sanitize_name(name)
            self.assertNotRegex(cleaned, r'[<>:"/\\|?*\x00-\x1f]', name)
            self.assertNotIn("..", cleaned)
            self.assertFalse(cleaned.endswith((" ", ".")), name)
            self.assertNotIn(cleaned.partition(".")[0].casefold(), {"con", "nul", "aux", "prn", "com1", "lpt9"}, name)
            self.assertLessEqual(len(cleaned), 120)
            self.assertEqual(store.path(name, "a" * 64).parent.parent, store.root)

    def test_archive_ids_cannot_traverse(self):
        with TemporaryDirectory() as directory:
            archive = Archive(Path(directory), "a@example.test")
            for bad in ("..", "../x", "..\\x", "a/b", "C:x", "x:stream", "con.", "", "a" * 129, "a b", "x\x00", "%2e%2e", "a.b"):
                with self.assertRaises(ValueError, msg=bad):
                    archive.path(bad)

    @skipUnless(os.name == "nt", "Windows junctions")
    def test_archive_entry_that_is_a_junction_elsewhere_is_refused(self):
        with TemporaryDirectory() as directory, TemporaryDirectory() as outside:
            archive = Archive(Path(directory), "a@example.test")
            archive.directory.mkdir(parents=True)
            made = subprocess.run(["cmd", "/c", "mklink", "/J", str(archive.directory / "msg1"), outside],
                                  capture_output=True)
            if made.returncode:
                self.skipTest("cannot create a junction here")
            try:
                with self.assertRaises(ValueError):
                    archive.read("msg1")
            finally:
                os.rmdir(archive.directory / "msg1")

    def test_bundle_entry_names(self):
        good = ["archive/abc/manifest.json", "archive-index.sqlite3"]
        bad = ["../x", "archive/../../x", "/etc/passwd", "\\x", "C:/x", "archive/a:stream", "archive/con/x", "archive/x.",
               "archive/x ", "archive//x", "archive/./x", "", "archive/\x00", 5, None, "archive/nul.txt", "a\\..\\..\\b"]
        for name in good:
            self.assertTrue(tools.safe_bundle_name(name), name)
        for name in bad:
            self.assertFalse(tools.safe_bundle_name(name), name)

    def test_hostile_bundle_manifest_is_rejected_and_writes_nothing(self):
        with TemporaryDirectory() as directory:
            base = Path(directory)
            bundle, archive_root, state = base / "bundle", base / "root", base / "state"
            bundle.mkdir()
            outside = base / "outside.txt"
            digest = tools.checksum(b"x")
            for name in ("archive/../../outside.txt", "archive/x:stream", str(outside)):
                (bundle / "bundle-manifest.json").write_text(json.dumps(
                    {"account": "a@example.test", "encrypted": False, "files": {name: digest}}))
                self.assertFalse(tools.verify_bundle(bundle)["ok"], name)
                with self.assertRaises(ValueError):
                    tools.restore_bundle(bundle, archive_root, state)
            self.assertFalse(outside.exists())

    def test_export_refuses_destination_inside_archive(self):
        with TemporaryDirectory() as directory:
            state = Path(directory) / "state"
            archive = Archive(state / "archive", "a@example.test")
            archive.backup(b"Subject: x\r\n\r\nbody", {"id": "m1"})
            with self.assertRaises(ValueError):
                tools.export_bundle(archive, state, archive.directory / "bundle")
            result = tools.export_bundle(archive, state, Path(directory) / "outside-bundle")
            self.assertEqual(result["files"], 2)
            self.assertTrue(tools.verify_bundle(Path(directory) / "outside-bundle")["ok"])

    def test_verify_all_error_has_no_path(self):
        with TemporaryDirectory() as directory:
            archive = Archive(Path(directory), "a@example.test")
            archive.backup(b"Subject: x\r\n\r\nbody", {"id": "m1"})
            (archive.path("m1") / "original.eml").unlink()
            report = tools.verify_all(archive)
            self.assertEqual(len(report["failed"]), 1)
            self.assertNotIn(directory.replace("\\", "\\\\"), json.dumps(report))
            self.assertNotIn(directory, json.dumps(report))


class OutputEscapingTests(TestCase):
    def run_strip(self, name, url):
        message = EmailMessage()
        message["From"], message["To"], message["Subject"] = "a@example.test", "b@example.test", "hello"
        message.set_content("plain body")
        message.add_alternative("<html><body><p>hi</p></body></html>", subtype="html")
        message.add_attachment(b"data" * 10, maintype="application", subtype="octet-stream", filename="safe.bin")
        from urllib.parse import quote
        raw = message.as_bytes().replace(b'filename="safe.bin"', b"filename*=utf-8''" + quote(name, safe="").encode())
        out = strip_attachments(raw, links=lambda n, d: url)
        return BytesParser(policy=policy.SMTPUTF8).parsebytes(out)

    def test_hostile_filename_and_url_are_escaped_in_html_and_cannot_add_headers(self):
        name = '<img src=x onerror=alert(1)>"\'\r\nBcc: victim@example.test\x1b[31m.pdf'
        url = 'file:///C:/x/"><script>alert(1)</script>'
        result = self.run_strip(name, url)
        self.assertIsNone(result["Bcc"])
        html = result.get_body(preferencelist=("html",)).get_content()
        plain = result.get_body(preferencelist=("plain",)).get_content()
        self.assertNotIn("<img src=x", html)
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;img", html)
        self.assertNotIn("\x1b", plain)
        self.assertNotRegex(plain, r"\n\s*Bcc:")

    def test_local_store_links_are_file_uris_without_markup(self):
        url = LocalStore("C:/some/root").url('a"><script>.pdf', "b" * 64)
        self.assertTrue(url.startswith("file:///"))
        self.assertNotRegex(url, r'["<> ]')

    def test_csv_cells_are_neutralised(self):
        for value in ("=cmd|' /C calc'!A0", "+1+1", "-2+3", "@SUM(A1)", "\t=1", "\r=1"):
            self.assertTrue(browser.safe_cell(value).startswith("'"), value)
        self.assertEqual(browser.safe_cell("plain"), "plain")

    def test_download_filename_cannot_inject_headers(self):
        from mailvault.web.server import downloadable
        response = downloadable(b"x", 'a"\r\nSet-Cookie: x=1\r\n\r\n<script>.txt')
        disposition = response.headers["content-disposition"]
        self.assertNotIn("\r", disposition)
        self.assertNotIn("\n", disposition)
        self.assertNotIn('"', disposition.split("filename*=")[1])
        self.assertNotIn("set-cookie", response.headers)

    def test_frontend_has_no_raw_html_or_script_urls(self):
        for path in (ROOT / "frontend" / "src").rglob("*.ts*"):
            text = path.read_text(encoding="utf-8")
            for pattern in ("dangerouslySetInnerHTML", "innerHTML", "outerHTML", "document.write", "eval(",
                            "new Function", "javascript:", "insertAdjacentHTML", "window.open("):
                self.assertNotIn(pattern, text, f"{path.name}: {pattern}")
            for match in re.finditer(r"<a\s[^>]*target=[\"']_blank[\"'][^>]*>", text):
                self.assertIn("noopener", match.group(0), path.name)


class LimitAndInjectionTests(TestCase):
    def test_glob_patterns_cannot_cause_catastrophic_backtracking(self):
        started = time.perf_counter()
        for pattern in ("*a" * 40 + "b", "*" * 100, "[a-z]*" * 20 + "!", "?*" * 50, "*[" * 30, "[" * 50,
                        "*.*.*.*.*.*.*.*.*x"):
            name_matches(pattern, "a" * 4000)
            name_matches(pattern, "a.b" * 1500)
        self.assertLess(time.perf_counter() - started, 3.0)

    def test_gmail_query_building_cannot_inject_operators_or_lines(self):
        query = browser.gmail_query(q="x\r\nlabel:inbox", sender='a" OR from:"b', label='x"\\ -in:trash',
                                    older_than_days=3, min_bytes=9)
        self.assertNotRegex(query, r"[\r\n\x00]")
        self.assertEqual(query.count('"'), 4)
        self.assertIn('from:"a  OR from: b"', query)

    def test_generic_failures_do_not_echo_exception_text(self):
        text = tools.plain_error(RuntimeError(r"secret C:\Users\me\token-x.dpapi"))
        self.assertNotIn("secret", text)
        self.assertNotIn("dpapi", text)
        self.assertNotIn("Users", browser._clean_error(KeyError(r"C:\Users\me")))


class DependencyTests(TestCase):
    PACKAGES = {"googleapiclient": "google-api-python-client", "google_auth_oauthlib": "google-auth-oauthlib",
                "google": "google-api-python-client", "fastapi": "fastapi", "uvicorn": "uvicorn", "pydantic": "pydantic",
                "starlette": "fastapi", "httplib2": "google-api-python-client"}  # httplib2 is a transitive dependency
    OPTIONAL = {"PIL"}  # Pillow is optional: thumbnails fall back to size-capped originals

    def test_requirements_are_pinned_exactly(self):
        for name in ("requirements.txt", "requirements-dev.txt"):
            lines = [x.strip() for x in (ROOT / name).read_text().splitlines() if x.strip() and not x.startswith("#")]
            self.assertTrue(lines)
            for line in lines:
                self.assertRegex(line, r"^[A-Za-z0-9_.-]+==[0-9][0-9A-Za-z.]*$", f"{name}: {line}")

    def test_every_third_party_import_is_declared_and_nothing_declared_is_unused(self):
        declared = {line.split("==")[0].lower() for line in (ROOT / "requirements.txt").read_text().split() if "==" in line}
        used = set()
        for path in (ROOT / "mailvault").rglob("*.py"):
            for match in re.finditer(r"^\s*(?:from|import)\s+([A-Za-z_]\w*)", path.read_text(encoding="utf-8"), re.M):
                top = match.group(1)
                if top in sys.stdlib_module_names or top.startswith("mailvault") or top in self.OPTIONAL:
                    continue
                self.assertIn(top, self.PACKAGES, f"{path.name} imports undeclared {top}")
                used.add(self.PACKAGES[top])
        self.assertLessEqual(used, declared, "imported but not pinned in requirements.txt")
        self.assertFalse(declared - used - {"google-auth-oauthlib"}, "unused pinned dependency")


class HubErrorHeaderTests(TestCase):
    def test_hub_level_refusals_carry_security_headers(self):
        from mailvault.web.server import _json
        response = _json(403, "no")
        for name in ("cache-control", "x-content-type-options", "content-security-policy", "x-frame-options"):
            self.assertIn(name, response.headers)

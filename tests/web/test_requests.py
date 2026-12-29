import re
import json
import socket
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from mailvault.accounts import Accounts
from mailvault.storage.archive import checksum
from mailvault.tools import restore_bundle
from mailvault.web.server import create_hub, ensure_port_free
from mailvault.web.session import SessionGuard


class Base(TestCase):
    connector = staticmethod(lambda *a: MagicMock())

    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.accounts = Accounts(Path(self.directory.name) / "home")
        self.accounts.add("a@example.test")
        self.guard = SessionGuard(max_failures=50)
        args = SimpleNamespace(credentials=None, port=8765)
        self.client = TestClient(create_hub(args, self.accounts, connector=self.connector, guard=self.guard),
                                 base_url="http://127.0.0.1:8765", follow_redirects=False,
                                 raise_server_exceptions=False)
        token = self.client.get(f"/?key={self.guard.launch_key}").headers["location"].removeprefix("/#session=")
        self.h = {"x-mailvault-session": token, "x-mailvault-account": "a@example.test"}


class RequestValidationTests(Base):
    def test_bad_json_and_wrong_types_are_422_not_500(self):
        for body in (b"{not json", b"[]", b'{"directory": 5}', b'{"parts": "x"}'):
            response = self.client.post("/api/tools/bundle/verify", headers={**self.h, "content-type": "application/json"},
                                        content=body)
            self.assertEqual(response.status_code, 422, body)
        response = self.client.post("/api/messages/abc/optimize", headers=self.h, json={"parts": [[-1]]})
        self.assertEqual(response.status_code, 422)

    def test_unknown_or_malformed_account_is_404(self):
        for value in ("nobody@example.test", "not-an-email"):
            h = {**self.h, "x-mailvault-account": value}
            self.assertEqual(self.client.post("/api/rules", headers=h, json={}).status_code, 404, value)

    def test_unhandled_error_is_generic(self):
        response = self.client.get("/api/archive/..%2f..%2fsecret", headers=self.h)
        self.assertIn(response.status_code, {404, 409})
        self.assertNotIn(self.directory.name, response.text)

    def test_malformed_launch_query_is_refused_not_500(self):
        fresh = SessionGuard()
        args = SimpleNamespace(credentials=None, port=8765)
        client = TestClient(create_hub(args, self.accounts, guard=fresh), base_url="http://127.0.0.1:8765",
                            follow_redirects=False, raise_server_exceptions=False)
        for query in ("key=%FF", "key=%ff%fe", "x&key=", "key"):
            self.assertIn(client.get("/?" + query).status_code, {403, 200, 503}, query)
        self.assertEqual(client.get("/?key=%FF").status_code, 403)

    def test_bad_launch_keys_count_toward_lockout(self):
        guard = SessionGuard(max_failures=3)
        client = TestClient(create_hub(SimpleNamespace(credentials=None, port=8765), self.accounts, guard=guard),
                            base_url="http://127.0.0.1:8765", follow_redirects=False)
        for _ in range(3):
            client.get("/?key=%FF")
        self.assertTrue(guard.limited())


class BundleTraversalTests(TestCase):
    def test_import_cannot_write_outside_archive_folder(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            bundle, archive_root, state = root / "bundle", root / "arch", root / "state"
            bundle.mkdir()
            (bundle / "evil.txt").write_bytes(b"pwn")
            manifest = {"account": "a@example.test", "encrypted": False,
                        "files": {"archive/../evil.txt": checksum(b"pwn")}}
            (bundle / "bundle-manifest.json").write_text(json.dumps(manifest))
            try:
                restore_bundle(bundle, archive_root, state)
            except ValueError:
                pass
            self.assertFalse((archive_root / "evil.txt").exists())
            self.assertEqual(list(root.rglob("evil.txt")), [bundle / "evil.txt"])


class PortTests(TestCase):
    def test_port_in_use_is_reported_before_any_link_is_shown(self):
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            port = busy.getsockname()[1]
            with self.assertRaises(SystemExit):
                ensure_port_free(port)
        ensure_port_free(port)


class ServerErrorTests(Base):
    connector = staticmethod(lambda *a: (_ for _ in ()).throw(RuntimeError(r"secret C:\path\token")))

    def test_unexpected_error_gives_one_generic_response(self):
        response = self.client.post("/api/connect", headers=self.h)
        self.assertEqual(response.status_code, 500)
        self.assertNotIn("secret", response.text)
        self.assertNotIn("token", response.text)


class BodyLimitTests(Base):
    def test_oversized_body_is_413(self):
        response = self.client.post("/api/tools/bundle/verify", headers={**self.h, "content-type": "application/json"},
                                    content=b" " * 1_048_577)
        self.assertEqual(response.status_code, 413)


class FilterValidationTests(Base):
    def test_unknown_kind_and_bad_age_are_422(self):
        for body in ({"kinds": ["exe"]}, {"older_than_days": -1}, {"kinds": "images"}):
            response = self.client.post("/api/cleanup/plan", headers={**self.h, "content-type": "application/json"},
                                        content=json.dumps(body).encode())
            self.assertEqual(response.status_code, 422, body)


class SortOptionTests(Base):
    def test_every_sort_option_in_the_page_is_accepted(self):
        source = (Path(__file__).resolve().parents[2] / "frontend/src/attachments.tsx").read_text(encoding="utf-8")
        options = re.findall(r"\['(\w+)',", source.split("const SORTS")[1].split("];")[0])
        self.assertIn("size", options)
        for option in options:
            response = self.client.get("/api/attachments", params={"sort": option})
            self.assertNotEqual(response.status_code, 422, option)

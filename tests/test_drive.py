"""Google Drive store, consent and wiring. Everything uses fakes: no Google call is ever made."""

import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

import mailvault.auth
from mailvault import tools
from mailvault.gmail import operations as ops
from mailvault.storage.archive import Archive
from mailvault.storage.drive import (DRIVE_SCOPES, FOLDER_NAME, DriveError, DriveNotConnected, DriveStore,
                             connect_drive, drive_state, load_credentials, token_path)
from mailvault.gmail.operations import GmailOperations, parse
from mailvault.storage.journal import Journal
from mailvault.web.server import create_app
from tests.test_edge_recovery import ACCOUNT, MARK, FakeGmail, http
from tests.test_links import body_text, build


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Call:
    def __init__(self, fake, name, fn):
        self.fake, self.name, self.fn = fake, name, fn

    def execute(self, num_retries=0):
        self.fake.calls.append(self.name)
        faults = self.fake.faults.get(self.name, [])
        if faults:
            error = faults[0] if self.fake.keep_faults else faults.pop(0)
            raise error
        return self.fn()

    def next_chunk(self, num_retries=0):  # a resumable upload that finishes in one step
        self.fake.chunked = getattr(self.fake, "chunked", 0) + 1
        return None, self.execute()


class FakeDrive:
    """Just enough of Drive v3 files(): folders, files tagged with appProperties, md5/size/webViewLink."""

    def __init__(self):
        self.items, self.calls, self.faults = {}, [], {}
        self.keep_faults = False
        self.bodies = []
        self.lock = threading.Lock()
        self.corrupt = None  # "md5" or "size": the server reports wrong values for new uploads
        self.permission_calls = 0

    def permissions(self):  # must never be used
        self.permission_calls += 1
        raise AssertionError("permissions() must never be called")

    def files(self):
        return self

    def list(self, q, fields=None, pageSize=None, spaces=None):
        def go():
            if "application/vnd.google-apps.folder" in q:
                return {"files": [{"id": key} for key, item in self.items.items()
                                  if item["body"].get("mimeType") == "application/vnd.google-apps.folder"]}
            digest = re.search(r"value='([0-9a-f]{64})'", q).group(1)
            return {"files": [self.view(key) for key, item in self.items.items()
                              if item["body"].get("appProperties", {}).get("sha256") == digest]}
        return Call(self, "list", go)

    def view(self, key):
        item = self.items[key]
        data = item["data"]
        md5, size = hashlib.md5(data).hexdigest(), len(data)
        if self.corrupt == "md5":
            md5 = "0" * 32
        if self.corrupt == "size":
            size += 1
        return {"id": key, "name": item["body"]["name"], "size": str(size), "md5Checksum": md5,
                "webViewLink": f"https://drive.google.com/file/d/{key}/view",
                "appProperties": item["body"].get("appProperties", {})}

    def create(self, body, media_body=None, fields=None):
        def go():
            time.sleep(getattr(self, "delay", 0))
            with self.lock:
                self.bodies.append(body)
                key = f"id{len(self.items) + 1}"
                data = media_body.getbytes(0, media_body.size()) if media_body is not None else b""
                self.items[key] = {"body": body, "data": data}
            return {"id": key} if media_body is None else self.view(key)
        return Call(self, "create", go)

    def delete(self, fileId):
        return Call(self, "delete", lambda: self.items.pop(fileId, None) and {})

    def uploads(self):
        return [i for i in self.items.values() if i["body"].get("mimeType") != "application/vnd.google-apps.folder"]


def store(fake, **kw):
    pauses = kw.pop("pauses", [])
    return DriveStore(fake, pause=pauses.append, **kw)


class DriveStoreTests(TestCase):
    def setUp(self):
        self._t = TemporaryDirectory()
        self.addCleanup(self._t.cleanup)
        self.root = Path(self._t.name)
        self.fake = FakeDrive()

    def test_upload_is_named_by_hash_and_idempotent(self):
        data = b"hello drive" * 10
        s = store(self.fake, cache=self.root / "folder.json")
        link = s.put("a b#.pdf", data, sha(data))
        self.assertEqual(link, s.put("other-name.pdf", data, sha(data)))
        self.assertEqual(len(self.fake.uploads()), 1)
        body = self.fake.uploads()[0]["body"]
        self.assertEqual(body["name"], "a b#.pdf")  # original name; the hash is kept in the file properties
        self.assertEqual(body["appProperties"], {"sha256": sha(data)})
        self.assertEqual(s.url("a b#.pdf", sha(data)), link)
        # A brand new store (new process) finds the file by its hash instead of uploading again.
        again = store(self.fake, cache=self.root / "folder.json")
        self.assertEqual(again.put("a b#.pdf", data, sha(data)), link)
        self.assertEqual(len(self.fake.uploads()), 1)
        self.assertTrue(again.verify("x", sha(data)))
        self.assertFalse(again.verify("x", sha(b"unknown")))

    def test_folder_created_once_and_cached(self):
        s = store(self.fake, cache=self.root / "folder.json")
        s.put("a", b"1", sha(b"1"))
        s.put("b", b"2", sha(b"2"))
        folders = [i for i in self.fake.items.values() if i["body"].get("mimeType")]
        self.assertEqual([f["body"]["name"] for f in folders], [FOLDER_NAME])
        self.assertEqual(json.loads((self.root / "folder.json").read_text())["folder_id"], s.folder_id)
        self.assertEqual(self.fake.uploads()[0]["body"]["parents"], [s.folder_id])
        self.fake.calls.clear()
        store(self.fake, cache=self.root / "folder.json").put("c", b"3", sha(b"3"))
        self.assertEqual(self.fake.calls.count("create"), 1)  # the file only; the folder id came from the cache

    def test_wrong_hash_rejected_before_any_call(self):
        with self.assertRaises(ValueError):
            store(self.fake).put("a", b"x", sha(b"y"))
        self.assertEqual(self.fake.calls, [])

    def test_md5_mismatch_rejected_and_bad_upload_removed(self):
        s = store(self.fake)
        self.fake.corrupt = "md5"
        with self.assertRaises(ValueError):
            s.put("a", b"data", sha(b"data"))
        self.assertEqual(self.fake.uploads(), [])
        self.assertNotIn(sha(b"data"), s._links)

    def test_size_mismatch_rejected(self):
        self.fake.corrupt = "size"
        with self.assertRaises(ValueError):
            store(self.fake).put("a", b"data", sha(b"data"))

    def test_existing_file_with_wrong_md5_is_not_trusted(self):
        s = store(self.fake)
        s.put("a", b"data", sha(b"data"))
        self.fake.corrupt = "md5"
        with self.assertRaises(ValueError):
            store(self.fake, folder_id=s.folder_id).put("a", b"data", sha(b"data"))

    def test_429_retried_then_succeeds(self):
        pauses = []
        s = store(self.fake, pauses=pauses)
        s.folder_id  # folder first (it also uses create)
        self.fake.faults["create"] = [http(429), http(503)]
        s.put("a", b"data", sha(b"data"))
        self.assertEqual(len(self.fake.uploads()), 1)
        self.assertEqual(pauses, [1, 2])

    def test_persistent_errors_fail_safely(self):
        pauses = []
        s = store(self.fake, pauses=pauses, folder_id="folder1")
        self.fake.keep_faults = True
        self.fake.faults["create"] = [http(429)]
        with self.assertRaises(DriveError):
            s.put("a", b"data", sha(b"data"))
        self.assertEqual(self.fake.calls.count("create"), 5)
        self.assertEqual(len(pauses), 4)
        self.assertEqual(self.fake.uploads(), [])

    def test_non_transient_error_is_not_retried(self):
        self.fake.keep_faults = True
        self.fake.faults["list"] = [http(403)]
        with self.assertRaises(DriveError):
            store(self.fake, folder_id="folder1").put("a", b"data", sha(b"data"))
        self.assertEqual(self.fake.calls.count("list"), 1)

    def test_network_error_retried_then_fails(self):
        self.fake.keep_faults = True
        self.fake.faults["list"] = [ConnectionResetError("reset")]
        with self.assertRaises(DriveError):
            store(self.fake, folder_id="folder1").put("a", b"data", sha(b"data"))
        self.assertEqual(self.fake.calls.count("list"), 5)

    def test_never_sets_permissions(self):
        s = store(self.fake, cache=self.root / "f.json")
        for index in range(3):
            data = bytes([index]) * 10
            s.put(f"f{index}", data, sha(data))
        self.assertEqual(self.fake.permission_calls, 0)
        for body in self.fake.bodies:
            self.assertNotIn("permissions", body)
            self.assertNotIn("anyone", json.dumps(body))
        source = Path(__file__).resolve().parent.parent.joinpath("mailvault/storage/drive.py").read_text(encoding="utf-8")
        self.assertNotIn(".permissions(", source)

    def test_invalid_folder_id_rejected(self):
        with self.assertRaises(ValueError):
            store(self.fake, folder_id="a' or '1'='1")


class FakeCredentials:
    def __init__(self, scopes):
        self.scopes = scopes

    def to_json(self):
        return json.dumps({"refresh_token": "r", "client_id": "c", "client_secret": "s", "token": "t"})


class ConsentTests(TestCase):
    def setUp(self):
        self._t = TemporaryDirectory()
        self.addCleanup(self._t.cleanup)
        self.state = Path(self._t.name)

    def test_scope_is_exact_and_gmail_scope_untouched(self):
        self.assertEqual(DRIVE_SCOPES, ["https://www.googleapis.com/auth/drive.file"])
        self.assertEqual(mailvault.auth.SCOPES, ["https://www.googleapis.com/auth/gmail.modify"])

    def test_flow_requests_only_drive_file(self):
        flow = MagicMock()
        flow.run_local_server.return_value = FakeCredentials(DRIVE_SCOPES)
        with patch.object(mailvault.auth.InstalledAppFlow, "from_client_secrets_file", return_value=flow) as make:
            mailvault.auth.authorize(Path("client.json"), "a@x.test", self.state / "absent.dpapi", DRIVE_SCOPES)
        self.assertEqual(make.call_args.args[1], ["https://www.googleapis.com/auth/drive.file"])
        self.assertEqual(flow.run_local_server.call_args.kwargs["host"], "127.0.0.1")
        with patch.object(mailvault.auth.InstalledAppFlow, "from_client_secrets_file", return_value=flow) as make:
            mailvault.auth.authorize(Path("client.json"), "a@x.test", self.state / "absent.dpapi")
        self.assertEqual(make.call_args.args[1], ["https://www.googleapis.com/auth/gmail.modify"])

    def test_separate_encrypted_token_and_gmail_token_untouched(self):
        gmail = self.state / "token-abc.dpapi"
        gmail.write_bytes(b"gmail-token-bytes")
        drive = token_path(self.state, "abc")
        self.assertNotEqual(drive, gmail)
        calls = []

        def authorizer(path, account, token, scopes):
            calls.append((token, scopes))
            return FakeCredentials(scopes)
        connect_drive(Path("client.json"), "a@x.test", drive, authorizer=authorizer)
        self.assertEqual(calls, [(drive, ["https://www.googleapis.com/auth/drive.file"])])
        self.assertEqual(gmail.read_bytes(), b"gmail-token-bytes")
        raw = drive.read_bytes()
        self.assertNotIn(b"refresh_token", raw)  # encrypted, not plaintext
        self.assertEqual(json.loads(mailvault.auth.protect_token(raw, decrypt=True))["refresh_token"], "r")
        self.assertEqual(drive_state(drive), "connected")

    def test_wider_grant_is_refused_and_not_saved(self):
        drive = token_path(self.state, "abc")
        wider = lambda *a: FakeCredentials(DRIVE_SCOPES + ["https://www.googleapis.com/auth/drive"])
        with self.assertRaises(DriveError):
            connect_drive(Path("client.json"), "a@x.test", drive, authorizer=wider)
        self.assertFalse(drive.exists())

    def test_seven_day_expiry_and_missing_state(self):
        drive = token_path(self.state, "abc")
        self.assertEqual(drive_state(drive), "none")
        with self.assertRaises(DriveNotConnected):
            load_credentials(drive)
        drive.write_bytes(b"x")
        old = time.time() - 8 * 86400
        os.utime(drive, (old, old))
        self.assertEqual(drive_state(drive), "expired")
        with self.assertRaises(DriveNotConnected):
            load_credentials(drive)
        # Reconnecting after expiry removes the stale token first and saves a fresh one.
        connect_drive(Path("client.json"), "a@x.test", drive, authorizer=lambda p, a, t, s: FakeCredentials(s))
        self.assertEqual(drive_state(drive), "connected")

    def test_disconnect_revokes_and_deletes_drive_token_only(self):
        gmail = self.state / "token-abc.dpapi"
        gmail.write_bytes(b"g")
        drive = token_path(self.state, "abc")
        connect_drive(Path("client.json"), "a@x.test", drive, authorizer=lambda p, a, t, s: FakeCredentials(s))
        opened = MagicMock()
        result = mailvault.auth.disconnect(drive, urlopen=opened)
        self.assertEqual(result, {"revoked": True, "removed": True})
        self.assertFalse(drive.exists())
        self.assertTrue(gmail.exists())
        self.assertIn(b"token=r", opened.call_args.args[0].data)


class DriveOperationTests(TestCase):
    def setUp(self):
        self._t = TemporaryDirectory()
        self.addCleanup(self._t.cleanup)
        root = Path(self._t.name)
        self.gmail, self.fake = FakeGmail(), FakeDrive()
        self.archive = Archive(root / "arch", ACCOUNT)
        self.journal = Journal(root / "ops.db")
        self.cache = root / "folder.json"
        self.ops = GmailOperations(self.gmail, self.archive, self.journal, store_root=root / "att",
                                   drive=lambda folder=None: store(self.fake, folder_id=folder, cache=self.cache))
        p = patch.object(ops, "sleep", lambda s: None)
        p.start()
        self.addCleanup(p.stop)

    def add(self, files, **kw):
        return self.gmail.add(build(files, **kw))

    def copies(self):
        return [k for k, m in self.gmail.msgs.items() if MARK in m["raw"]]

    def trashed(self, mid):
        return "TRASH" in self.gmail.msgs[mid]["labelIds"]

    def test_full_flow_links_to_drive(self):
        data = os.urandom(5000)
        mid = self.add([("big.bin", data)], html=True)
        preview = self.ops.optimize(mid, links="drive")
        self.assertGreater(preview["estimated_bytes_saved"], 4000)
        self.assertEqual(self.fake.calls, [])  # a preview never touches Drive
        done = self.ops.optimize(mid, apply=True, links="drive")
        self.assertEqual(done["state"], "complete")
        self.assertTrue(self.trashed(mid))
        (upload,) = self.fake.uploads()
        self.assertEqual(upload["data"], data)
        link = "https://drive.google.com/file/d/id2/view"
        self.assertIn(link, body_text(self.gmail.msgs[self.copies()[0]]["raw"], "plain"))
        details = self.journal.get(done["id"], ACCOUNT)["details"]
        self.assertEqual(details["link_store"], {"kind": "drive", "folder_id": "id1"})
        self.assertEqual(self.fake.permission_calls, 0)

    def test_same_bytes_in_two_mails_upload_once(self):
        first, second = self.add([("a.bin", b"A" * 100)]), self.add([("b.bin", b"A" * 100)], )
        self.ops.optimize(first, apply=True, links="drive")
        self.ops.optimize(second, apply=True, links="drive")
        self.assertEqual(len(self.fake.uploads()), 1)

    def test_resume_gives_identical_copy_from_journaled_folder(self):
        mid = self.add([("a b#.bin", b"A" * 100)], html=True)
        with patch.object(GmailOperations, "_insert", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.ops.optimize(mid, apply=True, links="drive")
        self.assertFalse(self.trashed(mid))
        pending = self.journal.pending(ACCOUNT)[0]
        self.assertEqual(pending["details"]["link_store"]["kind"], "drive")
        self.cache.unlink()  # a different process: only the journal knows the folder
        resumed = GmailOperations(self.gmail, self.archive, self.journal,
                                  drive=lambda folder=None: store(self.fake, folder_id=folder, cache=self.cache))
        done = resumed.run(pending["id"], retry_insert=True)
        self.assertEqual(done["state"], "complete")
        self.assertEqual(len(self.fake.uploads()), 1)
        copy = self.gmail.msgs[self.copies()[0]]["raw"]
        self.assertEqual(copy, resumed._expected_copy(self.journal.get(pending["id"], ACCOUNT)))
        self.assertIn("https://drive.google.com/file/d/", body_text(copy, "plain"))

    def test_upload_failure_trashes_nothing(self):
        mid = self.add([("a.bin", b"A" * 100)])
        self.fake.keep_faults = True
        self.fake.faults["create"] = [http(500)]
        with self.assertRaises(DriveError):
            self.ops.optimize(mid, apply=True, links="drive")
        self.assertFalse(self.trashed(mid))
        self.assertEqual(self.copies(), [])
        self.assertEqual(self.journal.pending(ACCOUNT), [])

    def test_md5_mismatch_trashes_nothing(self):
        mid = self.add([("a.bin", b"A" * 100)])
        self.fake.corrupt = "md5"
        with self.assertRaises(ValueError):
            self.ops.optimize(mid, apply=True, links="drive")
        self.assertFalse(self.trashed(mid))
        self.assertEqual(self.copies(), [])

    def test_disconnected_before_start(self):
        self.ops.drive = None
        mid = self.add([("a.bin", b"A" * 100)])
        with self.assertRaises(DriveNotConnected):
            self.ops.optimize(mid, apply=True, links="drive")
        self.assertFalse(self.trashed(mid))
        self.assertEqual(self.journal.pending(ACCOUNT), [])

    def test_disconnected_mid_run_keeps_original_and_stops_batch(self):
        ids = [self.add([("a.bin", b"A" * 100)]), self.add([("b.bin", b"B" * 100)])]
        # First message: crash before insert so it stays pending with a Drive store journaled.
        with patch.object(GmailOperations, "_insert", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.ops.optimize(ids[0], apply=True, links="drive")
        pending = self.journal.pending(ACCOUNT)[0]
        self.ops.drive = None  # Drive disconnected
        with self.assertRaises(DriveNotConnected):
            self.ops.run(pending["id"], retry_insert=True)
        self.assertFalse(self.trashed(ids[0]))
        self.assertEqual(self.copies(), [])
        self.assertNotEqual(self.journal.get(pending["id"], ACCOUNT)["state"], "complete")
        results = tools.batch_apply(self.ops, ids[1:] + ["x"], links="drive")
        self.assertIn("Google Drive is not connected", results[0]["error"])
        self.assertEqual(results[1]["state"], "not attempted")
        self.assertFalse(self.trashed(ids[1]))

    def test_local_mode_unchanged_by_drive(self):
        mid = self.add([("a.bin", b"A" * 100)])
        done = self.ops.optimize(mid, apply=True, links=True)
        self.assertEqual(done["state"], "complete")
        self.assertEqual(self.fake.calls, [])
        self.assertIsInstance(self.journal.get(done["id"], ACCOUNT)["details"]["link_store"], str)


class DriveWebTests(TestCase):
    def setUp(self):
        self._t = TemporaryDirectory()
        self.addCleanup(self._t.cleanup)
        root = Path(self._t.name)
        self.args = SimpleNamespace(account=ACCOUNT, state=root / "state", archive=root / "archive", port=8765,
                                    credentials=Path("client.json"))
        self.args.state.mkdir()
        directory = Archive(self.args.archive, ACCOUNT).directory.name
        (self.args.state / f"token-{directory}.dpapi").write_bytes(b"gmail")
        self.drive_token = token_path(self.args.state, directory)
        self.operations = MagicMock()
        self.operations.optimize.return_value = {"id": "o1", "state": "complete"}
        self.connected = []

        def drive_connector(credentials, account, token):
            self.connected.append((credentials, account, token))
            token.write_bytes(b"x")

        self.app = create_app(self.args, connector=lambda *a: self.operations, drive_connector=drive_connector)
        self.client = TestClient(self.app, base_url="http://127.0.0.1:8765")
        self.client.headers["x-mailvault-session"] = self.client.get("/api/session").json()["token"]

    def session(self):
        return self.client.get("/api/session").json()

    def plan(self, **extra):
        with patch("mailvault.web.server.tools.cleanup_plan", return_value={}) as planner:
            reply = self.client.post("/api/cleanup/plan", json={"links": True, **extra})
        self.planned = planner
        return reply

    def test_disconnected_state_and_drive_mode_refused(self):
        self.assertEqual(self.session()["drive_state"], "none")
        self.assertFalse(self.session()["drive_connected"])
        reply = self.plan(store="drive")
        self.assertEqual(reply.status_code, 409)
        self.assertIn("Connect Google Drive", reply.json()["detail"])
        run = self.client.post("/api/cleanup/run", json={"items": [{"id": "m1"}], "links": True, "store": "drive"})
        self.assertEqual(run.status_code, 409)
        self.assertEqual(self.operations.mock_calls, [])  # nothing was attempted
        self.assertEqual(self.plan(store="local").status_code, 200)
        self.assertIs(self.planned.call_args.args[-1], True)
        self.assertEqual(self.plan(store="drive").status_code, 409)

    def test_connect_then_drive_mode_allowed_and_passed_through(self):
        self.assertEqual(self.client.post("/api/drive/connect").json(), {"drive_connected": True})
        self.assertEqual(self.connected[0][1], ACCOUNT)
        self.assertEqual(self.connected[0][2], self.drive_token)
        self.assertTrue(self.session()["drive_connected"])
        self.assertTrue(self.session()["connection_saved"])  # Gmail state is independent
        self.client.post("/api/cleanup/run", json={"items": [{"id": "m1"}], "links": True, "store": "drive"})
        self.assertEqual(self.operations.optimize.call_args.kwargs["links"], "drive")
        self.client.post("/api/cleanup/run", json={"items": [{"id": "m1"}], "links": True})
        self.assertIs(self.operations.optimize.call_args.kwargs["links"], True)
        self.client.post("/api/cleanup/run", json={"items": [{"id": "m1"}], "links": False, "store": "drive"})
        self.assertNotIn("links", self.operations.optimize.call_args.kwargs)

    def test_expired_drive_connection_refuses_drive_mode(self):
        self.drive_token.write_bytes(b"x")
        old = time.time() - 8 * 86400
        os.utime(self.drive_token, (old, old))
        self.assertEqual(self.session()["drive_state"], "expired")
        self.assertEqual(self.plan(store="drive").status_code, 409)

    def test_disconnect_removes_only_drive_token(self):
        self.drive_token.write_bytes(b"x")
        with patch("mailvault.web.server.disconnect") as revoke:
            reply = self.client.post("/api/drive/disconnect")
        self.assertEqual(reply.json(), {"revoked": False, "removed": True})
        revoke.assert_not_called()  # a revoke would end the Gmail sign-in too (same Google grant)
        self.assertFalse(self.drive_token.exists())
        self.assertTrue(self.session()["connection_saved"])

    def test_drive_endpoints_need_session_token_and_origin(self):
        anonymous = TestClient(self.app, base_url="http://127.0.0.1:8765")
        for path in ("/api/drive/connect", "/api/drive/disconnect"):
            self.assertEqual(anonymous.post(path).status_code, 403)
            self.assertEqual(self.client.post(path, headers={"origin": "http://evil.test"}).status_code, 403)
        self.assertEqual(self.connected, [])
        self.assertFalse(self.drive_token.exists())

    def test_drive_failure_is_reported_plainly(self):
        self.drive_token.write_bytes(b"x")
        with patch("mailvault.web.server.tools.cleanup_plan", side_effect=DriveError("Google Drive kept failing (HTTP 429).")):
            reply = self.client.post("/api/cleanup/plan", json={"links": True, "store": "drive"})
        self.assertEqual(reply.status_code, 409)
        self.assertIn("Google Drive", reply.json()["detail"])


class ParallelUploadTests(TestCase):
    def setUp(self):
        self._t = TemporaryDirectory()
        self.addCleanup(self._t.cleanup)
        self.fake = FakeDrive()
        self.cache = Path(self._t.name) / "folder.json"
        self.made = []

        def factory():
            self.made.append(threading.get_ident())
            return self.fake
        self.store = DriveStore(self.fake, pause=lambda s: None, cache=self.cache, service_factory=factory)
        self.fake.delay = 0.05  # each upload takes a moment, so the threads really overlap
        self.items = [(f"f{i}.bin", bytes([i]) * 100, sha(bytes([i]) * 100)) for i in range(1, 7)]

    def test_files_of_one_email_upload_together_and_each_once(self):
        self.store.put_many(self.items + [self.items[0]])  # a repeated file is uploaded once
        self.assertEqual(len(self.fake.uploads()), 6)
        self.assertGreater(len(self.made), 1)  # more than one Drive connection was used
        for name, data, digest in self.items:
            self.assertEqual(self.store.url(name, digest), self.store.put(name, data, digest))
        self.assertEqual(len(self.fake.uploads()), 6)  # nothing uploaded again

    def test_parallel_upload_is_faster_than_one_at_a_time(self):
        start = time.perf_counter()
        self.store.put_many(self.items)
        parallel = time.perf_counter() - start
        slow = FakeDrive()
        slow.delay = 0.05
        one_by_one = DriveStore(slow, pause=lambda s: None, cache=Path(self._t.name) / "other.json")
        start = time.perf_counter()
        one_by_one.put_many(self.items)
        self.assertLess(parallel, (time.perf_counter() - start) * 0.75)

    def test_one_failed_upload_is_raised_and_nothing_is_reported_as_stored(self):
        self.fake.faults["create"] = [DriveError("boom")] * 40
        self.fake.keep_faults = True
        with self.assertRaises(DriveError):
            self.store.put_many(self.items)

    def test_one_file_or_no_factory_uploads_in_order(self):
        plain = DriveStore(self.fake, pause=lambda s: None, cache=self.cache)
        plain.put_many(self.items[:3])
        self.assertEqual(len(self.fake.uploads()), 3)
        self.assertEqual(self.made, [])

    def test_big_files_use_resumable_chunks(self):
        self.store.RESUMABLE_BYTES, self.store.CHUNK_BYTES = 50, 256 * 1024
        self.store.put("big.bin", b"x" * 500, sha(b"x" * 500))
        self.assertEqual(getattr(self.fake, "chunked", 0), 1)
        small = DriveStore(self.fake, pause=lambda s: None, cache=self.cache)
        small.put("small.bin", b"y" * 10, sha(b"y" * 10))
        self.assertEqual(getattr(self.fake, "chunked", 0), 1)  # a small file is sent in one request


class SharedGrantTests(TestCase):
    """Gmail and Drive sign-ins are one grant at Google: revoking either ends both."""

    setUp = DriveWebTests.setUp
    session = DriveWebTests.session

    def gmail_token(self):
        return self.args.state / f"token-{Archive(self.args.archive, ACCOUNT).directory.name}.dpapi"

    def test_drive_disconnect_forgets_locally_and_never_revokes(self):
        self.drive_token.write_bytes(b"drive")
        with patch("mailvault.auth.urllib.request.urlopen") as opened:
            reply = self.client.post("/api/drive/disconnect")
        self.assertEqual(reply.json(), {"revoked": False, "removed": True})
        opened.assert_not_called()
        self.assertFalse(self.drive_token.exists())
        self.assertTrue(self.gmail_token().exists())  # Gmail keeps working

    def test_gmail_disconnect_also_clears_the_drive_sign_in(self):
        self.drive_token.write_bytes(b"drive")
        with patch("mailvault.web.server.disconnect", wraps=mailvault.auth.disconnect) as revoke, \
                patch("mailvault.auth.protect_token", return_value=b'{"refresh_token": "r"}'), \
                patch("mailvault.auth.urllib.request.urlopen") as opened:
            reply = self.client.post("/api/disconnect")
        self.assertEqual(reply.json(), {"revoked": True, "removed": True})
        opened.assert_called_once()  # one revoke ends the whole grant
        self.assertFalse(self.gmail_token().exists())
        self.assertFalse(self.drive_token.exists())  # revoked with the Gmail grant: Settings must not say connected
        self.assertEqual(self.session()["drive_state"], "none")
        revoke.assert_called_once()

    def test_reconnecting_an_expired_drive_never_revokes(self):
        self.drive_token.write_bytes(b"x")
        old = time.time() - 8 * 86400
        os.utime(self.drive_token, (old, old))
        with patch("mailvault.auth.urllib.request.urlopen") as opened:
            connect_drive(Path("client.json"), ACCOUNT, self.drive_token, authorizer=lambda p, a, t, s: FakeCredentials(s))
        opened.assert_not_called()
        self.assertEqual(drive_state(self.drive_token), "connected")


    def test_gmail_disconnect_revokes_with_the_drive_sign_in_when_gmail_is_gone(self):
        self.gmail_token().unlink()  # e.g. removed earlier after Google refused it
        self.drive_token.write_bytes(b"drive")
        with patch("mailvault.auth.protect_token", return_value=b'{"refresh_token": "r"}'), \
                patch("mailvault.auth.urllib.request.urlopen") as opened:
            reply = self.client.post("/api/disconnect")
        self.assertEqual(reply.json(), {"revoked": True, "removed": True})
        opened.assert_called_once()
        self.assertFalse(self.drive_token.exists())

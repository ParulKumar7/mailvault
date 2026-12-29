from email.message import EmailMessage
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from mailvault.storage.archive import Archive
from mailvault.web.server import create_app


ACCOUNT = "a@example.test"


def mail():
    message = EmailMessage()
    message["Subject"] = "Photos"
    message.set_content("hello")
    message.add_attachment(b"z" * 500, maintype="application", subtype="octet-stream", filename="p.bin")
    return message.as_bytes()


class WebToolTests(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        root = Path(self.directory.name)
        self.args = SimpleNamespace(account=ACCOUNT, state=root / "state", archive=root / "archive", port=8765)
        self.args.state.mkdir()
        Archive(self.args.archive, ACCOUNT).backup(mail(), {"id": "m1"})
        (self.args.state / f"token-{Archive(self.args.archive, ACCOUNT).directory.name}.dpapi").write_bytes(b"x")
        self.operations = MagicMock()
        app = create_app(self.args, connector=lambda *a: self.operations)
        self.client = TestClient(app, base_url="http://127.0.0.1:8765")
        token = self.client.get("/api/session").json()["token"]
        self.client.headers["x-mailvault-session"] = token

    def tearDown(self):
        self.directory.cleanup()

    def test_requires_session_token(self):
        anonymous = TestClient(create_app(self.args, connector=lambda *a: self.operations),
                               base_url="http://127.0.0.1:8765")
        self.assertEqual(anonymous.get("/api/tools/verify-all").status_code, 403)

    def test_verify_all_and_duplicates(self):
        self.assertEqual(self.client.get("/api/tools/verify-all").json()["ok"], 1)
        self.assertEqual(self.client.get("/api/tools/duplicates").json(), [])

    def test_bundle_export_verify_import(self):
        folder = str(Path(self.directory.name) / "bundle")
        self.assertEqual(self.client.post("/api/tools/bundle/export", json={"directory": folder}).status_code, 200)
        self.assertTrue(self.client.post("/api/tools/bundle/verify", json={"directory": folder}).json()["ok"])
        again = self.client.post("/api/tools/bundle/export", json={"directory": folder})
        self.assertEqual(again.status_code, 409)  # destination must be empty
        done = self.client.post("/api/tools/bundle/import", json={"directory": folder}).json()
        self.assertEqual(done["copied"], 0)
        self.assertGreaterEqual(done["already_present"], 1)

    def test_batch_apply_only_runs_planned_ids(self):
        self.operations.messages.list.return_value.execute.return_value = {"messages": [{"id": "m1"}]}
        self.operations.optimize.side_effect = lambda mid, **kw: (
            {"message_id": mid, "estimated_bytes_saved": 400} if not kw.get("apply")
            else {"id": "op1", "state": "complete"})
        plan = self.client.post("/api/tools/batch", json={"query": "has:attachment"}).json()
        self.assertEqual(plan["estimated_bytes_saved"], 400)
        applied = self.client.post("/api/tools/batch", json={
            "query": "has:attachment", "apply": True, "ids": ["m1", "not-in-plan"]}).json()
        self.assertEqual([item["id"] for item in applied["results"]], ["m1"])

    def test_invalid_thread_id_is_rejected(self):
        response = self.client.post("/api/tools/thread", json={"thread_id": "../x"})
        self.assertEqual(response.status_code, 422)

    def test_schedule_command_is_not_installed_just_returned(self):
        response = self.client.get("/api/tools/schedule-command", params={"report_dir": "C:\\Reports"})
        self.assertIn("schtasks /Create", response.json()["command"])

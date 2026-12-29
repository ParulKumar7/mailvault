import json
from email.message import EmailMessage
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock

from googleapiclient.errors import HttpError
from httplib2 import Response

from mailvault import tools
from mailvault.gmail.mime import strip_attachments
from mailvault.gmail.operations import with_backoff
from mailvault.storage.archive import Archive


def mail(html_only=False):
    message = EmailMessage()
    if html_only:
        message.set_content("<p>hi</p>", subtype="html")
    else:
        message.set_content("hi")
    message.add_attachment(b"a" * 100, maintype="application", subtype="octet-stream", filename="x   y.bin")
    return message.as_bytes()


class RegressionTests(TestCase):
    def archive_with_bundle(self, root):
        archive = Archive(root / "src", "a@example.test")
        archive.backup(mail(), {"id": "m1"})
        tools.export_bundle(archive, root, root / "bundle")
        return archive

    def test_import_never_overwrites_a_different_local_original(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            self.archive_with_bundle(root)
            target = Archive(root / "new", "a@example.test")
            target.backup(mail(), {"id": "m1"})
            (target.path("m1") / "original.eml").write_bytes(b"local")
            with self.assertRaises(ValueError):
                tools.restore_bundle(root / "bundle", root / "new", root / "state")
            self.assertEqual((target.path("m1") / "original.eml").read_bytes(), b"local")

    def test_manifest_path_traversal_and_missing_file_are_failures(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            self.archive_with_bundle(root)
            manifest_path = root / "bundle" / "bundle-manifest.json"
            manifest = json.loads(manifest_path.read_text())
            manifest["files"]["../outside.txt"] = "0" * 64
            manifest["files"]["archive/missing/original.eml"] = "0" * 64
            manifest_path.write_text(json.dumps(manifest))
            result = tools.verify_bundle(root / "bundle")
            self.assertFalse(result["ok"])
            self.assertEqual(set(result["failed"]), {"../outside.txt", "archive/missing/original.eml"})

    def test_batch_reports_unattempted_ids(self):
        operations = MagicMock()
        operations.optimize.side_effect = [{"id": "o1", "state": "complete"}, RuntimeError("boom")]
        results = tools.batch_apply(operations, ["a", "b", "c"])
        self.assertEqual([item.get("state") for item in results], ["complete", None, "not attempted"])

    def test_note_requires_plain_body_and_flattens_filename(self):
        with self.assertRaises(ValueError):
            strip_attachments(mail(html_only=True), note=True)
        text = strip_attachments(mail(), note=True).decode("utf-8", "replace")
        self.assertIn("- x y.bin", text)

    def test_backoff_retries_rate_limit_403(self):
        request = MagicMock()
        request.execute.side_effect = [
            HttpError(Response({"status": 403, "content-type": "application/json"}), b'{"error":{"errors":[{"reason":"rateLimitExceeded"}]}}'),
            {"ok": 1}]
        self.assertEqual(with_backoff(request, pause=lambda _: None), {"ok": 1})

    def test_schedule_command_quotes_paths(self):
        command = tools.schedule_command("C:\\Py thon\\python.exe", "a&b@example.test",
                                         "C:\\Reports\\", "C:\\State")
        self.assertIn('\\"a&b@example.test\\"', command)
        self.assertTrue(command.endswith('"'))

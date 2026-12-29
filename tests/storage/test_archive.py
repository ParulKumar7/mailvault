from email.message import EmailMessage
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock

from googleapiclient.errors import HttpError
from httplib2 import Response

from mailvault import tools
from mailvault.gmail.mime import strip_attachments
from mailvault.gmail.operations import parse, with_backoff
from mailvault.storage.archive import Archive


def sample(sizes=(10, 5000), same=False):
    message = EmailMessage()
    message["Subject"] = "Holiday photos"
    message.set_content("Hello.")
    for index, size in enumerate(sizes):
        message.add_attachment(b"x" * size if same else bytes([index + 1]) * size,
                               maintype="application", subtype="octet-stream",
                               filename=f"f{index}.bin")
    return message.as_bytes()


class MimeOptionTests(TestCase):
    def test_min_bytes_keeps_small_attachments(self):
        stripped = parse(strip_attachments(sample(), min_bytes=100))
        names = [part.get_filename() for part in stripped.walk() if part.get_filename()]
        self.assertEqual(names, ["f0.bin"])

    def test_note_lists_removed_file_and_hash(self):
        stripped = parse(strip_attachments(sample((5000,)), note=True))
        text = stripped.get_body(preferencelist=("plain",)).get_content()
        self.assertIn("f0.bin", text)
        self.assertIn("SHA-256", text)

    def test_note_is_deterministic(self):
        raw = sample()
        self.assertEqual(strip_attachments(raw, note=True), strip_attachments(raw, note=True))


class BackoffTests(TestCase):
    def test_retries_transient_then_succeeds(self):
        request = MagicMock()
        request.execute.side_effect = [HttpError(Response({"status": 503}), b""), {"ok": 1}]
        delays = []
        self.assertEqual(with_backoff(request, pause=delays.append), {"ok": 1})
        self.assertEqual(len(delays), 1)
        self.assertTrue(0.5 <= delays[0] <= 1)  # 1s base with jitter

    def test_does_not_retry_client_error(self):
        request = MagicMock()
        request.execute.side_effect = HttpError(Response({"status": 404}), b"")
        with self.assertRaises(HttpError):
            with_backoff(request, pause=lambda _: None)
        self.assertEqual(request.execute.call_count, 1)


class ArchiveToolTests(TestCase):
    def make(self, directory, messages):
        archive = Archive(Path(directory), "a@example.test")
        for index, raw in enumerate(messages):
            archive.backup(raw, {"id": f"m{index}"})
        return archive

    def test_verify_all_detects_tampering(self):
        with TemporaryDirectory() as directory:
            archive = self.make(directory, [sample(), sample((7,))])
            self.assertEqual(tools.verify_all(archive)["ok"], 2)
            (archive.path("m0") / "original.eml").write_bytes(b"tampered")
            report = tools.verify_all(archive)
            self.assertEqual([item["id"] for item in report["failed"]], ["m0"])

    def test_duplicates_report_wasted_bytes(self):
        with TemporaryDirectory() as directory:
            archive = self.make(directory, [sample((5000,), same=True), sample((5000,), same=True)])
            groups = tools.find_duplicates(archive)
            self.assertEqual(groups[0]["copies"], 2)
            self.assertEqual(groups[0]["wasted_bytes"], 5000)

    def test_bundle_round_trip(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            archive = self.make(root / "src", [sample()])
            tools.export_bundle(archive, root, root / "bundle")
            self.assertTrue(tools.verify_bundle(root / "bundle")["ok"])
            tools.restore_bundle(root / "bundle", root / "new", root)
            self.assertEqual(tools.verify_all(Archive(root / "new", "a@example.test"))["ok"], 1)
            (next((root / "bundle" / "archive").rglob("original.eml"))).write_bytes(b"bad")
            self.assertFalse(tools.verify_bundle(root / "bundle")["ok"])

    def test_bundle_refuses_non_empty_destination(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            archive = self.make(root / "src", [sample()])
            (root / "out").mkdir()
            (root / "out" / "keep.txt").write_text("x")
            with self.assertRaises(ValueError):
                tools.export_bundle(archive, root, root / "out")

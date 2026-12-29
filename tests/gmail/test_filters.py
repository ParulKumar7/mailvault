from email.message import EmailMessage
from unittest import TestCase

from mailvault.gmail.mime import categorize, strip_attachments


def mail():
    m = EmailMessage()
    m["Subject"] = "hi"
    m.set_content("body")
    m.add_attachment(b"%PDF" * 100, maintype="application", subtype="pdf", filename="a.pdf")
    m.add_attachment(b"\x89PNG" * 500, maintype="image", subtype="png", filename="b.png")
    m.add_attachment(b"zz" * 10, maintype="application", subtype="octet-stream", filename="c.bin")
    return m.as_bytes()


class CategoryTests(TestCase):
    def test_categorize(self):
        self.assertEqual(categorize("image/png", "x.png"), "images")
        self.assertEqual(categorize("application/octet-stream", "Report.PDF"), "documents")
        self.assertEqual(categorize("application/octet-stream", "d.XLSX"), "spreadsheets")
        self.assertEqual(categorize("application/zip", "d.zip"), "archives")
        self.assertEqual(categorize("video/mp4", None), "video")
        self.assertEqual(categorize("application/x-foo", "noext"), "other")
        self.assertEqual(categorize("application/x-foo", "trailingdot."), "other")

    def test_kinds_limits_removal_and_reports(self):
        report = []
        out = strip_attachments(mail(), kinds=["images"], report=report)
        self.assertEqual(report, [("images", 2000)])
        self.assertIn(b"a.pdf", out)
        self.assertNotIn(b"b.png", out)

    def test_empty_kinds_removes_nothing_none_removes_all(self):
        raw = mail()
        self.assertEqual(strip_attachments(raw, kinds=[]), raw)
        out = strip_attachments(raw, kinds=None)
        for name in (b"a.pdf", b"b.png", b"c.bin"):
            self.assertNotIn(name, out)

    def test_kinds_combines_with_min_bytes(self):
        out = strip_attachments(mail(), kinds=["images", "documents"], min_bytes=1000)
        self.assertIn(b"a.pdf", out)
        self.assertNotIn(b"b.png", out)


class MixedMessageTests(TestCase):
    def test_extension_edge_cases(self):
        self.assertEqual(categorize("application/octet-stream", "photo.JPG"), "images")
        self.assertEqual(categorize("application/octet-stream", "a.webp"), "images")
        self.assertEqual(categorize("application/octet-stream", "clip.MOV"), "video")
        self.assertEqual(categorize("application/octet-stream", "song.mp3"), "audio")
        self.assertEqual(categorize("application/octet-stream", "x.tar.gz"), "archives")
        self.assertEqual(categorize("application/octet-stream", "a.pdf "), "documents")
        self.assertEqual(categorize("application/pdf", None), "documents")
        self.assertEqual(categorize("application/zip", None), "archives")
        self.assertEqual(categorize("application/octet-stream", "report.pdf.exe"), "other")

    def test_kinds_string_or_unknown_is_rejected(self):
        with self.assertRaises(ValueError):
            strip_attachments(mail(), kinds="images")
        with self.assertRaises(ValueError):
            strip_attachments(mail(), kinds=["exe"])

    def test_negative_or_text_age_cannot_alter_query(self):
        from unittest.mock import MagicMock
        from mailvault import tools
        for bad in (-5, "1 OR in:trash"):
            ops = MagicMock()
            with self.assertRaises(ValueError):
                tools.cleanup_plan(ops, older_than_days=bad)
            ops.messages.list.assert_not_called()

    def test_run_never_removes_more_than_planned(self):
        from unittest.mock import MagicMock
        from mailvault import tools
        ops = MagicMock()
        ops.optimize.side_effect = lambda mid, selected=None, *, apply=False, **kw: (
            {"estimated_bytes_saved": 5000} if not apply else {"id": "op", "state": "complete"})
        results = tools.batch_apply(ops, ["a"], 0, False, None, None, {"a": 2000})
        self.assertIn("error", results[0])
        self.assertFalse(any(c.kwargs.get("apply") for c in ops.optimize.call_args_list))
        results = tools.batch_apply(ops, ["a"], 0, False, None, None, {"a": 5000})
        self.assertEqual(results[0]["state"], "complete")

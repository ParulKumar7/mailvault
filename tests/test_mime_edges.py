from email.message import EmailMessage
from unittest import TestCase

from mailvault.gmail.mime import strip_attachments
from mailvault.gmail.operations import parse


def names(raw):
    return [part.get_filename() for part in parse(raw).walk() if part.get_filename()]


class MimeEdgeTests(TestCase):
    def test_inline_cid_image_is_kept(self):
        message = EmailMessage()
        message.set_content("plain")
        message.add_alternative('<img src="cid:logo">', subtype="html")
        message.get_payload()[1].add_related(b"png", "image", "png", cid="<logo>", filename="logo.png")
        message.add_attachment(b"y" * 1000, maintype="application", subtype="pdf", filename="a.pdf")
        stripped = strip_attachments(message.as_bytes())
        self.assertEqual(names(stripped), ["logo.png"])

    def test_encoded_unicode_filename(self):
        message = EmailMessage()
        message.set_content("plain")
        message.add_attachment(b"z" * 50, maintype="application", subtype="octet-stream",
                               filename="रिपोर्ट é.bin")
        self.assertEqual(names(message.as_bytes()), ["रिपोर्ट é.bin"])
        self.assertEqual(names(strip_attachments(message.as_bytes())), [])

    def test_message_without_attachments_is_unchanged(self):
        message = EmailMessage()
        message.set_content("plain")
        raw = message.as_bytes()
        self.assertEqual(strip_attachments(raw), raw)

    def test_signed_mail_is_refused(self):
        message = EmailMessage()
        message.set_content("body")
        message.add_attachment(b"sig", maintype="application", subtype="pkcs7-signature", filename="s.p7s")
        message.replace_header("Content-Type", 'multipart/signed; protocol="application/pkcs7-signature"; micalg=sha-256')
        with self.assertRaisesRegex(ValueError, "signed"):
            strip_attachments(message.as_bytes())

    def test_nested_forwarded_message_attachment_is_a_single_part(self):
        inner = EmailMessage()
        inner.set_content("inner")
        inner.add_attachment(b"q" * 40, maintype="application", subtype="octet-stream", filename="inner.bin")
        outer = EmailMessage()
        outer.set_content("outer")
        outer.add_attachment(inner)
        outer.add_attachment(b"w" * 40, maintype="application", subtype="octet-stream", filename="outer.bin")
        self.assertIn("outer.bin", names(outer.as_bytes()))
        self.assertNotIn("outer.bin", names(strip_attachments(outer.as_bytes())))


class GmailContentIdTests(TestCase):
    """Gmail adds a Content-ID to ordinary attachments; only cid-referenced parts are inline."""

    def build(self, html):
        message = EmailMessage()
        message.set_content("plain")
        message.add_alternative(html, subtype="html")
        message.add_attachment(b"d" * 200, maintype="text", subtype="plain",
                               filename="New Text Document.txt", disposition="attachment", cid="<f_mxeg6ni80>")
        return message.as_bytes()

    def test_unreferenced_content_id_attachment_is_removed(self):
        raw = self.build("<div dir='ltr'>hello</div>")
        self.assertEqual(names(strip_attachments(raw)), [])

    def test_attachment_referenced_by_the_body_is_kept(self):
        raw = self.build('<img src="cid:f_mxeg6ni80">')
        self.assertEqual(names(strip_attachments(raw)), ["New Text Document.txt"])

    def test_scan_marks_gmail_style_attachment_eligible(self):
        import base64
        from mailvault.gmail.scan import attachment_rows

        def b64(text):
            return base64.urlsafe_b64encode(text.encode()).decode()
        payload = {"mimeType": "multipart/mixed", "parts": [
            {"mimeType": "text/html", "body": {"data": b64("<p>hi</p>")}},
            {"mimeType": "text/plain", "filename": "a.txt", "body": {"size": 5},
             "headers": [{"name": "Content-Disposition", "value": "attachment; filename=a.txt"},
                         {"name": "Content-ID", "value": "<f_1>"}]}]}
        self.assertTrue(list(attachment_rows(payload))[0]["eligible"])
        payload["parts"][0]["body"]["data"] = b64('<img src="cid:f_1">')
        self.assertFalse(list(attachment_rows(payload))[0]["eligible"])

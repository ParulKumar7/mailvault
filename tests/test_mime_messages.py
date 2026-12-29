"""Unusual MIME messages: charset safety, min_bytes on forwards, footer position, cid scope,
raw-binary parts, attachment-only mail, nested empty containers."""
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from unittest import TestCase

from mailvault.gmail.mime import categorize, referenced_cids, strip_attachments


def build(*, charset="utf-8", body=b"caf\xc3\xa9 au lait", extra=()):
    head = (b"From: a@x.test\r\nTo: b@x.test\r\nSubject: s\r\nMIME-Version: 1.0\r\n"
            b'Content-Type: multipart/mixed; boundary="B"\r\n\r\n')
    text = (b"--B\r\nContent-Type: text/plain; charset=" + charset.encode() + b"\r\n"
            b"Content-Transfer-Encoding: 8bit\r\n\r\n" + body + b"\r\n")
    att = (b'--B\r\nContent-Type: application/pdf; name="a.pdf"\r\nContent-Disposition: attachment; filename="a.pdf"\r\n'
           b"Content-Transfer-Encoding: base64\r\n\r\nSGVsbG8=\r\n")
    return head + text + b"".join(extra) + att + b"--B--\r\n"


def parse(raw):
    return BytesParser(policy=policy.SMTPUTF8).parsebytes(raw)


class CharsetSafety(TestCase):
    def test_mislabelled_charset_is_refused_not_corrupted_with_a_note(self):
        raw = build(body=b"caf\xe9 au lait")  # says utf-8, is latin-1
        self.assertIn(b"caf\xe9", strip_attachments(raw))  # no note: bytes untouched
        with self.assertRaises(ValueError):
            strip_attachments(raw, note=True)
        with self.assertRaises(ValueError):
            strip_attachments(raw, links=lambda n, d: "https://x.test/" + d[:4])

    def test_unknown_charset_is_a_value_error(self):
        raw = build(charset="x-unknown")
        for kw in ({"note": True}, {"links": lambda n, d: "https://x.test/1"}):
            with self.assertRaises(ValueError):
                strip_attachments(raw, **kw)

    def test_good_body_still_gets_its_note(self):
        out = parse(strip_attachments(build(), note=True)).get_body(("plain",)).get_content()
        self.assertIn("café au lait", out)
        self.assertIn("a.pdf", out)


class HtmlFooterPosition(TestCase):
    def test_dotted_capital_i_does_not_shift_the_closing_body_tag(self):
        html = "<html><body><p>İİİ text</p></body></html>"
        m = EmailMessage()
        m["From"], m["To"], m["Subject"] = "a@x.test", "b@x.test", "s"
        m.set_content(html, subtype="html")
        m.add_attachment(b"data", maintype="application", subtype="pdf", filename="a.pdf")
        out = strip_attachments(m.as_bytes(), links=lambda n, d: "https://x.test/" + d[:4])
        text = parse(out).get_body(("html",)).get_content()
        self.assertIn("</body></html>", text)
        self.assertNotIn("</body<", text)


class ForwardedMailAndMinBytes(TestCase):
    def mail(self):
        inner = EmailMessage()
        inner["Subject"] = "inner"
        inner.set_content("x" * 3000)
        m = EmailMessage()
        m["From"], m["To"], m["Subject"] = "a@x.test", "b@x.test", "fwd"
        m.set_content("see attached")
        m.add_attachment(inner, filename="fwd.eml")
        return m.as_bytes()

    def test_min_bytes_uses_the_real_size_of_a_forwarded_mail(self):
        raw = self.mail()
        report = []
        strip_attachments(raw, report=report)
        size = report[0][1]
        self.assertGreater(size, 3000)
        self.assertEqual(strip_attachments(raw, min_bytes=size + 1), raw)  # too small: kept
        self.assertNotEqual(strip_attachments(raw, min_bytes=size), raw)  # big enough: removed

    def test_forward_with_its_own_transfer_encoding_is_kept(self):
        raw = self.mail().replace(b"Content-Type: message/rfc822", b"Content-Type: message/rfc822\r\nContent-Transfer-Encoding: base64", 1)
        self.assertEqual(strip_attachments(raw), raw)


class CidScope(TestCase):
    def test_cid_mentioned_only_inside_an_attachment_does_not_protect_anything(self):
        m = EmailMessage()
        m["From"], m["To"], m["Subject"] = "a@x.test", "b@x.test", "s"
        m.set_content("hello")
        m.add_attachment('<img src="cid:logo@x">', subtype="html", filename="page.html")
        m.add_attachment(b"PNGDATA", maintype="image", subtype="png", filename="logo.png", cid="<logo@x>")
        raw = m.as_bytes()
        self.assertEqual(referenced_cids(parse(raw)), set())
        once = strip_attachments(raw)
        self.assertEqual(strip_attachments(once), once)  # a second run is a no-op


class RawBinaryParts(TestCase):
    def test_kept_binary_part_with_line_breaks_is_never_rewritten(self):
        payload = b"A\nB\r\nC\rD"
        raw = (b"From: a@x.test\r\nSubject: s\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=B\r\n\r\n"
               b"--B\r\nContent-Type: text/plain\r\n\r\nhi\r\n"
               b"--B\r\nContent-Type: image/png\r\nContent-Transfer-Encoding: binary\r\nContent-Disposition: inline\r\n\r\n" + payload + b"\r\n"
               b'--B\r\nContent-Type: application/pdf\r\nContent-Disposition: attachment; filename="a.pdf"\r\nContent-Transfer-Encoding: base64\r\n\r\nSGVsbG8=\r\n--B--\r\n')
        try:
            out = strip_attachments(raw, kinds=["documents"])
        except ValueError:
            return  # refusing is acceptable
        kept = [p.get_payload(decode=True) for p in parse(out).walk() if p.get_content_type() == "image/png"]
        self.assertEqual(kept, [payload])


class EmptyContainers(TestCase):
    def test_attachment_only_mail_keeps_an_empty_body_and_can_take_a_note(self):
        m = EmailMessage()
        m["From"], m["To"], m["Subject"] = "a@x.test", "b@x.test", "photo"
        m.set_content("")
        m.clear_content()
        m.add_attachment(b"PNGDATA" * 10, maintype="image", subtype="png", filename="p.png")
        raw = m.as_bytes()
        out = strip_attachments(raw)
        names = [p.get_filename() for p in parse(out).walk() if p.get_filename()]
        self.assertEqual(names, [])
        noted = parse(strip_attachments(raw, note=True)).get_body(("plain",)).get_content()
        self.assertIn("p.png", noted)

    def test_nested_container_that_loses_everything_is_dropped(self):
        raw = (b"From: a@x.test\r\nSubject: s\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=O\r\n\r\n"
               b"--O\r\nContent-Type: text/plain\r\n\r\nbody\r\n"
               b"--O\r\nContent-Type: multipart/mixed; boundary=I\r\n\r\n"
               b'--I\r\nContent-Type: application/pdf\r\nContent-Disposition: attachment; filename="a.pdf"\r\nContent-Transfer-Encoding: base64\r\n\r\nSGVsbG8=\r\n'
               b'--I\r\nContent-Type: application/pdf\r\nContent-Disposition: attachment; filename="b.pdf"\r\nContent-Transfer-Encoding: base64\r\n\r\nSGVsbG8=\r\n--I--\r\n--O--\r\n')
        out = parse(strip_attachments(raw))
        self.assertEqual([p.get_content_type() for p in out.walk()], ["multipart/mixed", "text/plain"])


class CategoryCase(TestCase):
    def test_mime_type_case_does_not_matter(self):
        self.assertEqual(categorize("Image/PNG", None), "images")
        self.assertEqual(categorize("VIDEO/MP4", None), "video")


class NoDispositionAttachments(TestCase):
    RAW = (b"From: a@x.test\r\nSubject: s\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=B\r\n\r\n"
           b"--B\r\nContent-Type: text/plain\r\n\r\nhi\r\n"
           b'--B\r\nContent-Type: application/pdf; name="legacy.pdf"\r\nContent-Transfer-Encoding: base64\r\n\r\nSGVsbG8=\r\n'
           b'--B\r\nContent-Type: image/png; name="logo.png"\r\nContent-Disposition: inline\r\nContent-Transfer-Encoding: base64\r\n\r\nSGVsbG8=\r\n--B--\r\n')

    def test_named_file_without_disposition_is_removed_but_named_inline_is_kept(self):
        out = parse(strip_attachments(self.RAW))
        self.assertEqual([p.get_filename() for p in out.walk() if p.get_filename()], ["logo.png"])

    def test_listing_and_stripping_agree(self):
        from mailvault.gmail.scan import attachment_rows
        part = {"mimeType": "multipart/mixed", "parts": [
            {"mimeType": "text/plain", "filename": "", "headers": [], "body": {"size": 2}},
            {"mimeType": "application/pdf", "filename": "legacy.pdf", "headers": [], "body": {"size": 5, "attachmentId": "a"}},
            {"mimeType": "image/png", "filename": "logo.png", "headers": [{"name": "Content-Disposition", "value": "inline"}],
             "body": {"size": 5, "attachmentId": "b"}}]}
        rows = {row["name"]: row["eligible"] for row in attachment_rows(part)}
        self.assertEqual(rows, {"legacy.pdf": True, "logo.png": False})

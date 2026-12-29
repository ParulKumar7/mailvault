"""Attachment listing and thumbnails."""

import io
import json
import sys
from base64 import urlsafe_b64encode
from unittest import TestCase, skipUnless
from unittest.mock import MagicMock, patch

from googleapiclient.errors import HttpError

from mailvault.gmail import attachments as browser
from mailvault.gmail.rules import normalize_rules
from tests.fakes import http


class Exec:
    def __init__(self, fn):
        self.fn = fn

    def execute(self, num_retries=0):
        return self.fn()


class FakeMessages:
    def __init__(self, messages, page=100):
        self.items, self.page, self.listed, self.gets = messages, page, [], 0

    def list(self, userId, q, includeSpamTrash=False, maxResults=100, pageToken=None):
        start = int(pageToken or 0)
        self.listed.append(pageToken)

        def go():
            chunk = list(self.items)[start:start + self.page]
            out = {"messages": [{"id": key} for key in chunk]}
            if start + self.page < len(self.items):
                out["nextPageToken"] = str(start + self.page)
            return out
        return Exec(go)

    def get(self, userId, id, format="full"):
        self.gets += 1

        def go():
            value = self.items[id]
            if isinstance(value, Exception):
                raise value
            return value
        return Exec(go)


def attachment(name="a.pdf", size=1000, mime="application/pdf", **extra):
    return {"mimeType": mime, "filename": name, "headers": [{"name": "Content-Disposition", "value": "attachment"}],
            "body": {"size": size, "attachmentId": "A1"}, **extra}


def gmsg(key, *attachments, labels=("INBOX",)):
    return {"id": key, "threadId": "t" + key, "labelIds": list(labels), "internalDate": "1000000",
            "payload": {"mimeType": "multipart/mixed", "headers": [{"name": "From", "value": "a@x.test"},
                                                                   {"name": "Subject", "value": "s"}],
                        "parts": [{"mimeType": "text/plain", "body": {"size": 4, "data": "Ym9k"}}, *attachments]}}


PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 200


def with_data(data, mime="image/png", name="p.png"):
    part = attachment(name, len(data), mime)
    part["body"] = {"size": len(data), "data": urlsafe_b64encode(data).decode()}
    return part


class AttachmentListTests(TestCase):
    def rows(self, messages, **kw):
        return browser.list_attachments(FakeMessages(messages), normalize_rules({}), **kw)

    def test_malformed_mime_from_gmail_never_crashes(self):
        odd = {
            "g1": {"id": "g1"},                                                    # no payload at all
            "g2": {"id": "g2", "payload": {}},                                      # empty payload
            "g3": gmsg("g3", {"filename": None, "mimeType": "application/pdf",
                              "headers": [{"name": "Content-Disposition", "value": "attachment"}]}),  # no body, null name
            "g4": gmsg("g4", {"mimeType": "application/zip", "filename": "z.zip", "body": {}}),       # no size
            "g5": gmsg("g5", {"filename": "x", "body": {"size": None}}),            # no mimeType, null size
            "g6": {"id": "g6", "internalDate": "1", "payload": {"mimeType": "multipart/mixed", "parts": "oops"}},
            "g7": gmsg("g7", {"mimeType": "multipart/mixed", "parts": [attachment("deep.pdf")]}),
        }
        for message in ("g6",):
            odd[message]["payload"]["parts"] = []  # Gmail always sends a list; an empty one is the odd case
        result = self.rows(odd, sort="name")
        names = [row["name"] for row in result["attachments"]]
        self.assertEqual(sorted(names), ["", "deep.pdf", "x", "z.zip"])
        self.assertTrue(all(isinstance(row["bytes"], int) for row in result["attachments"]))
        self.assertFalse(any(row["thumb"] for row in result["attachments"]))

    def test_nested_rfc822_is_one_row(self):
        inner = {"mimeType": "message/rfc822", "filename": "fw.eml", "body": {"size": 900, "attachmentId": "B"},
                 "headers": [{"name": "Content-Disposition", "value": "attachment"}],
                 "parts": [{"mimeType": "multipart/mixed", "parts": [attachment("inner.pdf", 500)]}]}
        result = self.rows({"g1": gmsg("g1", inner)})
        self.assertEqual([row["name"] for row in result["attachments"]], ["fw.eml"])
        self.assertEqual(result["attachments"][0]["bytes"], 900)

    def test_large_pages_cover_everything_once(self):
        mails = {f"g{i:04d}": gmsg(f"g{i:04d}", attachment("a.pdf", i + 1)) for i in range(260)}
        seen, cursor, pages = [], None, 0
        while True:
            fake = FakeMessages(mails)
            page = browser.list_attachments(fake, normalize_rules({}), limit=500, cursor=cursor)
            self.assertLessEqual(fake.gets, browser.MAX_MESSAGES_PER_REQUEST)
            self.assertLessEqual(page["count"], 500)
            seen += [row["id"] for row in page["attachments"]]
            pages += 1
            cursor = page["next_cursor"]
            if not cursor:
                break
            self.assertLess(pages, 10)
        self.assertEqual(len(seen), 260)
        self.assertEqual(len(set(seen)), 260)

    def test_tampered_cursors_are_refused_cleanly(self):
        def enc(value):
            return urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
        bad = ["!!!", "abc", enc([1, 2]), enc({"t": None}), enc({"t": None, "i": -1}), enc({"t": None, "i": 10 ** 9}),
               enc({"t": None, "i": True}), enc({"t": None, "i": "1"}), enc({"t": "a b", "i": 0}),
               enc({"t": "x" * 5000, "i": 0}), enc({"t": 5, "i": 0}), enc({"t": ["x"], "i": 0}),
               urlsafe_b64encode(b"\xff\xfe").decode(), "A" * 2999]
        for cursor in bad:
            with self.subTest(cursor=cursor[:30]):
                with self.assertRaises(ValueError) as caught:
                    self.rows({"g1": gmsg("g1", attachment())}, cursor=cursor)
                self.assertIn("cursor", str(caught.exception))
        ok = self.rows({"g1": gmsg("g1", attachment())}, cursor=enc({"t": None, "i": 1000}))  # past the end: empty
        self.assertEqual(ok["attachments"], [])

    def test_message_deleted_mid_listing_is_skipped(self):
        mails = {"g1": gmsg("g1", attachment("one.pdf")), "g2": http(404), "g3": gmsg("g3", attachment("three.pdf"))}
        result = self.rows(mails)
        self.assertEqual(sorted(row["name"] for row in result["attachments"]), ["one.pdf", "three.pdf"])
        with self.assertRaises(HttpError):  # a real failure is still reported
            self.rows({"g1": http(403)})

    def test_name_pattern_label_filters_in_listing(self):
        mails = {"g1": gmsg("g1", attachment("Clip.MOV", 5000), attachment("a.pdf", 5000)),
                 "g2": gmsg("g2", attachment("b.mov", 10))}
        result = self.rows(mails, name_pattern="*.mov", min_bytes=100, types=["video"])
        self.assertEqual([row["name"] for row in result["attachments"]], ["Clip.MOV"])


class ThumbnailTests(TestCase):
    def thumb(self, part, *, mime=None):
        message = gmsg("g1", part)
        messages = FakeMessages({"g1": message})
        gmail = MagicMock()
        return browser.thumbnail(gmail, messages, "g1", "1")

    def test_without_pillow_small_png_served_raw_large_refused(self):
        with patch.dict(sys.modules, {"PIL": None}):
            data, kind = self.thumb(with_data(PNG))
            self.assertEqual((data, kind), (PNG, "image/png"))
            big = PNG + b"\0" * (browser.THUMB_ORIGINAL_CAP + 1)
            self.assertIsNone(self.thumb(with_data(big)))

    def test_svg_html_and_script_never_become_images(self):
        svg = b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>'
        for data, mime, name in [(svg, "image/svg+xml", "x.svg"), (svg, "image/png", "x.png"),
                                 (PNG, "image/svg+xml", "x.svg"), (b"<html><script>1</script>", "image/jpeg", "x.jpg"),
                                 (b"<?xml version='1.0'?><svg/>", "image/gif", "x.gif"), (b"", "image/png", "e.png"),
                                 (PNG, "text/html", "x.png")]:
            with self.subTest(mime=mime, data=data[:12]), patch.dict(sys.modules, {"PIL": None}):
                self.assertIsNone(self.thumb(with_data(data, mime, name)))
        listed = browser.message_rows(gmsg("g1", with_data(svg, "image/svg+xml", "x.svg")), normalize_rules({}))
        self.assertFalse(listed[0]["thumb"])

    def test_pixel_cap_applies_before_any_pixel_is_decoded(self):
        loaded = []

        class Img:
            size = (9000, 9000)  # 81M pixels: above our cap yet below Pillow's own hard error (2x its limit)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def load(self):
                loaded.append(1)
        fake_image = MagicMock()
        fake_image.open.return_value = Img()
        pil = MagicMock(Image=fake_image)
        with patch.dict(sys.modules, {"PIL": pil, "PIL.Image": fake_image}):
            self.assertIsNone(browser.downscale(PNG, "image/png"))
        self.assertEqual(loaded, [])
        self.assertLessEqual(fake_image.MAX_IMAGE_PIXELS, browser.MAX_PIXELS)

    @skipUnless(__import__("importlib").util.find_spec("PIL"), "Pillow not installed")
    def test_real_pillow_bomb_and_normal_image(self):
        from PIL import Image
        buffer = io.BytesIO()
        Image.new("RGB", (6000, 6000), "red").save(buffer, "PNG")  # 36M pixels, tiny file
        self.assertIsNone(browser.downscale(buffer.getvalue(), "image/png"))
        buffer = io.BytesIO()
        Image.new("RGB", (400, 300), "blue").save(buffer, "PNG")
        data, kind = browser.downscale(buffer.getvalue(), "image/png")
        self.assertEqual(kind, "image/png")
        self.assertLessEqual(max(Image.open(io.BytesIO(data)).size), browser.THUMB_SIZE)
        self.assertIsNone(browser.downscale(PNG, "image/png"))  # truncated/corrupt

    def test_deleted_message_or_attachment_is_none(self):
        messages = FakeMessages({"g1": http(404)})
        self.assertIsNone(browser.thumbnail(MagicMock(), messages, "g1", "1"))
        part = attachment("p.png", 100, "image/png")
        gmail = MagicMock()
        gmail.messages.return_value.attachments.return_value.get.return_value.execute.side_effect = http(404)
        self.assertIsNone(browser.thumbnail(gmail, FakeMessages({"g1": gmsg("g1", part)}), "g1", "1"))
        self.assertIsNone(browser.thumbnail(MagicMock(), FakeMessages({"g1": gmsg("g1", part)}), "g1", "9.9"))

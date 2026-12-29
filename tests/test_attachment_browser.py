import base64
import csv
import io
import json
import sys
from email.message import EmailMessage
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from googleapiclient.errors import HttpError

from mailvault.gmail import attachments as browser
from mailvault.storage.archive import Archive
from mailvault.web.server import create_app

ACCOUNT = "a@example.test"
PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
       b"\x00\x00\x00\rIDATx\x9cc\xf8\xff\xff?\x00\x05\xfe\x02\xfe\xa7\x9a\xa0\xa0\x00\x00\x00\x00IEND\xaeB`\x82")


def b64(data):
    return base64.urlsafe_b64encode(data).decode()


def attachment(name, mime, size, *, aid="att1", disposition="attachment", cid=None):
    headers = [{"name": "Content-Disposition", "value": f'{disposition}; filename="{name}"'}]
    if cid:
        headers.append({"name": "Content-ID", "value": f"<{cid}>"})
    return {"mimeType": mime, "filename": name, "headers": headers, "body": {"size": size, "attachmentId": aid}}


def gmail_message(mid, parts, *, subject="Holiday", sender="Ann <ann@example.org>", labels=("INBOX",),
                  date=1700000000000, thread="t1", mime="multipart/mixed", body="hi"):
    text = {"mimeType": "text/plain", "body": {"size": len(body), "data": b64(body.encode())}, "headers": []}
    return {"id": mid, "threadId": thread, "labelIds": list(labels), "internalDate": str(date),
            "payload": {"mimeType": mime, "headers": [{"name": "From", "value": sender},
                                                      {"name": "Subject", "value": subject}],
                        "parts": [text, *parts]}}


class FakeMessages:
    def __init__(self, pages, store):
        self.pages, self.store, self.get_calls, self.list_calls = pages, store, [], []

    def list(self, **kw):
        self.list_calls.append(kw)
        token = kw.get("pageToken")
        refs, nxt = self.pages[token]
        return MagicMock(execute=lambda num_retries=0: {"messages": [{"id": i} for i in refs],
                                                        **({"nextPageToken": nxt} if nxt else {})})

    def get(self, **kw):
        self.get_calls.append(kw)
        assert kw["format"] == "full"
        value = self.store[kw["id"]]
        if isinstance(value, Exception):
            def fail(num_retries=0):
                raise value
            return MagicMock(execute=fail)
        return MagicMock(execute=lambda num_retries=0: value)


def fake_ops(messages, attachments=None):
    attachments = attachments or {}
    ops = MagicMock()
    ops.messages = messages

    def get_attachment(userId, messageId, id):
        value = attachments[(messageId, id)]
        if isinstance(value, Exception):
            def fail(num_retries=0):
                raise value
            return MagicMock(execute=fail)
        return MagicMock(execute=lambda num_retries=0: {"data": b64(value)})
    ops.gmail.messages.return_value.attachments.return_value.get.side_effect = get_attachment
    return ops


def http_error(status):
    return HttpError(MagicMock(status=status, reason="x"), b"{}")


class Base(TestCase):
    ops = None

    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.args = SimpleNamespace(account=ACCOUNT, state=root / "state", archive=root / "archive", port=8765)
        self.args.state.mkdir()
        self.archive = Archive(self.args.archive, ACCOUNT)
        (self.args.state / f"token-{self.archive.directory.name}.dpapi").write_bytes(b"x")
        self.make_client()

    def make_client(self):
        self.app = create_app(self.args, connector=lambda *a: self.ops)
        self.client = TestClient(self.app, base_url="http://127.0.0.1:8765", raise_server_exceptions=False)
        self.client.headers["x-mailvault-session"] = self.client.get("/api/session").json()["token"]


class ListTests(Base):
    def setUp(self):
        super().setUp()
        self.store = {
            "m1": gmail_message("m1", [attachment("big.pdf", "application/pdf", 9000),
                                       attachment("pic.png", "image/png", 300, aid="a2")],
                                date=1700000000000, sender="Zed <z@example.org>"),
            "m2": gmail_message("m2", [attachment("résumé 日本.docx", "application/octet-stream", 5000)],
                                date=1600000000000, sender="Amy <amy@example.org>"),
            "m3": gmail_message("m3", [attachment("t.zip", "application/zip", 70)], labels=("TRASH",)),
        }
        self.messages = FakeMessages({None: (["m1", "m2", "m3"], None)}, self.store)
        self.ops = fake_ops(self.messages)

    def get(self, **params):
        return self.client.get("/api/attachments", params=params)

    def test_flat_rows_shape_totals_and_default_sort(self):
        data = self.get().json()
        self.assertEqual([r["bytes"] for r in data["attachments"]], [9000, 5000, 300, 70])
        row = data["attachments"][0]
        self.assertEqual(set(row), {"id", "message_id", "part", "name", "type", "category", "bytes", "eligible",
                                    "protected_reason", "sender", "subject", "date", "labels", "thread_id",
                                    "thumb"})
        self.assertEqual((row["id"], row["part"], row["category"], row["eligible"]), ("m1:1", "1", "documents", True))
        self.assertEqual(data["totals"]["images"], {"count": 1, "bytes": 300, "eligible_bytes": 300})
        self.assertEqual(data["total_bytes"], 14370)
        self.assertEqual(data["eligible_bytes"], 14300)
        self.assertIsNone(data["next_cursor"])
        unicode_row = [r for r in data["attachments"] if r["message_id"] == "m2"][0]
        self.assertEqual(unicode_row["name"], "résumé 日本.docx")
        self.assertEqual(unicode_row["category"], "documents")
        self.assertFalse(unicode_row["thumb"])
        self.assertTrue([r for r in data["attachments"] if r["name"] == "pic.png"][0]["thumb"])

    def test_trash_message_rows_are_not_eligible(self):
        row = [r for r in self.get().json()["attachments"] if r["message_id"] == "m3"][0]
        self.assertFalse(row["eligible"])
        self.assertIn("Trash", row["protected_reason"])

    def test_sorts_and_filters(self):
        by = lambda **p: [r["name"] for r in self.get(**p).json()["attachments"]]
        self.assertEqual(by(sort="name", direction="asc")[0], "big.pdf")
        self.assertEqual(by(sort="date", direction="asc")[0], "résumé 日本.docx")
        self.assertEqual(by(sort="sender", direction="asc")[0], "résumé 日本.docx")  # Amy
        self.assertEqual(by(sort="type", direction="asc")[0], "résumé 日本.docx")  # application/octet-stream
        self.assertEqual(by(types="images"), ["pic.png"])
        self.assertEqual(sorted(by(types="images,archives")), ["pic.png", "t.zip"])
        self.assertEqual(by(min_bytes=1000), ["big.pdf", "résumé 日本.docx"])
        self.assertEqual(self.get(types="bogus").status_code, 422)
        self.assertEqual(self.get(sort="color").status_code, 422)
        self.assertEqual(self.get(limit=501).status_code, 422)
        self.assertEqual(self.get(limit=0).status_code, 422)

    def test_query_is_built_safely(self):
        self.get(q="from:bob", sender='x" OR in:anywhere \n', label='My "Label"', older_than_days=30, min_bytes=500)
        query = self.messages.list_calls[0]["q"]
        self.assertEqual(query, 'from:bob has:attachment from:"x  OR in:anywhere" label:"My  Label " '
                                'older_than:30d larger:500'.replace('label:"My  Label "', 'label:"My  Label"'))
        self.assertFalse(self.messages.list_calls[0]["includeSpamTrash"])

    def test_paging_with_cursor_walks_every_message_once(self):
        store = {f"m{i}": gmail_message(f"m{i}", [attachment(f"f{i}.bin", "application/octet-stream", 10 + i)])
                 for i in range(5)}
        self.messages = FakeMessages({None: (["m0", "m1", "m2"], "tok2"), "tok2": (["m3", "m4"], None)}, store)
        self.ops = fake_ops(self.messages)
        self.make_client()
        seen, cursor, pages = [], "", 0
        while True:
            data = self.get(limit=2, cursor=cursor, sort="name", direction="asc").json()
            self.assertLessEqual(data["count"], 2)
            seen += [r["name"] for r in data["attachments"]]
            pages += 1
            cursor = data["next_cursor"]
            if not cursor:
                break
        self.assertEqual(sorted(seen), [f"f{i}.bin" for i in range(5)])
        self.assertEqual(pages, 3)

    def test_huge_page_is_capped_and_resumable(self):
        ids = [f"x{i}" for i in range(250)]
        store = {i: gmail_message(i, [attachment(f"{i}.bin", "application/octet-stream", 1)]) for i in ids}
        self.messages = FakeMessages({None: (ids[:100], "p2"), "p2": (ids[100:200], "p3"), "p3": (ids[200:], None)},
                                     store)
        self.ops = fake_ops(self.messages)
        self.make_client()
        data = self.get(limit=500).json()
        self.assertEqual(data["messages_fetched"], 100)
        self.assertEqual(data["count"], 100)
        self.assertIsNotNone(data["next_cursor"])
        again = self.get(limit=500, cursor=data["next_cursor"]).json()
        self.assertEqual(again["count"], 100)
        self.assertFalse({r["id"] for r in data["attachments"]} & {r["id"] for r in again["attachments"]})

    def test_bad_cursors_are_422(self):
        for cursor in ("!!!", b64(b"[]"), b64(b'{"t": "../../x", "i": 0}'), b64(b'{"t": null, "i": -1}'),
                       b64(b'{"t": null, "i": true}'), b64(json.dumps({"t": "a" * 5000, "i": 0}).encode())):
            self.assertEqual(self.get(cursor=cursor).status_code, 422, cursor)

    def test_mixed_protected_parts(self):
        html = {"mimeType": "text/html", "body": {"size": 20, "data": b64(b'<img src="cid:logo123">')}}
        message = gmail_message("m9", [
            attachment("logo.png", "image/png", 40, aid="l", disposition="attachment", cid="logo123"),
            attachment("inline.png", "image/png", 41, aid="i", disposition="inline"),
            attachment("free.zip", "application/zip", 42, aid="z"),
        ])
        message["payload"]["parts"].append(html)
        related = {"mimeType": "multipart/related", "parts": [attachment("rel.gif", "image/gif", 43, aid="r")]}
        message["payload"]["parts"].append(related)
        self.store["m9"] = message
        self.messages.pages[None] = (["m9"], None)
        rows = {r["name"]: r for r in self.get().json()["attachments"]}
        self.assertTrue(rows["free.zip"]["eligible"])
        self.assertEqual(rows["free.zip"]["protected_reason"], "")
        self.assertIn("body", rows["logo.png"]["protected_reason"])
        self.assertIn("Inline", rows["inline.png"]["protected_reason"])
        self.assertIn("container", rows["rel.gif"]["protected_reason"])
        self.assertFalse(rows["rel.gif"]["eligible"])

    def test_sensitive_subject_and_exclusion_rule_protect_rows(self):
        self.store["m1"]["payload"]["headers"][1]["value"] = "Your bank statement"
        self.client.post("/api/rules", json={"senders": ["amy@example.org"]})
        rows = {r["message_id"]: r for r in self.get().json()["attachments"]}
        self.assertFalse(rows["m1"]["eligible"])
        self.assertIn("protection rule", rows["m1"]["protected_reason"])
        self.assertIn("exclusion", rows["m2"]["protected_reason"])

    def test_requires_token_and_connection(self):
        anonymous = TestClient(self.app, base_url="http://127.0.0.1:8765")
        self.assertEqual(anonymous.get("/api/attachments").status_code, 403)
        self.assertEqual(anonymous.get("/api/attachments/thumbnail", params={"message_id": "m1", "part": "1"})
                         .status_code, 403)
        self.assertEqual(anonymous.get("/api/report.csv").status_code, 403)
        self.assertEqual(anonymous.put("/api/presets", json={"presets": []}).status_code, 403)
        wrong_origin = self.client.get("/api/attachments", headers={"origin": "http://evil.test"})
        self.assertEqual(wrong_origin.status_code, 403)


class ThumbnailTests(Base):
    def setUp(self):
        super().setUp()
        self.store = {"m1": gmail_message("m1", [
            attachment("a.png", "image/png", len(PNG), aid="A"),
            attachment("b.pdf", "application/pdf", 100, aid="B"),
            attachment("evil.png", "image/png", 50, aid="C"),         # declared png, bytes are HTML
            attachment("huge.png", "image/png", 9 * 1024 * 1024, aid="D"),
            attachment("big.jpg", "image/jpeg", 400_000, aid="E"),
            attachment("svg.png", "image/svg+xml", 50, aid="F"),
        ])}
        jpeg = b"\xff\xd8\xff" + b"0" * 400_000
        self.attachments = {("m1", "A"): PNG, ("m1", "B"): b"%PDF", ("m1", "C"): b"<html><script>alert(1)</script>",
                            ("m1", "E"): jpeg, ("m1", "F"): b"<svg/>"}
        self.messages = FakeMessages({None: ([], None)}, self.store)
        self.ops = fake_ops(self.messages, self.attachments)
        self.make_client()

    def thumb(self, message_id="m1", part="1"):
        return self.client.get("/api/attachments/thumbnail", params={"message_id": message_id, "part": part})

    def test_png_without_pillow_returns_original_with_sniffed_type_and_headers(self):
        with patch.dict(sys.modules, {"PIL": None}):
            response = self.thumb()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, PNG)
        self.assertEqual(response.headers["content-type"], "image/png")
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        self.assertEqual(response.headers["cache-control"], "private, max-age=3600")
        self.assertIn("default-src 'self'", response.headers["content-security-policy"])

    def test_non_images_and_spoofed_bytes_are_404(self):
        self.assertEqual(self.thumb(part="2").status_code, 404)  # pdf
        self.assertEqual(self.thumb(part="3").status_code, 404)  # png type, html bytes
        self.assertEqual(self.thumb(part="4").status_code, 404)  # over 8 MiB
        self.assertEqual(self.thumb(part="6").status_code, 404)  # svg is not thumbnailed
        self.assertEqual(self.thumb(part="0").status_code, 404)  # text body
        self.assertEqual(self.thumb(part="9").status_code, 404)  # missing part
        self.assertEqual(self.thumb(part="1.0").status_code, 404)

    def test_filename_extension_does_not_decide_type(self):
        self.store["m1"]["payload"]["parts"][1]["filename"] = "a.pdf"
        with patch.dict(sys.modules, {"PIL": None}):
            self.assertEqual(self.thumb().headers["content-type"], "image/png")

    def test_oversized_original_without_pillow_is_404(self):
        with patch.dict(sys.modules, {"PIL": None}):
            self.assertEqual(self.thumb(part="5").status_code, 404)

    def test_bad_ids_and_traversal_are_rejected_before_gmail(self):
        for message_id, part in (("../x", "1"), ("m1", "../1"), ("m1", "1;2"), ("m1", "1..2"), ("", "1"),
                                 ("m1", "1." * 20 + "1"), ("m 1", "1"), ("m1/../../etc", "1"), ("m1", "-1"),
                                 ("m1", "%2e%2e"), ("a" * 200, "1")):
            self.assertEqual(self.thumb(message_id, part).status_code, 422, (message_id, part))
        self.assertEqual(self.messages.get_calls, [])

    def test_gmail_404_means_no_thumbnail(self):
        self.store["gone"] = http_error(404)
        self.assertEqual(self.thumb("gone").status_code, 404)
        self.attachments[("m1", "A")] = http_error(404)
        self.assertEqual(self.thumb().status_code, 404)

    def test_other_gmail_errors_surface_as_502(self):
        self.store["bad"] = http_error(500)
        self.assertEqual(self.thumb("bad").status_code, 502)

    def test_with_pillow_downscales_and_corrupt_image_is_404(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow is not installed")
        buffer = io.BytesIO()
        Image.new("RGB", (800, 600), "red").save(buffer, "PNG")
        self.attachments[("m1", "A")] = buffer.getvalue()
        self.store["m1"]["payload"]["parts"][1]["body"]["size"] = len(buffer.getvalue())
        reply = self.thumb()
        self.assertEqual(reply.status_code, 200)
        self.assertLessEqual(max(Image.open(io.BytesIO(reply.content)).size), 160)
        self.attachments[("m1", "A")] = PNG[:30] + b"corrupt"
        self.assertEqual(self.thumb().status_code, 404)

    def test_downscale_corrupt_with_fake_pillow(self):
        fake = MagicMock()
        fake.Image.open.side_effect = OSError("broken")
        with patch.dict(sys.modules, {"PIL": fake, "PIL.Image": fake.Image}):
            self.assertIsNone(browser.downscale(PNG, "image/png"))

    def test_sniff(self):
        self.assertEqual(browser.sniff_image(b"RIFF\0\0\0\0WEBPVP8 "), "image/webp")
        self.assertEqual(browser.sniff_image(b"GIF89a.."), "image/gif")
        self.assertIsNone(browser.sniff_image(b"BM...."))


class RemoveTests(Base):
    def setUp(self):
        super().setUp()
        self.ops = MagicMock()
        self.calls = []

        def optimize(mid, selected=None, **kw):
            self.calls.append((mid, selected, kw))
            if mid == "bad":
                raise ValueError("At least one selected part is missing or protected.")
            if mid == "boom":
                raise RuntimeError("secret internals C:\\x")
            if kw.get("apply"):
                return {"id": "op-" + mid, "state": "complete"}
            return {"message_id": mid, "estimated_bytes_saved": 400, "by_type": {"documents": 400}}
        self.ops.optimize.side_effect = optimize
        self.make_client()

    def post(self, path, items, **extra):
        return self.client.post(path, json={"items": items, **extra})

    def item(self, mid="m1", parts=((1,), (2, 0)), **extra):
        return {"message_id": mid, "parts": [list(p) for p in parts], **extra}

    def test_preview_passes_selected_set_and_never_applies(self):
        reply = self.post("/api/attachments/remove/preview", [self.item()]).json()
        self.assertEqual(reply["estimated_bytes_saved"], 400)
        self.assertFalse(reply["applied"])
        mid, selected, kw = self.calls[0]
        self.assertEqual(selected, {(1,), (2, 0)})
        self.assertNotIn("apply", kw)
        self.assertFalse(any(c[2].get("apply") for c in self.calls))

    def test_apply_runs_journaled_optimize_with_selection(self):
        reply = self.post("/api/attachments/remove", [self.item(planned_bytes=400)]).json()
        self.assertEqual(reply["results"][0]["operation"], "op-m1")
        self.assertEqual(reply["results"][0]["state"], "complete")
        self.assertTrue(self.calls[-1][2]["apply"])
        self.assertEqual(self.calls[-1][1], {(1,), (2, 0)})

    def test_planned_bytes_guard_refuses_and_stops(self):
        reply = self.post("/api/attachments/remove", [self.item(planned_bytes=100), self.item("m2")]).json()
        self.assertIn("more than the plan", reply["results"][0]["error"])
        self.assertEqual(reply["results"][1], {"message_id": "m2", "state": "not attempted"})
        self.assertFalse(any(c[2].get("apply") for c in self.calls))
        self.assertTrue(reply["failed"])

    def test_stop_on_first_error_and_generic_message_for_unexpected_errors(self):
        reply = self.post("/api/attachments/remove", [self.item("m1"), self.item("boom"), self.item("m3")]).json()
        self.assertEqual([r.get("state") for r in reply["results"]], ["complete", None, "not attempted"])
        self.assertNotIn("secret", json.dumps(reply))
        self.assertEqual([c[0] for c in self.calls if c[2].get("apply")], ["m1"])

    def test_preview_continues_after_errors_for_mixed_protected(self):
        reply = self.post("/api/attachments/remove/preview", [self.item("bad"), self.item("m2")]).json()
        self.assertIn("protected", reply["results"][0]["error"])
        self.assertEqual(reply["results"][1]["estimated_bytes_saved"], 400)
        self.assertEqual(reply["estimated_bytes_saved"], 400)

    def test_store_and_note_flags(self):
        self.post("/api/attachments/remove/preview", [self.item()], note=True)
        self.assertEqual((self.calls[-1][2]["note"], self.calls[-1][2].get("links")), (True, None))
        self.post("/api/attachments/remove/preview", [self.item()], store="local")
        self.assertEqual((self.calls[-1][2]["note"], self.calls[-1][2]["links"]), (True, True))
        reply = self.post("/api/attachments/remove", [self.item()], store="drive")
        self.assertEqual(reply.status_code, 409)  # Drive not connected: nothing attempted
        self.assertEqual(self.post("/api/attachments/remove", [self.item()], store="cloud").status_code, 422)

    def test_validation(self):
        bad = [
            [],
            [self.item("../x")],
            [self.item("m1", parts=[])],
            [{"message_id": "m1", "parts": [[]]}],
            [{"message_id": "m1", "parts": [[-1]]}],
            [{"message_id": "m1", "parts": [["../1"]]}],
            [{"message_id": "m1", "parts": "1.2"}],
            [self.item("m1"), self.item("m1")],
            [self.item(f"m{i}") for i in range(26)],
            [self.item(parts=[(i,) for i in range(201)])],
            [self.item(planned_bytes=-1)],
        ]
        for items in bad:
            self.assertEqual(self.post("/api/attachments/remove", items).status_code, 422, items)
        self.assertEqual(self.calls, [])

    def test_duplicate_parts_collapse(self):
        self.post("/api/attachments/remove/preview", [self.item(parts=[(1,), (1,)])])
        self.assertEqual(self.calls[0][1], {(1,)})

    def test_real_stripping_selects_only_chosen_part(self):
        from mailvault.gmail.mime import strip_attachments
        message = EmailMessage()
        message.set_content("body")
        message.add_attachment(b"a" * 50, maintype="application", subtype="pdf", filename="a.pdf")
        message.add_attachment(b"b" * 60, maintype="application", subtype="zip", filename="b.zip")
        out = strip_attachments(message.as_bytes(), {(2,)})
        self.assertIn(b"a.pdf", out)
        self.assertNotIn(b"b.zip", out)


class PresetTests(Base):
    def setUp(self):
        super().setUp()
        self.ops = MagicMock()
        self.ops.messages.list.return_value.execute.return_value = {"messages": []}
        self.make_client()

    def put(self, presets):
        return self.client.put("/api/presets", json={"presets": presets})

    def test_roundtrip_per_account_and_replace(self):
        self.assertEqual(self.client.get("/api/presets").json()["presets"], [])
        saved = self.put([{"name": " Big old photos ", "filters": {"types": ["images"], "min_bytes": 1000,
                                                                       "older_than_days": 365, "sender": "ü@x.test"}}])
        self.assertEqual(saved.status_code, 200)
        got = self.client.get("/api/presets").json()["presets"]
        self.assertEqual(got[0]["name"], "Big old photos")
        self.assertEqual(got[0]["filters"]["sender"], "ü@x.test")
        self.assertEqual(self.put([]).json()["presets"], [])
        self.assertEqual(self.client.get("/api/presets").json()["presets"], [])
        other = self.archive.account
        self.assertEqual(self.app and other, ACCOUNT)

    def test_limits_and_validation(self):
        make = lambda n: [{"name": f"p{i}", "filters": {}} for i in range(n)]
        self.assertEqual(self.put(make(50)).status_code, 200)
        self.assertEqual(self.put(make(51)).status_code, 422)
        self.assertEqual(self.put([{"name": "A", "filters": {}}, {"name": "a ", "filters": {}}]).status_code, 422)
        self.assertEqual(self.put([{"name": "   ", "filters": {}}]).status_code, 422)
        self.assertEqual(self.put([{"name": "x" * 61, "filters": {}}]).status_code, 422)
        self.assertEqual(self.put([{"name": "bad\nname", "filters": {}}]).status_code, 422)
        self.assertEqual(self.put([{"name": "ok", "filters": {"types": ["nope"]}}]).status_code, 422)
        self.assertEqual(self.put([{"name": "ok", "filters": {"q": "x" * 301}}]).status_code, 422)
        self.assertEqual(self.put([{"name": "ok", "filters": {"extra": 1}}]).status_code, 422)
        self.assertEqual(self.put([{"name": "ok", "filters": {"min_bytes": -1}}]).status_code, 422)
        self.assertEqual(self.client.get("/api/presets").json()["presets"][0]["name"], "p0")  # last good state kept

    def test_cleanup_plan_uses_preset(self):
        self.put([{"name": "Big", "filters": {"types": ["images"], "min_bytes": 5, "older_than_days": 30,
                                               "sender": "bob@x.test", "label": "Trips", "q": "subject:cats"}}])
        with patch("mailvault.web.server.tools.cleanup_plan", return_value={"candidates": []}) as plan:
            reply = self.client.post("/api/cleanup/plan", json={"preset": "big"})
        self.assertEqual(reply.status_code, 200)
        args, kwargs = plan.call_args
        self.assertEqual((args[2], args[4], args[5]), (5, ["images"], 30))
        self.assertEqual(kwargs["extra_query"], 'subject:cats from:"bob@x.test" label:"Trips"')

    def test_cleanup_plan_real_query_and_unknown_preset(self):
        self.put([{"name": "Big", "filters": {"sender": "bob@x.test", "older_than_days": 30}}])
        self.client.post("/api/cleanup/plan", json={"preset": "Big"})
        query = self.ops.messages.list.call_args.kwargs["q"]
        self.assertEqual(query, 'has:attachment -in:trash -in:spam -in:drafts older_than:30d from:"bob@x.test"')
        self.assertEqual(self.client.post("/api/cleanup/plan", json={"preset": "nope"}).status_code, 404)
        self.assertEqual(self.client.post("/api/cleanup/plan", json={"preset": ""}).status_code, 422)
        self.client.post("/api/cleanup/plan", json={})  # no preset: unchanged behavior
        self.assertNotIn("from:", self.ops.messages.list.call_args.kwargs["q"])


class ReportTests(Base):
    def setUp(self):
        super().setUp()
        self.ops = MagicMock()
        self.make_client()
        from mailvault.storage.journal import Journal
        self.journal = Journal(self.args.state / "operations.sqlite3")

    def operation(self, message_id, subject, filename, *, state="complete", link_store=None, kind="optimize"):
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = "=evil <e@x.test>"
        message.set_content("hello")
        message.add_attachment(b"z" * 500, maintype="application", subtype="octet-stream", filename=filename)
        self.archive.backup(message.as_bytes(), {"id": message_id})
        details = {"original_id": message_id, "selected": None, "internal_date": "1700000000000",
                   "candidate_id": "new-" + message_id, "min_bytes": 0, "note": False,
                   **({"link_store": link_store} if link_store else {})}
        op = self.journal.start(ACCOUNT, message_id, kind, details)
        self.journal.advance(op, "prepared", state, details)
        return op

    def rows(self):
        reply = self.client.get("/api/report.csv")
        self.assertEqual(reply.status_code, 200)
        self.assertTrue(reply.headers["content-type"].startswith("text/csv"))
        self.assertIn("attachment", reply.headers["content-disposition"])
        return list(csv.reader(io.StringIO(reply.content.decode("utf-8-sig"))))

    def test_header_only_when_empty(self):
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "operation_id")

    def test_completed_operations_only_and_fields(self):
        self.operation("m1", "Trip", "a.bin")
        self.operation("m2", "Pending", "b.bin", state="inserting")
        self.operation("m3", "Undone", "c.bin", state="undone")
        self.operation("m4", "Linked", "d.bin", link_store="C:\\store")
        rows = self.rows()[1:]
        self.assertEqual([r[1] for r in rows], ["m1", "m4"])
        first = dict(zip(self.rows()[0], rows[0]))
        self.assertEqual((first["files_removed"], first["bytes_removed"], first["store"], first["state"]),
                         ("1", "500", "none", "complete"))
        self.assertEqual((first["date"], first["replacement_id"]), ("2023-11-14", "new-m1"))
        linked = dict(zip(self.rows()[0], rows[1]))
        self.assertEqual((linked["store"], linked["store_location"]), ("local", "C:\\store"))

    def test_drive_store_label(self):
        self.operation("m5", "Drive", "e.bin", link_store={"kind": "drive", "folder_id": "FOLDER"})
        row = dict(zip(self.rows()[0], self.rows()[1]))
        self.assertEqual((row["store"], row["store_location"]), ("drive", "FOLDER"))

    def test_formula_cells_are_neutralised_and_unicode_kept(self):
        for index, subject in enumerate(["=HYPERLINK(\"http://x\")", "+1", "-2", "@SUM(A1)", "ünï 日本"]):
            self.operation(f"f{index}", subject, "x.bin")
        rows = self.rows()
        header = rows[0]
        subjects = [r[header.index("subject")] for r in rows[1:]]
        self.assertEqual(sorted(subjects), sorted(["'=HYPERLINK(\"http://x\")", "'+1", "'-2", "'@SUM(A1)", "ünï 日本"]))
        self.assertTrue(all(r[header.index("sender")].startswith("'=") for r in rows[1:]))

    def test_missing_archive_leaves_blank_not_error(self):
        details = {"original_id": "ghost", "selected": None, "internal_date": "oops", "candidate_id": "c"}
        op = self.journal.start(ACCOUNT, "ghost", "optimize", details)
        self.journal.advance(op, "prepared", "complete", details)
        row = dict(zip(self.rows()[0], self.rows()[1]))
        self.assertEqual((row["files_removed"], row["bytes_removed"], row["date"]), ("", "", ""))

    def test_safe_cell(self):
        for value in ("=1", "+1", "-1", "@a", "\tx", "\rx"):
            self.assertEqual(browser.safe_cell(value), "'" + value)
        self.assertEqual(browser.safe_cell("plain"), "plain")
        self.assertEqual(browser.safe_cell(12), 12)
        self.assertEqual(browser.safe_cell(""), "")

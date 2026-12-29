"""Presets, thumbnails, cancelling and reports over HTTP."""

import csv
import io
import json
import sys
import threading
import time
import tracemalloc
from base64 import urlsafe_b64encode
from contextlib import closing
from email.message import EmailMessage
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from mailvault import tools
from mailvault.gmail import attachments as browser
from mailvault.storage.archive import Archive
from mailvault.storage.journal import Journal
from mailvault.web.server import create_app
from tests.fakes import ACCOUNT, http


class WebBase(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.args = SimpleNamespace(account=ACCOUNT, state=root / "state", archive=root / "archive", port=8765)
        self.args.state.mkdir()
        (self.args.state / f"token-{Archive(self.args.archive, ACCOUNT).directory.name}.dpapi").write_bytes(b"x")
        self.operations = MagicMock()
        self.client = TestClient(create_app(self.args, connector=lambda *a: self.operations),
                                 base_url="http://127.0.0.1:8765")
        self.client.headers["x-mailvault-session"] = self.client.get("/api/session").json()["token"]
        self.journal = Journal(self.args.state / "operations.sqlite3")


def preset(name, **filters):
    return {"name": name, "filters": filters}


class PresetTests(WebBase):
    def put(self, presets):
        return self.client.put("/api/presets", json={"presets": presets})

    def test_limit_of_50(self):
        self.assertEqual(self.put([preset(f"p{i}") for i in range(50)]).status_code, 200)
        self.assertEqual(self.put([preset(f"p{i}") for i in range(51)]).status_code, 422)
        self.assertEqual(len(self.client.get("/api/presets").json()["presets"]), 50)  # the failed save changed nothing

    def test_unicode_long_and_bad_names(self):
        ok = ["Фото 📷 Straße", "日本語", "n" * 60, "  padded  "]
        reply = self.put([preset(name) for name in ok])
        self.assertEqual(reply.status_code, 200)
        self.assertEqual([p["name"] for p in reply.json()["presets"]][-1], "padded")
        for bad in ["n" * 61, "", "   ", "tab\there", "nul\x00", "x\ny"]:
            with self.subTest(name=bad):
                self.assertEqual(self.put([preset(bad)]).status_code, 422)
        self.assertEqual(self.put([preset("Straße"), preset("STRASSE")]).status_code, 422)  # casefold duplicate
        self.assertEqual(self.put([preset("A"), preset(" a ")]).status_code, 422)

    def test_concurrent_puts_leave_one_complete_set(self):
        sets = [[preset(f"set{n}-{i}", min_bytes=n) for i in range(10)] for n in range(8)]
        codes = []
        threads = [threading.Thread(target=lambda s=s: codes.append(self.put(s).status_code)) for s in sets]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(codes, [200] * 8)
        stored = [p["name"] for p in self.client.get("/api/presets").json()["presets"]]
        self.assertIn(stored, [[p["name"] for p in s] for s in sets])  # never a mixture

    def test_corrupted_presets_do_not_break_the_page(self):
        for text in ("{not json", '{"a": 1}', "null", "[1, \"x\", null]", '[{"name": 5}]', ""):
            with self.subTest(text=text):
                with closing(self.journal.connect()) as db, db:
                    db.execute("INSERT INTO cleanup_presets VALUES (?, ?) ON CONFLICT(account) DO UPDATE SET "
                               "presets = excluded.presets", (ACCOUNT, text))
                self.assertEqual(self.client.get("/api/presets").json()["presets"], [])
                self.assertEqual(self.client.post("/api/cleanup/plan", json={"preset": "x"}).status_code, 404)
        self.assertEqual(self.put([preset("Fresh")]).status_code, 200)  # saving again repairs it

    def test_old_and_future_presets_are_read_tolerantly(self):
        self.journal.set_presets(ACCOUNT, [
            {"name": "Old", "filters": {"q": "x", "types": ["video"]}},                       # lacks newer fields
            {"name": "Future", "filters": {"q": "", "name_pattern": "*.mov", "color": "red"}},  # field we do not know
            {"name": "BadKind", "filters": {"types": ["hologram"]}},                          # removed category
            {"name": "NoFilters"},
            {"filters": {}},
        ])
        shown = {p["name"]: p["filters"] for p in self.client.get("/api/presets").json()["presets"]}
        self.assertEqual(set(shown), {"Old", "Future", "NoFilters"})
        self.assertEqual(shown["Old"]["name_pattern"], "")
        self.assertEqual(shown["Old"]["types"], ["video"])
        self.assertNotIn("color", shown["Future"])
        again = self.put([{"name": n, "filters": f} for n, f in shown.items()])  # what the UI would save back
        self.assertEqual(again.status_code, 200)
        self.operations.messages.list.return_value.execute.return_value = {"messages": [{"id": "m1"}]}
        self.operations.optimize.return_value = {"estimated_bytes_saved": 1, "by_type": {}}
        self.assertEqual(self.client.post("/api/cleanup/plan", json={"preset": "future"}).status_code, 200)
        self.assertEqual(self.operations.optimize.call_args.kwargs["name_pattern"], "*.mov")
        self.assertEqual(self.client.post("/api/cleanup/plan", json={"preset": "old"}).status_code, 200)
        self.assertEqual(self.operations.optimize.call_args.kwargs["kinds"], ["video"])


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


class ThumbnailWebTests(WebBase):
    def serve(self, data, mime="image/png"):
        self.operations.messages.get.return_value.execute.return_value = gmsg("g1", with_data(data, mime))
        return self.client.get("/api/attachments/thumbnail", params={"message_id": "g1", "part": "1"})

    def test_headers_and_404s(self):
        with patch.dict(sys.modules, {"PIL": None}):
            reply = self.serve(PNG)
            self.assertEqual(reply.status_code, 200)
            self.assertEqual(reply.headers["content-type"], "image/png")
            self.assertEqual(reply.headers["x-content-type-options"], "nosniff")
            svg = self.serve(b"<svg onload=alert(1)/>", "image/svg+xml")
            self.assertEqual(svg.status_code, 404)
            self.assertNotIn("svg", svg.headers["content-type"])
            self.assertEqual(self.serve(b"<svg onload=alert(1)/>", "image/png").status_code, 404)
        self.operations.messages.get.return_value.execute.side_effect = http(404)
        gone = self.client.get("/api/attachments/thumbnail", params={"message_id": "g1", "part": "1"})
        self.assertEqual(gone.status_code, 404)

    def test_bad_ids_and_parts_and_cursor_are_422(self):
        for params in ({"message_id": "../x", "part": "1"}, {"message_id": "g1", "part": "1.x"},
                       {"message_id": "g1", "part": "1" * 100}):
            self.assertEqual(self.client.get("/api/attachments/thumbnail", params=params).status_code, 422)
        self.assertEqual(self.client.get("/api/attachments", params={"cursor": "%%%"}).status_code, 422)


class CancelTests(WebBase):
    def test_cancel_with_nothing_running(self):
        reply = self.client.post("/api/cleanup/cancel", json={}).json()
        self.assertFalse(reply["cancelled"])
        self.operations.optimize.return_value = {"id": "o", "state": "complete"}
        run = self.client.post("/api/cleanup/run", json={"items": [{"id": "a"}, {"id": "b"}]}).json()
        self.assertFalse(run["cancelled"])
        self.assertEqual([row["state"] for row in run["results"]], ["complete", "complete"])

    def test_cancel_between_chunks(self):
        started, release = threading.Event(), threading.Event()
        calls = []

        def optimize(message_id, *a, **k):
            calls.append(message_id)
            if len(calls) == 1:
                started.set()
                release.wait(10)
            return {"id": "o" + message_id, "state": "complete"}
        self.operations.optimize.side_effect = optimize
        out = {}
        worker = threading.Thread(target=lambda: out.update(self.client.post(
            "/api/cleanup/run", json={"items": [{"id": "a"}, {"id": "b"}, {"id": "c"}]}).json()))
        worker.start()
        self.assertTrue(started.wait(10))
        self.assertTrue(self.client.post("/api/cleanup/cancel", json={}).json()["cancelled"])
        release.set()
        worker.join(10)
        self.assertEqual([row["state"] for row in out["results"]], ["complete", "cancelled", "cancelled"])
        self.assertTrue(out["cancelled"])
        self.assertEqual(calls, ["a"])
        again = self.client.post("/api/cleanup/run", json={"items": [{"id": "d"}]}).json()
        self.assertFalse(again["cancelled"])
        self.assertEqual(again["results"][0]["state"], "complete")

    def test_batch_checks_for_cancel_before_each_message(self):
        operations = MagicMock()
        operations.optimize.return_value = {"id": "o", "state": "complete"}
        stops = iter([False, False, True])
        results = tools.batch_apply(operations, ["a", "b", "c", "d"], should_stop=lambda: next(stops))
        self.assertEqual([r["state"] for r in results], ["complete", "complete", "cancelled", "cancelled"])


DANGER = ("=", "+", "-", "@", "\t", "\r", "\n")


def forge_rows(journal, rows):
    with closing(journal.connect()) as db, db:
        db.executemany("INSERT INTO operations VALUES (?, ?, ?, 'optimize', 'complete', ?)", rows)


class ReportTests(WebBase):
    def test_ten_thousand_rows_bounded_memory(self):
        archive = Archive(self.args.archive, ACCOUNT)
        forge_rows(self.journal, [(f"op{i}", ACCOUNT, f"m{i}", json.dumps(
            {"original_id": f"m{i}", "candidate_id": f"c{i}", "internal_date": str(1_600_000_000_000 + i),
             "link_store": "C:\\store" if i % 2 else None})) for i in range(10_000)])
        tracemalloc.start()
        started = time.time()
        text = browser.report_csv(self.journal, archive, ACCOUNT)
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        self.assertEqual(len(list(csv.reader(io.StringIO(text)))), 10_001)
        self.assertLess(peak, 120 * 1024 * 1024)
        self.assertLess(time.time() - started, 60)

    def make_archived(self, key, subject, sender):
        message = EmailMessage()
        message["From"], message["To"], message["Subject"] = sender, ACCOUNT, subject
        message["Message-ID"] = f"<{key}@x.test>"
        message.set_content("body")
        message.add_attachment(b"A" * 3000, maintype="application", subtype="pdf", filename="a.pdf")
        archive = Archive(self.args.archive, ACCOUNT)
        archive.backup(message.as_bytes(), {"id": key, "threadId": "t", "labelIds": ["INBOX"], "internalDate": "1000"})
        return archive

    def test_formula_injection_in_every_text_column(self):
        archive = self.make_archived("evil", '=HYPERLINK("http://e.test","x")', "+cmd|' /C calc'!A0 <a@x.test>")
        forge_rows(self.journal, [("-op", ACCOUNT, "evil", json.dumps(
            {"original_id": "evil", "candidate_id": "@SUM(1+1)", "internal_date": "1000",
             "link_store": "=cmd|' /C calc'!A0"})),
            ("\tx", ACCOUNT, "+1", json.dumps({"original_id": "nope", "candidate_id": "\r=1", "link_store": "\n=2"}))])
        text = browser.report_csv(self.journal, archive, ACCOUNT)
        rows = list(csv.reader(io.StringIO(text)))
        self.assertEqual(len(rows), 3)
        for row in rows[1:]:
            for cell in row:
                self.assertNotIn(cell[:1], DANGER, cell)
        evil = next(row for row in rows if row[1] == "'evil" or row[1] == "evil")
        self.assertTrue(evil[5].startswith("'=HYPERLINK"))
        self.assertTrue(evil[4].startswith("'+cmd"))
        self.assertTrue(evil[2].startswith("'@SUM"))
        self.assertEqual(evil[6], "1")  # the numbers stay numbers

    def test_commas_quotes_newlines_unicode_and_bom_round_trip(self):
        subject = 'Q3, "final" — Überraschung 日本語 ✓'
        archive = self.make_archived("uni", subject, '"Müller, Jörg" <j@x.test>')
        forge_rows(self.journal, [("op1", ACCOUNT, "uni", json.dumps(
            {"original_id": "uni", "candidate_id": "c1", "internal_date": "1000", "link_store": "C:\\a,b\nc\"d"}))])
        text = browser.report_csv(self.journal, archive, ACCOUNT)
        row = list(csv.reader(io.StringIO(text)))[1]
        self.assertEqual(row[5], subject)
        self.assertIn("Müller, Jörg", row[4])
        self.assertEqual(row[9], 'C:\\a,b\nc"d')
        self.assertEqual(text.count("\r\n"), 2 + 0)  # only record separators end with CRLF; the cell newline is bare
        # served over HTTP: BOM first so Excel reads UTF-8, attachment download, no sniffing into HTML
        self.journal.set_presets(ACCOUNT, [])
        reply = self.client.get("/api/report.csv")
        self.assertTrue(reply.content.startswith(b"\xef\xbb\xbf"))
        self.assertIn("attachment", reply.headers["content-disposition"])
        self.assertTrue(reply.headers["content-type"].startswith("text/csv"))

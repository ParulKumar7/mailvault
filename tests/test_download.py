"""Download-only ZIP, scan progress counter and clean cancellation (fakes only, no network)."""

import csv
import hashlib
import io
import zipfile
from unittest import TestCase
from unittest.mock import MagicMock

from mailvault import tools
from mailvault.gmail import attachments as browser
from test_attachment_browser import (Base, FakeMessages, attachment, fake_ops, gmail_message, http_error)

CON_NAME = "CON"
LONG = "x" * 300 + ".pdf"
NO_RULES = {"senders": [], "domains": [], "subjects": [], "labels": []}


def build(store, attachments, items, tmp, **kw):
    messages = FakeMessages({None: ([], None)}, store)
    ops = fake_ops(messages, attachments)
    return browser.build_download_zip(ops.gmail, ops.messages, items, tmp, **kw)


def names_in(path):
    with zipfile.ZipFile(path) as archive:
        return archive.namelist()


class NameTests(Base):
    def setUp(self):
        super().setUp()
        self.tmp = self.args.state

    def zip_for(self, names, **message):
        parts = [attachment(name, "application/octet-stream", 3, aid=f"a{i}") for i, name in enumerate(names)]
        store = {"m1": gmail_message("m1", parts, **message)}
        data = {("m1", f"a{i}"): f"data{i}".encode() for i in range(len(names))}
        items = [{"message_id": "m1", "parts": [[i + 1] for i in range(len(names))]}]
        path, count, _ = build(store, data, items, self.tmp)
        self.assertEqual(count, len(names))
        return path

    def test_hostile_unicode_reserved_long_and_duplicate_names(self):
        path = self.zip_for(["..\\..\\evil.txt", "../../etc/passwd", CON_NAME, "con.txt", LONG,
                             "résumé 日本.docx", "a.pdf", "A.PDF", "a.pdf", 'we:ird*?"<>|.txt'])
        entries = browser.zipfile.ZipFile(path).namelist()
        files = [name for name in entries if name != "manifest.csv"]
        self.assertEqual(len(files), 10)
        for name in entries:
            self.assertNotIn("\\", name)
            self.assertFalse(name.startswith("/"))
            self.assertNotIn("..", name)
            self.assertNotRegex(name, r'[<>:"|?*\x00-\x1f]')
        folders = {name.split("/")[0] for name in files}
        self.assertEqual(len(folders), 1)
        saved = [name.split("/", 1)[1] for name in files]
        self.assertTrue(all("/" not in name for name in saved))
        self.assertIn("_CON", saved)
        self.assertIn("_con.txt", saved)
        self.assertIn("résumé 日本.docx", saved)
        self.assertTrue(all(len(name) <= browser.NAME_LIMIT for name in saved))
        self.assertTrue(any(name.endswith(".pdf") and len(name) == browser.NAME_LIMIT for name in saved))
        self.assertEqual(sorted(name.casefold() for name in saved).count("a.pdf"), 1)  # duplicates renamed
        folded = [name.casefold() for name in saved]
        self.assertIn("a (2).pdf", folded)
        self.assertIn("a (3).pdf", folded)
        self.assertEqual(len({name.casefold() for name in saved}), 10)

    def test_folder_per_message_is_dated_sanitized_capped_and_unique(self):
        hostile = gmail_message("m1", [attachment("a.txt", "text/plain", 1)], subject='Re: a/b\\c:d*?"' + "s" * 300,
                                sender='"Zoë <x>" <zoe@example.org>')
        twin = gmail_message("m2", [attachment("b.txt", "text/plain", 1)], subject="Holiday", sender="Ann <ann@example.org>")
        twin2 = gmail_message("m3", [attachment("c.txt", "text/plain", 1)], subject="Holiday", sender="Ann <ann@example.org>")
        store = {"m1": hostile, "m2": twin, "m3": twin2}
        data = {(m, "att1"): b"x" for m in store}
        items = [{"message_id": m, "parts": [[1]]} for m in store]
        path, _, _ = build(store, data, items, self.tmp)
        folders = [name.split("/")[0] for name in names_in(path) if name != "manifest.csv"]
        self.assertTrue(folders[0].startswith("2023-11-14 "))
        self.assertLessEqual(len(folders[0]), browser.FOLDER_LIMIT)
        self.assertNotRegex(folders[0], r'[<>:"/\\|?*]')
        self.assertEqual(folders[1], "2023-11-14 Ann - Holiday")
        self.assertEqual(folders[2], "2023-11-14 Ann - Holiday (2)")

    def test_manifest_has_sizes_hashes_and_is_formula_safe(self):
        path = self.zip_for(["=cmd|' /C calc'!A0.txt", "ok.txt"])
        with zipfile.ZipFile(path) as archive:
            text = archive.read("manifest.csv").decode("utf-8-sig")
            rows = list(csv.reader(io.StringIO(text)))
            self.assertEqual(rows[0], ["message_id", "saved_as", "original_name", "size", "sha256"])
            self.assertEqual(len(rows), 3)
            for row in rows[1:]:
                self.assertEqual(row[3], str(len(archive.read(row[1]))))
                self.assertEqual(row[4], hashlib.sha256(archive.read(row[1])).hexdigest())
            self.assertTrue(rows[1][2].startswith("'="))
            self.assertEqual(rows[2][0], "m1")


class DownloadTests(Base):
    def setUp(self):
        super().setUp()
        self.store = {
            "m1": gmail_message("m1", [attachment("a.pdf", "application/pdf", 5),
                                       attachment("b.png", "image/png", 4, aid="a2")]),
            "m2": gmail_message("m2", [attachment("t.zip", "application/zip", 3)], labels=("TRASH",)),
            "m3": gmail_message("m3", [attachment("big.bin", "application/octet-stream", 201 * 1024 * 1024)]),
        }
        self.messages = FakeMessages({None: ([], None)}, self.store)
        self.ops = fake_ops(self.messages, {("m1", "att1"): b"AAAAA", ("m1", "a2"): b"BBBB", ("m2", "att1"): b"CCC",
                                            ("m3", "att1"): b"D"})

    def post(self, items):
        return self.client.post("/api/attachments/download", json={"items": items})

    def spooled(self):
        return list(self.args.state.glob("download-*.zip"))

    def test_zip_download_includes_protected_rows_changes_nothing_and_cleans_up(self):
        reply = self.post([{"message_id": "m1", "parts": [[1], [2]]}, {"message_id": "m2", "parts": [[1]]}])
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(reply.headers["content-type"], "application/zip")
        self.assertIn("mailvault-attachments.zip", reply.headers["content-disposition"])
        archive = zipfile.ZipFile(io.BytesIO(reply.content))
        self.assertIsNone(archive.testzip())
        self.assertEqual(sorted(archive.read(n) for n in archive.namelist() if n != "manifest.csv"),
                         [b"AAAAA", b"BBBB", b"CCC"])  # m2 is in Trash (protected) and still downloads
        self.assertTrue(all(info.compress_type == zipfile.ZIP_DEFLATED for info in archive.infolist()))
        self.ops.optimize.assert_not_called()
        self.assertEqual({call["format"] for call in self.messages.get_calls}, {"full"})
        self.assertEqual(self.spooled(), [])  # temp file deleted after the response
        self.assertEqual(self.client.get("/api/progress").json()["active"], False)

    def test_empty_bad_and_oversized_selections_are_refused(self):
        self.assertEqual(self.post([]).status_code, 422)
        self.assertEqual(self.client.post("/api/attachments/download", json={}).status_code, 422)
        self.assertEqual(self.post([{"message_id": "bad id!", "parts": [[1]]}]).status_code, 422)
        self.assertEqual(self.post([{"message_id": "../x", "parts": [[1]]}]).status_code, 422)
        self.assertEqual(self.post([{"message_id": "m1", "parts": []}]).status_code, 422)
        self.assertEqual(self.post([{"message_id": "m1", "parts": [["a"]]}]).status_code, 422)
        self.assertEqual(self.post([{"message_id": "m1", "parts": [[1]]}] * 2).status_code, 422)
        many = [{"message_id": f"m{i}", "parts": [[1]]} for i in range(26)]
        self.assertEqual(self.post(many).status_code, 422)
        self.assertEqual(self.messages.get_calls, [])  # nothing was fetched for refused requests

    def test_missing_message_and_part_and_total_size_cap(self):
        self.assertEqual(self.post([{"message_id": "m1", "parts": [[9]]}]).status_code, 404)
        self.assertEqual(self.post([{"message_id": "m1", "parts": [[0]]}]).status_code, 404)  # the text body
        self.store["gone"] = http_error(404)
        self.assertEqual(self.post([{"message_id": "gone", "parts": [[1]]}]).status_code, 404)
        big = self.post([{"message_id": "m3", "parts": [[1]]}])
        self.assertEqual(big.status_code, 413)
        self.assertIn("200 MiB", big.json()["detail"])
        self.assertEqual(self.spooled(), [])

    def test_unauthenticated_request_is_refused(self):
        self.client.headers.pop("x-mailvault-session")
        self.assertIn(self.post([{"message_id": "m1", "parts": [[1]]}]).status_code, (401, 403))
        self.assertEqual(self.messages.get_calls, [])

    def test_actual_bytes_are_capped_even_if_gmail_under_reports_size(self):
        parts = [attachment("a.bin", "application/octet-stream", 1)]
        store = {"m1": gmail_message("m1", parts)}
        with self.assertRaises(browser.DownloadError) as caught:
            build(store, {("m1", "att1"): b"x" * 50}, [{"message_id": "m1", "parts": [[1]]}], self.args.state,
                  max_bytes=10)
        self.assertEqual(caught.exception.status, 413)
        self.assertEqual(list(self.args.state.glob("download-*.zip")), [])

    def test_cancel_during_download_deletes_the_partial_zip(self):
        calls = []

        def stop():
            calls.append(1)
            return len(calls) > 2  # lets the first attachment through, then cancels

        with self.assertRaises(browser.DownloadCancelled):
            build(self.store, {("m1", "att1"): b"A", ("m1", "a2"): b"B"},
                  [{"message_id": "m1", "parts": [[1], [2]]}], self.args.state, should_stop=stop)
        self.assertEqual(list(self.args.state.glob("download-*.zip")), [])

    def test_stale_spool_files_are_removed_at_startup(self):
        stale = self.args.state / "download-old.zip"
        stale.write_bytes(b"x")
        self.make_client()
        self.assertFalse(stale.exists())


class ProgressAndCancelTests(Base):
    def setUp(self):
        super().setUp()
        self.store = {f"m{i}": gmail_message(f"m{i}", [attachment(f"f{i}.pdf", "application/pdf", 10 + i)])
                      for i in range(1, 6)}
        self.messages = FakeMessages({None: (list(self.store), None)}, self.store)
        self.ops = fake_ops(self.messages)

    def test_idle_progress_and_cancel(self):
        self.assertEqual(self.client.get("/api/progress").json(),
                         {"active": False, "kind": "", "done": 0, "total": 0, "label": "", "cancelling": False, "elapsed": 0})
        self.assertFalse(self.client.post("/api/cleanup/cancel", json={}).json()["cancelled"])
        self.assertEqual(len(self.client.get("/api/attachments").json()["attachments"]), 5)  # no stale cancel flag

    def test_listing_reports_progress_and_stops_cleanly_keeping_partial_rows(self):
        seen = []
        page = browser.list_attachments(self.messages, NO_RULES, progress=lambda done, total: seen.append((done, total)))
        self.assertEqual([done for done, _ in seen], [1, 2, 3, 4, 5])
        self.assertFalse(page["cancelled"])
        counter = []

        def stop():
            counter.append(1)
            return len(counter) > 2

        page = browser.list_attachments(self.messages, NO_RULES, should_stop=stop)
        self.assertTrue(page["cancelled"])
        self.assertEqual(page["count"], 2)  # partial results are kept
        self.assertIsNotNone(page["next_cursor"])  # and the rest can be loaded later
        rest = browser.list_attachments(self.messages, NO_RULES, cursor=page["next_cursor"])
        self.assertEqual(rest["count"], 3)

    def test_plan_progress_counts_and_cancel_keeps_partial_plan(self):
        operations = MagicMock()
        operations.optimize.return_value = {"estimated_bytes_saved": 5, "by_type": {"documents": 5}}
        seen = []
        plan = tools.batch_plan_ids(operations, ["a", "b", "c"], progress=lambda d, t: seen.append((d, t)))
        self.assertEqual(seen[-1], (3, 3))
        self.assertEqual(len(plan["candidates"]), 3)
        self.assertNotIn("cancelled", plan)
        flags = iter([False, False, True])
        plan = tools.batch_plan_ids(operations, ["a", "b", "c", "d"], should_stop=lambda: next(flags))
        self.assertTrue(plan["cancelled"])
        self.assertEqual((plan["checked"], plan["total"]), (2, 4))
        self.assertEqual(len(plan["candidates"]), 2)
        self.assertEqual(plan["estimated_bytes_saved"], 10)

    def test_endpoint_plan_is_cancelled_by_cancel_endpoint(self):
        results = []
        calls = []

        def optimize(message_id, *a, **kw):
            calls.append(message_id)
            if len(calls) == 1:  # the user presses Cancel while the plan is running
                results.append(self.client.get("/api/progress").json())
                results.append(self.client.post("/api/cleanup/cancel", json={}).json())
            return {"estimated_bytes_saved": 7, "by_type": {}}

        self.ops.optimize.side_effect = optimize
        plan = self.client.post("/api/cleanup/plan", json={}).json()
        self.assertEqual(results[0]["active"], True)
        self.assertEqual(results[0]["kind"], "plan")
        self.assertEqual(results[0]["total"], 5)
        self.assertTrue(results[1]["cancelled"])
        self.assertTrue(plan["cancelled"])
        self.assertEqual(len(plan["candidates"]), 1)  # what was checked before the cancel is kept
        self.assertEqual(self.client.get("/api/progress").json()["active"], False)
        again = self.client.post("/api/cleanup/plan", json={}).json()  # next plan is not poisoned
        self.assertNotIn("cancelled", again)
        self.assertEqual(len(again["candidates"]), 5)


class CommandLineTests(Base):
    def test_download_command_writes_a_new_zip_and_never_overwrites(self):
        import argparse
        from pathlib import Path

        from mailvault import cli

        store = {"m1": gmail_message("m1", [attachment("a.pdf", "application/pdf", 3),
                                            attachment("b.pdf", "application/pdf", 3, aid="a2")])}
        ops = fake_ops(FakeMessages({None: ([], None)}, store), {("m1", "att1"): b"abc", ("m1", "a2"): b"def"})
        target = Path(self.directory.name) / "out" / "files.zip"
        args = argparse.Namespace(destination=target, state=self.args.state,
                                  item=[cli.download_item("m1")])  # no part list: every attachment
        result = cli.download_zip(ops, args)
        self.assertEqual((result["files"], result["bytes"], result["changed_in_gmail"]), (2, 6, False))
        self.assertEqual(len(zipfile.ZipFile(target).namelist()), 3)
        self.assertEqual(list(self.args.state.glob("download-*.zip")), [])
        with self.assertRaises(ValueError):
            cli.download_zip(ops, args)  # existing file is never replaced
        self.assertEqual(cli.download_item("m1:1,2.0"), ("m1", [(1,), (2, 0)]))
        with self.assertRaises(argparse.ArgumentTypeError):
            cli.download_item("../x:1")


class CancelIsPerJobTests(ProgressAndCancelTests):
    def test_cancelling_one_job_does_not_stop_the_next(self):
        """A stale cancel flag stopped a new listing started right after a cancel."""
        import threading
        release, started = threading.Event(), threading.Event()
        real = self.messages.list

        def slow(**kw):
            started.set()
            release.wait(5)
            return real(**kw)
        self.messages.list = slow
        out = {}
        worker = threading.Thread(target=lambda: out.update(first=self.client.get("/api/attachments").json()))
        worker.start()
        started.wait(5)
        self.assertTrue(self.client.post("/api/cleanup/cancel", json={}).json()["cancelled"])
        self.messages.list = real
        second = self.client.get("/api/attachments").json()  # starts while the cancelled job is still running
        release.set()
        worker.join(10)
        self.assertFalse(second["cancelled"])
        self.assertEqual(len(second["attachments"]), 5)
        self.assertTrue(out["first"]["cancelled"])

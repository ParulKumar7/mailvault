import hashlib
import os
import re
from email.message import EmailMessage
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock, patch
from urllib.parse import unquote, urlparse

from mailvault import tools
from mailvault.gmail import operations as ops
from mailvault.gmail.mime import strip_attachments
from mailvault.gmail.operations import GmailOperations, parse
from mailvault.storage.archive import Archive
from mailvault.storage.journal import Journal
from mailvault.storage.store import LocalStore, sanitize_name
from tests.test_edge_recovery import ACCOUNT, MARK, FakeGmail


def sha(data):
    return hashlib.sha256(data).hexdigest()


def build(files, *, plain=True, html=False, nested=None):
    m = EmailMessage()
    m["From"] = "a@x.test"
    m["To"] = "me@example.test"
    m["Subject"] = "Links"
    m["Message-ID"] = "<l@x.test>"
    if plain:
        m.set_content("hello plain")
        if html:
            m.add_alternative("<html><body><p>hi</p></body></html>", subtype="html")
    else:
        m.set_content("<html><body><p>hi</p></body></html>", subtype="html")
    if nested is not None:
        m.add_attachment(nested)
    for name, data in files:
        m.add_attachment(data, maintype="application", subtype="octet-stream", filename=name)
    return m.as_bytes()


def body_text(raw, kind):
    return parse(raw).get_body(preferencelist=(kind,)).get_content()


def path_of(url):
    return Path(unquote(urlparse(url).path.lstrip("/")))


class StoreTests(TestCase):
    def setUp(self):
        self._t = TemporaryDirectory()
        self.addCleanup(self._t.cleanup)
        self.store = LocalStore(Path(self._t.name) / "att")

    def put(self, name, data=b"data"):
        return self.store.put(name, data, sha(data))

    def test_odd_names_stay_inside_root_and_round_trip(self):
        names = ["रिपोर्ट é.bin", "a b  c.txt", "..", "../../evil.txt", "a/b", "a\\b", "con.txt", "CON", "nul",
                 "x" * 300 + ".pdf", "", "   ", "trailing. ", 'q"<>|?*:.txt', "a#b%c&d.txt", "\x00bad\x1f.txt"]
        for name in names:
            path = path_of(self.put(name))
            self.assertTrue(path.is_file(), name)
            self.assertEqual(path.read_bytes(), b"data")
            self.assertEqual(path.resolve().parent.parent, self.store.root, name)
            self.assertLessEqual(len(path.name), 64 + 1 + 120, name)
            self.assertNotRegex(path.name[65:], r'[<>:"/\\|?*]')
            self.assertFalse(path.name.endswith((" ", ".")))
        self.assertTrue(sanitize_name("x" * 300 + ".pdf").endswith(".pdf"))
        self.assertEqual(sanitize_name(""), "attachment")
        self.assertEqual(sanitize_name("con.txt"), "_con.txt")
        self.assertNotIn("..", sanitize_name("a..b"))

    def test_url_is_percent_encoded(self):
        url = self.put("a#b%c&d e.txt")
        self.assertTrue(url.startswith("file:///"))
        tail = url.rsplit("/", 1)[1]
        for token in ("%23", "%25", "%26", "%20"):
            self.assertIn(token, tail)
        self.assertNotRegex(tail, r"[#& ]")
        self.assertEqual(unquote(tail), f"{sha(b'data')}-a#b%c&d e.txt")

    def test_idempotent_and_deduplicated(self):
        first = self.put("one.bin", b"same")
        path = path_of(first)
        stamp = path.stat().st_mtime_ns
        self.assertEqual(self.put("one.bin", b"same"), first)
        self.assertEqual(path.stat().st_mtime_ns, stamp)  # not rewritten
        self.assertEqual(len([p for p in self.store.root.rglob("*") if p.is_file()]), 1)

    def test_no_temp_files_left(self):
        self.put("a.bin")
        self.assertFalse(list(self.store.root.rglob(".tmp-*")))

    def test_wrong_hash_rejected(self):
        with self.assertRaises(ValueError):
            self.store.put("a", b"x", sha(b"y"))

    def test_tampered_file_detected_and_repaired(self):
        self.put("a.bin")
        path = self.store.path("a.bin", sha(b"data"))
        self.assertTrue(self.store.verify("a.bin", sha(b"data")))
        path.write_bytes(b"evil")
        self.assertFalse(self.store.verify("a.bin", sha(b"data")))
        self.put("a.bin")
        self.assertEqual(path.read_bytes(), b"data")

    def test_write_failure_leaves_nothing(self):
        with patch("os.fsync", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OSError):
                self.put("a.bin")
        self.assertFalse(self.store.verify("a.bin", sha(b"data")))
        self.assertFalse(list(self.store.root.rglob(".tmp-*")))

    def test_corrupt_write_is_caught(self):
        real = os.replace

        def corrupt(src, dst):
            Path(src).write_bytes(b"corrupt")
            real(src, dst)
        with patch("os.replace", corrupt):
            with self.assertRaises(OSError):
                self.put("a.bin")


class StripLinkTests(TestCase):
    def setUp(self):
        self._t = TemporaryDirectory()
        self.addCleanup(self._t.cleanup)
        self.store = LocalStore(Path(self._t.name) / "att")

    def strip(self, raw, **kw):
        collected = []
        return strip_attachments(raw, links=self.store.url, collected=collected, **kw), collected

    def test_plain_only(self):
        raw = build([("r.pdf", b"x" * 100)])
        out, collected = self.strip(raw)
        text = body_text(out, "plain")
        url = self.store.url("r.pdf", sha(b"x" * 100))
        self.assertIn("- r.pdf (100 B)", text)
        self.assertIn(f"  {url}", text)
        self.assertNotIn("SHA-256", text)
        self.assertNotIn("MailVault", text)
        self.assertEqual(collected, [("r.pdf", b"x" * 100, sha(b"x" * 100))])
        self.assertEqual([p.get_filename() for p in parse(out).walk() if p.get_filename()], [])

    def test_html_only(self):
        out, _ = self.strip(build([("<b>&\"x'.pdf", b"x" * 10)], plain=False))
        html = body_text(out, "html")
        self.assertIn("&lt;b&gt;&amp;&quot;x", html)
        self.assertNotIn("<b>&", html)
        self.assertRegex(html, r'<a href="file:///[^"]+">[^<]+</a> <span[^>]*>\(10 B\)</span><br><small>file:///[^<]+</small></div></div></body>')
        self.assertTrue(html.rstrip().endswith("</html>"))

    def test_html_without_body_tag_appends(self):
        m = EmailMessage()
        m.set_content("<p>frag</p>", subtype="html")
        m.add_attachment(b"z" * 5, maintype="application", subtype="pdf", filename="f.pdf")
        out, _ = self.strip(m.as_bytes())
        self.assertTrue(body_text(out, "html").rstrip().endswith("</div></div>"))

    def test_alternative_gets_both(self):
        out, _ = self.strip(build([("r.pdf", b"q" * 9)], html=True))
        self.assertIn("  file:///", body_text(out, "plain"))
        self.assertIn('<a href="file:///', body_text(out, "html"))
        self.assertIn("<p>hi</p>", body_text(out, "html"))

    def test_nested_forwarded_message_stays(self):
        inner = EmailMessage()
        inner.set_content("inner")
        inner.add_attachment(b"q" * 40, maintype="application", subtype="octet-stream", filename="inner.bin")
        out, collected = self.strip(build([("outer.bin", b"w" * 40)], nested=inner))
        self.assertEqual([c[0] for c in collected], ["attachment", "outer.bin"])
        forwarded = collected[0][1]
        self.assertIn(b"inner.bin", forwarded)  # the stored file holds the whole forwarded message
        self.assertEqual(collected[0][2], sha(forwarded))

    def test_duplicates_and_many_attachments(self):
        files = [("same.bin", b"s" * 20), ("same.bin", b"s" * 20), ("same.bin", b"t" * 20)]
        files += [(f"f{i}.bin", bytes([i]) * 30 + b"!") for i in range(30)]
        out, collected = self.strip(build(files))
        self.assertEqual(body_text(out, "plain").count("  file:///"), 33)
        self.assertEqual(len(collected), 33)

    def test_text_round_trip(self):
        name = "ü #1 %20&.pdf"
        data = b"d" * 33
        out, _ = self.strip(build([(name, data)]))
        m = re.search(r"- (.+) \((.+)\)\r?\n  (\S+)", body_text(out, "plain"))
        self.assertEqual((m[1], m[2]), (name, "33 B"))
        self.assertEqual(path_of(m[3]).name, f"{sha(data)}-{sanitize_name(name)}")

    def test_dict_links_and_missing_link(self):
        raw = build([("a.bin", b"a" * 8)])
        out = strip_attachments(raw, links={sha(b"a" * 8): "http://example.test/a"})
        self.assertIn("  http://example.test/a", body_text(out, "plain"))
        with self.assertRaises(ValueError):
            strip_attachments(raw, links={})

    def test_disabled_is_byte_identical(self):
        raw = build([("a.bin", b"a" * 8)])
        self.assertEqual(strip_attachments(raw, note=True, links=None), strip_attachments(raw, note=True))
        self.assertEqual(strip_attachments(raw), strip_attachments(raw, links=None, collected=[]))
        with self.assertRaisesRegex(ValueError, "plain-text body"):
            strip_attachments(build([("a.bin", b"a" * 8)], plain=False), note=True)


class OperationLinkTests(TestCase):
    def setUp(self):
        self._t = TemporaryDirectory()
        self.addCleanup(self._t.cleanup)
        root = Path(self._t.name)
        self.gmail = FakeGmail()
        self.archive = Archive(root / "arch", ACCOUNT)
        self.journal = Journal(root / "ops.db")
        self.store_root = root / "attachments"
        self.ops = GmailOperations(self.gmail, self.archive, self.journal, store_root=self.store_root)
        p = patch.object(ops, "sleep", lambda s: None)
        p.start()
        self.addCleanup(p.stop)

    def add(self, files, **kw):
        return self.gmail.add(build(files, **kw))

    def copies(self):
        return [k for k, m in self.gmail.msgs.items() if MARK in m["raw"]]

    def trashed(self, mid):
        return "TRASH" in self.gmail.msgs[mid]["labelIds"]

    def stored(self):
        return [p for p in self.store_root.rglob("*") if p.is_file()]

    def test_full_flow_12mib_and_undo(self):
        data = os.urandom(12 * 1024 * 1024)
        mid = self.add([("big.bin", data)], html=True)
        preview = self.ops.optimize(mid, links=True)
        self.assertGreater(preview["estimated_bytes_saved"], 11_000_000)
        self.assertFalse(self.store_root.exists())  # a preview writes nothing
        done = self.ops.optimize(mid, apply=True, links=True)
        self.assertEqual(done["state"], "complete")
        self.assertTrue(self.trashed(mid))
        stored = self.stored()
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0].read_bytes(), data)
        copy = parse(self.gmail.msgs[self.copies()[0]]["raw"])
        self.assertIn(stored[0].resolve().as_uri(), body_text(copy.as_bytes(), "plain"))
        self.assertEqual(self.journal.get(done["id"], ACCOUNT)["details"]["link_store"], str(self.store_root.resolve()))
        self.ops.undo(done["id"], apply=True)  # restore path is unchanged
        self.assertFalse(self.trashed(mid))

    def test_same_bytes_in_two_mails_stored_once(self):
        a = self.add([("x.bin", b"Z" * 500)])
        b = self.add([("x.bin", b"Z" * 500)])
        self.ops.optimize(a, apply=True, links=True)
        stamp = self.stored()[0].stat().st_mtime_ns
        self.ops.optimize(b, apply=True, links=True)
        self.assertEqual(len(self.stored()), 1)
        self.assertEqual(self.stored()[0].stat().st_mtime_ns, stamp)

    def test_odd_names_through_operation(self):
        files = [("../../x.txt", b"1" * 10), ("con.txt", b"2" * 10), ("", b"3" * 10), ("a/b", b"4" * 10),
                 ("n" * 300, b"5" * 10), ("ü #.bin", b"6" * 10)]
        done = self.ops.optimize(self.add(files), apply=True, links=True)
        self.assertEqual(done["state"], "complete")
        self.assertEqual(len(self.stored()), 6)
        for p in self.stored():
            self.assertEqual(p.resolve().parent.parent, self.store_root.resolve())

    def test_write_failure_never_trashes_original(self):
        mid = self.add([("a.bin", b"A" * 100)])
        with patch.object(LocalStore, "put", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OSError):
                self.ops.optimize(mid, apply=True, links=True)
        self.assertFalse(self.trashed(mid))
        self.assertEqual(self.copies(), [])
        self.assertEqual(self.journal.pending(ACCOUNT), [])

    def test_failure_on_resume_keeps_original_and_can_retry(self):
        mid = self.add([("a.bin", b"A" * 100)])
        real = LocalStore.put
        calls = {"n": 0}

        def flaky(store, *a):
            calls["n"] += 1
            if calls["n"] == 2:  # first put (in optimize) works; the re-verify in run() fails
                raise OSError(28, "disk full")
            return real(store, *a)
        with patch.object(LocalStore, "put", flaky):
            with self.assertRaises(OSError):
                self.ops.optimize(mid, apply=True, links=True)
        self.assertFalse(self.trashed(mid))
        self.assertEqual(self.copies(), [])
        done = self.ops.run(self.journal.pending(ACCOUNT)[0]["id"])
        self.assertEqual(done["state"], "complete")
        self.assertTrue(self.trashed(mid))

    def test_tampered_store_repaired_on_resume(self):
        mid = self.add([("a.bin", b"A" * 100)])
        with patch.object(GmailOperations, "_insert", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.ops.optimize(mid, apply=True, links=True)
        self.stored()[0].write_bytes(b"tampered")
        self.ops.run(self.journal.pending(ACCOUNT)[0]["id"], retry_insert=True)
        self.assertEqual(self.stored()[0].read_bytes(), b"A" * 100)

    def test_resume_after_crash_gives_identical_copy(self):
        mid = self.add([("a b#.bin", b"A" * 100)], html=True)
        with patch.object(GmailOperations, "_insert", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.ops.optimize(mid, apply=True, links=True)
        self.assertFalse(self.trashed(mid))
        elsewhere = Path(self._t.name) / "elsewhere"
        self.ops.store_root = elsewhere  # the journaled root must win
        pending = self.journal.pending(ACCOUNT)[0]
        done = self.ops.run(pending["id"], retry_insert=True)
        self.assertEqual(done["state"], "complete")
        self.assertFalse(elsewhere.exists())
        copy = self.gmail.msgs[self.copies()[0]]["raw"]
        self.assertEqual(copy, self.ops._expected_copy(self.journal.get(pending["id"], ACCOUNT)))

    def test_links_disabled_unchanged(self):
        mid = self.add([("a.bin", b"A" * 100)])
        done = self.ops.optimize(mid, apply=True, note=True)
        self.assertNotIn("link_store", self.journal.get(done["id"], ACCOUNT)["details"])
        self.assertFalse(self.store_root.exists())
        self.assertNotIn(b"Link:", self.gmail.msgs[self.copies()[0]]["raw"])

    def test_links_without_store_refused(self):
        plain = GmailOperations(self.gmail, self.archive, self.journal)
        with self.assertRaises(ValueError):
            plain.optimize(self.add([("a.bin", b"A" * 100)]), links=True)

    def test_html_only_works_with_links_only(self):
        mid = self.add([("a.bin", b"A" * 100)], plain=False)
        with self.assertRaisesRegex(ValueError, "plain-text body"):
            self.ops.optimize(mid, note=True)
        self.assertEqual(self.ops.optimize(mid, apply=True, links=True)["state"], "complete")


class ToolsLinkTests(TestCase):
    def test_plan_passes_links_and_no_silent_fallback(self):
        def optimize(mid, **kw):
            if mid == "nobody":
                raise ValueError("A link list needs a text or HTML body in the message.")
            return {"message_id": mid, "estimated_bytes_saved": 5}
        operations = MagicMock()
        operations.optimize.side_effect = optimize
        plan = tools.batch_plan_ids(operations, ["ok", "nobody"], 0, False, None, True)
        self.assertEqual([c["message_id"] for c in plan["candidates"]], ["ok"])
        self.assertEqual([s["id"] for s in plan["skipped"]], ["nobody"])
        self.assertTrue(plan["candidates"][0]["note"])
        self.assertTrue(operations.optimize.call_args_list[0].kwargs["links"])


class CompactDriveLookTests(TestCase):
    def test_web_links_look_like_plain_attachments_without_noise(self):
        raw = build([("report.pdf", b"x" * 2500)], html=True)
        out = strip_attachments(raw, links=lambda name, digest: "https://drive.google.com/file/d/abc/view")
        html, plain = body_text(out, "html"), body_text(out, "plain")
        self.assertIn('<a href="https://drive.google.com/file/d/abc/view">report.pdf</a>', html)
        self.assertIn("2.5 KB", html)
        for text in (html, plain):
            self.assertNotIn("MailVault", text)
            self.assertNotIn("SHA-256", text)
        self.assertNotIn("<small>", html)  # no repeated raw address under a Drive link
        self.assertIn("- report.pdf (2.5 KB)\r\n  https://drive.google.com/file/d/abc/view", plain)

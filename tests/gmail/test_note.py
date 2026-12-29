"""The note that lists removed attachments."""

import json
import sqlite3
from contextlib import closing
from email.message import EmailMessage
from unittest.mock import patch

from mailvault.gmail import operations
from mailvault.gmail.mime import strip_attachments
from mailvault.gmail.operations import decode, parse
from tests.fakes import RecoveryBase


def mail(html="<html><body><p>Hello</p></body></html>", plain="Hello", name="photos & plans.zip"):
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = "a@x.test", "me@example.test", "Photos"
    message["Message-ID"] = "<note@x.test>"
    if plain is None:
        message.set_content(html, subtype="html")
    else:
        message.set_content(plain)
        if html is not None:
            message.add_alternative(html, subtype="html")
    message.add_attachment(b"Z" * 5000, maintype="application", subtype="zip", filename=name)
    return message.as_bytes()


def body(raw, kind):
    return parse(raw).get_body((kind,)).get_content()


class NoteTests(RecoveryBase):
    def optimized(self, raw):
        mid = self.gmail.add(raw, thread="note")
        done = self.ops.optimize(mid, apply=True, note=True)
        self.assertEqual(done["state"], "complete")
        return mid, done, decode({"raw": self.gmail.get("me", done["details"]["candidate_id"]).execute()["raw"]})

    def test_note_is_in_both_bodies(self):
        _, _, copy = self.optimized(mail())
        html = body(copy, "html")
        self.assertIn("photos &amp; plans.zip", html)
        self.assertIn("5.0 KB", html)
        self.assertLess(html.index("removed by MailVault"), html.index("</body>"))
        self.assertIn("photos & plans.zip", body(copy, "plain"))

    def test_html_only_mail_gets_the_note(self):
        self.assertIn("removed by MailVault", body(self.optimized(mail(plain=None))[2], "html"))

    def test_plain_only_mail_stays_plain(self):
        copy = self.optimized(mail(html=None))[2]
        self.assertIsNone(parse(copy).get_body(("html",)))

    def test_file_names_are_escaped(self):
        html = body(self.optimized(mail(name="<img src=x>.zip"))[2], "html")
        self.assertNotIn("<img", html)

    def test_unreadable_html_keeps_the_plain_note(self):
        raw = mail(html="<p>caf\u00e9</p>").replace(b'text/html; charset="utf-8"', b'text/html; charset="us-ascii"')
        copy = strip_attachments(raw, note=True, html_note=True)
        self.assertIn("removed these attachments", body(copy, "plain"))
        self.assertNotIn(b"Attachments removed by MailVault", copy)

    def test_undo_works_for_new_notes(self):
        mid, done, _ = self.optimized(mail())
        self.assertEqual(self.ops.undo(done["id"], apply=True)["state"], "undone")
        self.assertNotIn("TRASH", self.gmail.msgs[mid]["labelIds"])

    def test_undo_works_for_copies_made_before_the_html_note(self):
        old = lambda *args, **options: strip_attachments(*args, **{**options, "html_note": False})  # noqa: E731
        with patch.object(operations, "strip_attachments", old):
            mid, done, copy = self.optimized(mail())
        self.assertNotIn("removed by MailVault", body(copy, "html"))
        with self.assertRaises(ValueError):  # compared with the new format
            self.ops.undo(done["id"], apply=True)
        with closing(sqlite3.connect(self.journal.path)) as database:
            stored = json.loads(database.execute("SELECT details FROM operations WHERE id = ?", (done["id"],)).fetchone()[0])
            del stored["html_note"]
            database.execute("UPDATE operations SET details = ? WHERE id = ?", (json.dumps(stored), done["id"]))
            database.commit()
        self.assertEqual(self.ops.undo(done["id"], apply=True)["state"], "undone")
        self.assertNotIn("TRASH", self.gmail.msgs[mid]["labelIds"])

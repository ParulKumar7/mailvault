"""Rebuildable SQLite search index for verified EML backups."""

from contextlib import closing
from datetime import datetime, timezone
import json
import os
import sqlite3

from mailvault.gmail.mime import attachment_like
from mailvault.gmail.operations import parse


def attachment_parts(part, path=()):
    if attachment_like(part.get_content_disposition(), part.get_filename(), part.get_content_type()):
        yield path, part
    elif part.is_multipart() and part.get_content_maintype() == "multipart":
        for index, child in enumerate(part.iter_parts()):
            yield from attachment_parts(child, (*path, index))


def attachment_bytes(part):
    if part.get_content_type() == "message/rfc822" and part.is_multipart():
        return part.get_payload()[0].as_bytes()
    data = part.get_payload(decode=True)
    if data is None:
        raise ValueError("This attachment has no exportable decoded payload.")
    return data


def describe_attachments(message):
    return [{"path": ".".join(map(str, path)), "filename": part.get_filename() or "",
             "type": part.get_content_type()}
            for path, part in attachment_parts(message)]


class ArchiveIndex:
    def __init__(self, path, archive):
        self.path = path
        self.archive = archive

    def connect(self):
        database = sqlite3.connect(self.path, timeout=30)
        database.row_factory = sqlite3.Row
        database.execute("""
            CREATE TABLE IF NOT EXISTS archived_messages (
                account TEXT NOT NULL,
                message_id TEXT NOT NULL,
                sender TEXT NOT NULL,
                subject TEXT NOT NULL,
                message_date TEXT NOT NULL,
                size INTEGER NOT NULL,
                attachments TEXT NOT NULL,
                PRIMARY KEY (account, message_id)
            )
        """)
        return database

    def _entry(self, message_id):
        try:  # cheap pre-check: MailVault's own stripped copy (kept only so a restore can be undone) is flagged
            flagged = json.loads((self.archive.path(message_id) / "manifest.json").read_text(encoding="utf-8"))
            if flagged.get("gmail", {}).get("mailvault_copy"):
                return None
        except (OSError, ValueError, AttributeError):
            pass
        raw, manifest = self.archive.read(message_id)
        message = parse(raw)
        timestamp = manifest["gmail"].get("internalDate")
        day = (datetime.fromtimestamp(int(timestamp) / 1000, timezone.utc).date().isoformat()
               if timestamp is not None else "")
        return (self.archive.account, message_id, str(message["From"] or ""),
                str(message["Subject"] or ""), day, len(raw),
                json.dumps(describe_attachments(message), ensure_ascii=False))

    def _archived_ids(self):
        return [path.parent.name for path in sorted(self.archive.directory.glob("*/manifest.json"))
                if not path.parent.name.startswith(".")]

    def sync(self):
        """Index originals archived since the last look (a removal adds one), so Restore never needs a manual
        rebuild. Messages that cannot be read are skipped here; Rebuild index reports them."""
        with closing(self.connect()) as database:
            known = {row[0] for row in database.execute(
                "SELECT message_id FROM archived_messages WHERE account = ?", (self.archive.account,))}
        fresh = []
        try:  # one directory listing; known ids are skipped without touching their files
            with os.scandir(self.archive.directory) as listing:
                names = sorted(entry.name for entry in listing if entry.is_dir() and not entry.name.startswith("."))
        except OSError:
            names = []
        for message_id in names:
            if message_id in known:
                continue
            try:
                entry = self._entry(message_id)
                if entry:
                    fresh.append(entry)
            except (OSError, ValueError, KeyError, OverflowError):
                continue
        if fresh:
            with closing(self.connect()) as database, database:
                database.executemany("INSERT OR REPLACE INTO archived_messages VALUES (?, ?, ?, ?, ?, ?, ?)", fresh)
        return len(fresh)

    def rebuild(self):
        entries, failures = [], []
        for message_id in self._archived_ids():
            try:
                entry = self._entry(message_id)
                if entry:
                    entries.append(entry)
            except (OSError, ValueError, KeyError, OverflowError) as error:
                failures.append({"id": message_id, "error": type(error).__name__})
        if failures:
            return {"indexed": 0, "failures": failures}
        with closing(self.connect()) as database, database:
            database.execute("DELETE FROM archived_messages WHERE account = ?", (self.archive.account,))
            database.executemany("INSERT INTO archived_messages VALUES (?, ?, ?, ?, ?, ?, ?)", entries)
        return {"indexed": len(entries), "failures": []}

    def search(self, *, sender="", subject="", date="", attachment=""):
        with closing(self.connect()) as database:
            rows = database.execute(
                """SELECT message_id, sender, subject, message_date, size, attachments
                   FROM archived_messages WHERE account = ?
                   ORDER BY message_date DESC, message_id""",
                (self.archive.account,),
            ).fetchall()
        matches = []
        for row in rows:
            names = json.loads(row["attachments"])
            if (sender.casefold() in row["sender"].casefold()
                    and subject.casefold() in row["subject"].casefold()
                    and row["message_date"].startswith(date)
                    and (not attachment or any(attachment.casefold() in item["filename"].casefold()
                                               for item in names))):
                matches.append(dict(row) | {"attachments": names})
        return matches

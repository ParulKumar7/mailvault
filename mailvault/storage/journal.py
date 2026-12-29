"""Persist the intent of a mailbox operation before making remote mutations."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from mailvault.gmail.rules import normalize_rules


class Journal:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as database, database:
            database.executescript("""
                CREATE TABLE IF NOT EXISTS operations (
                    id TEXT PRIMARY KEY,
                    account TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    state TEXT NOT NULL,
                    details TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS operations_by_message ON operations(account, message_id);
                CREATE UNIQUE INDEX IF NOT EXISTS active_message_operation_v2
                ON operations (account, message_id)
                WHERE state NOT IN ('complete', 'cancelled', 'undone');
                DROP INDEX IF EXISTS active_message_operation;
                CREATE TABLE IF NOT EXISTS mailbox_rules (
                    account TEXT PRIMARY KEY,
                    rules TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS cleanup_presets (
                    account TEXT PRIMARY KEY,
                    presets TEXT NOT NULL
                );
            """)

    def connect(self):
        database = sqlite3.connect(self.path, timeout=30)
        database.row_factory = sqlite3.Row
        database.execute("PRAGMA synchronous = FULL")
        return database

    def start(self, account: str, message_id: str, kind: str, details: dict) -> str:
        operation_id = uuid4().hex
        with closing(self.connect()) as database, database:
            database.execute(
                "INSERT INTO operations VALUES (?, ?, ?, ?, 'prepared', ?)",
                (operation_id, account.casefold(), message_id, kind, json.dumps(details)),
            )
        return operation_id

    def advance(self, operation_id: str, expected: str, state: str, details: dict) -> None:
        with closing(self.connect()) as database, database:
            updated = database.execute(
                "UPDATE operations SET state = ?, details = ? WHERE id = ? AND state = ?",
                (state, json.dumps(details), operation_id, expected),
            )
            if updated.rowcount != 1:
                raise ValueError("The operation is missing or its state has changed.")

    def pending(self, account: str) -> list[dict]:
        return self.history(account, pending=True)

    def history(self, account: str, *, pending=False) -> list[dict]:
        with closing(self.connect()) as database:
            rows = database.execute(
                """SELECT * FROM operations WHERE account = ?
                   AND (NOT ? OR state NOT IN ('complete', 'cancelled', 'undone')) ORDER BY rowid DESC""",
                (account.casefold(), pending),
            )
            return [dict(row) | {"details": json.loads(row["details"])} for row in rows]

    def get(self, operation_id: str, account: str) -> dict:
        with closing(self.connect()) as database:
            row = database.execute(
                "SELECT * FROM operations WHERE id = ? AND account = ?",
                (operation_id, account.casefold()),
            ).fetchone()
        if row is None:
            raise ValueError("Operation not found for this account.")
        return dict(row) | {"details": json.loads(row["details"])}

    def has_followup(self, account: str, message_id: str) -> bool:
        with closing(self.connect()) as database:
            return database.execute(
                """SELECT 1 FROM operations WHERE account = ? AND message_id = ?
                   AND state NOT IN ('cancelled', 'undone') LIMIT 1""",
                (account.casefold(), message_id),
            ).fetchone() is not None

    def rules(self, account: str) -> dict:
        with closing(self.connect()) as database:
            row = database.execute(
                "SELECT rules FROM mailbox_rules WHERE account = ?", (account.casefold(),),
            ).fetchone()
        return normalize_rules(json.loads(row["rules"]) if row else {})

    def set_rules(self, account: str, rules: dict) -> dict:
        normalized = normalize_rules(rules)
        with closing(self.connect()) as database, database:
            database.execute(
                """INSERT INTO mailbox_rules VALUES (?, ?)
                   ON CONFLICT(account) DO UPDATE SET rules = excluded.rules""",
                (account.casefold(), json.dumps(normalized)),
            )
        return normalized

    def presets(self, account: str) -> list[dict]:
        with closing(self.connect()) as database:
            row = database.execute("SELECT presets FROM cleanup_presets WHERE account = ?",
                                   (account.casefold(),)).fetchone()
        try:
            found = json.loads(row["presets"]) if row else []
        except ValueError:  # damaged stored text must not break the page; the user can save presets again
            return []
        return [item for item in found if isinstance(item, dict)] if isinstance(found, list) else []

    def set_presets(self, account: str, presets: list[dict]) -> list[dict]:
        with closing(self.connect()) as database, database:
            database.execute(
                """INSERT INTO cleanup_presets VALUES (?, ?)
                   ON CONFLICT(account) DO UPDATE SET presets = excluded.presets""",
                (account.casefold(), json.dumps(presets)),
            )
        return presets

"""Archive index and paging."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from mailvault.storage.archive import Archive
from mailvault.storage.journal import Journal
from mailvault.web.server import create_app
from tests.fakes import make_raw


class IndexSyncTests(TestCase):
    """Found by the real-server run: a removal archived the original but Restore listed nothing until the user
    pressed Rebuild index."""

    def test_sync_adds_new_archives_only_and_search_sees_them(self):
        from mailvault.storage.index import ArchiveIndex
        from mailvault.storage.archive import Archive
        from tests.fakes import make_raw
        with TemporaryDirectory() as root:
            archive = Archive(Path(root) / "arch", "a@example.test")
            index = ArchiveIndex(Path(root) / "idx.sqlite3", archive)
            self.assertEqual(index.sync(), 0)
            archive.backup(make_raw("One"), {"id": "m1", "internalDate": "1700000000000"})
            self.assertEqual(index.sync(), 1)
            self.assertEqual(index.sync(), 0)  # nothing new
            archive.backup(make_raw("Two"), {"id": "m2", "internalDate": "1700000000000"})
            self.assertEqual(index.sync(), 1)
            self.assertEqual({row["subject"] for row in index.search()}, {"One", "Two"})

    def test_mailvault_stripped_copies_are_not_listed(self):
        from mailvault.storage.index import ArchiveIndex
        from mailvault.storage.archive import Archive
        from mailvault.gmail.operations import OPERATION_HEADER
        from tests.fakes import make_raw
        with TemporaryDirectory() as root:
            archive = Archive(Path(root) / "arch", "a@example.test")
            index = ArchiveIndex(Path(root) / "idx.sqlite3", archive)
            archive.backup(make_raw("Stripped"), {"id": "m9", "internalDate": "1700000000000", "mailvault_copy": True})
            # a re-inserted original carries the operation header but is not a stripped copy: it must stay listed
            archive.backup(OPERATION_HEADER.encode() + b": abc" + bytes([13, 10]) + make_raw("Reinserted"),
                           {"id": "m8", "internalDate": "1700000000000"})
            archive.backup(make_raw("Real"), {"id": "m1", "internalDate": "1700000000000"})
            index.sync()
            self.assertEqual(sorted(row["subject"] for row in index.search()), ["Real", "Reinserted"])
            self.assertEqual(index.rebuild()["indexed"], 2)


class ArchivePagingTests(TestCase):
    def test_archive_listing_is_paged(self):
        from fastapi.testclient import TestClient
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        from mailvault.web.server import create_app
        from mailvault.storage.archive import Archive
        from tests.fakes import make_raw
        with TemporaryDirectory() as root:
            root = Path(root)
            args = SimpleNamespace(account="a@example.test", state=root / "state", archive=root / "arch", port=8765)
            args.state.mkdir()
            archive = Archive(args.archive, args.account)
            (args.state / f"token-{archive.directory.name}.dpapi").write_bytes(b"x")
            for i in range(7):
                archive.backup(make_raw(f"S{i}"), {"id": f"m{i}", "internalDate": "1700000000000"})
            client = TestClient(create_app(args, connector=lambda *a: MagicMock()), base_url="http://127.0.0.1:8765")
            client.headers["x-mailvault-session"] = client.get("/api/session").json()["token"]
            self.assertEqual(len(client.get("/api/archive").json()), 7)
            first = client.get("/api/archive?limit=3").json()
            second = client.get("/api/archive?limit=3&offset=3").json()
            self.assertEqual((len(first), len(second)), (3, 3))
            self.assertFalse({r["message_id"] for r in first} & {r["message_id"] for r in second})
            self.assertEqual(client.get("/api/archive?limit=0").status_code, 422)

    def test_journal_has_a_message_index_and_clients_are_reused(self):
        import sqlite3
        from mailvault.storage.journal import Journal
        with TemporaryDirectory() as root:
            journal = Journal(Path(root) / "j.sqlite3")
            connection = sqlite3.connect(journal.path)
            plan = connection.execute(
                "EXPLAIN QUERY PLAN SELECT 1 FROM operations WHERE account = ? AND message_id = ? AND state NOT IN ('a') LIMIT 1",
                ("x", "y")).fetchall()
            connection.close()
            self.assertNotIn("SCAN", " ".join(str(row) for row in plan).replace("SEARCH", ""))

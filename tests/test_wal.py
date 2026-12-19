import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pyrsisto import Storage
from pyrsisto.access import grant, issue_token
from pyrsisto.backend import wal_supported
from pyrsisto.service import Server


class JournalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "storage"

    def test_versions(self):
        for version in [(3, 44, 5), (3, 48, 0), (3, 50, 6), (3, 51, 2)]:
            self.assertFalse(wal_supported(version))
        for version in [(3, 44, 6), (3, 50, 7), (3, 51, 3), (3, 55, 0)]:
            self.assertTrue(wal_supported(version))

    def test_unsupported_runtime(self):
        with patch.object(sqlite3, "sqlite_version_info", (3, 51, 2)):
            with self.assertRaisesRegex(RuntimeError, "WAL-reset"):
                Storage(self.path, journal_mode="wal")
            self.assertFalse(self.path.exists())
            with Storage(self.path) as db:
                db.marker = 1
                db._db.execute("PRAGMA journal_mode=WAL").fetchone()
            for options in ({}, {"readonly": True}, {"journal_mode": "delete"}):
                with self.assertRaisesRegex(RuntimeError, "WAL-reset"):
                    Storage(self.path, **options)

    def test_invalid_mode(self):
        with self.assertRaises(ValueError):
            Storage(self.path, journal_mode="off")
        self.assertFalse(self.path.exists())
        with self.assertRaises(ValueError):
            Storage(journal_mode="delete")


@unittest.skipUnless(wal_supported(sqlite3.sqlite_version_info), "requires fixed SQLite")
class WalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "storage"

    def test_convert_preserve_and_reverse(self):
        with Storage(self.path) as db:
            db.value = 10
        with Storage(self.path, journal_mode="wal") as db:
            for key, expected in (("journal_mode", "wal"), ("synchronous", 3),
                                  ("fullfsync", 1), ("wal_autocheckpoint", 1000)):
                self.assertEqual(db._db.execute("PRAGMA " + key).fetchone()[0], expected)
            with Storage(self.path, readonly=True) as reader:
                reader._db.execute("BEGIN")
                self.assertEqual(reader.value, 10)
                db.value += 1
                self.assertEqual(reader.value, 10)
                reader._db.commit()
                self.assertEqual(reader.value, 11)
        with Storage(self.path) as db:
            self.assertEqual(db._db.execute("PRAGMA journal_mode").fetchone(), ("wal",))
        with self.assertRaises(ValueError):
            Storage(self.path, readonly=True, journal_mode="delete")
        with Storage(self.path, journal_mode="delete") as db:
            self.assertEqual(db.value, 11)
            self.assertEqual(db._db.execute("PRAGMA journal_mode").fetchone(), ("delete",))
            db.check_integrity()

    def test_foreign_database_unchanged(self):
        with Storage(self.path) as db:
            db._db.execute("PRAGMA application_id=1")
        with self.assertRaises(ValueError):
            Storage(self.path, journal_mode="wal")
        conn = sqlite3.connect(self.path)
        try:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone(), ("delete",))
        finally:
            conn.close()

    def test_pool_and_restart(self):
        with Storage(self.path, journal_mode="wal") as db:
            db.value = 123
            token = issue_token(db, "tester")
            grant(db, db, "read", user="tester")
        for mode in ("wal", None):
            with Server(self.path, self.path.with_suffix(".sock"), journal_mode=mode) as server:
                for db in server.connections:
                    self.assertEqual(db._db.execute("PRAGMA journal_mode").fetchone(), ("wal",))
                reply = server.run_batch(token, [["get", ["value"]]])
                self.assertEqual(json.loads(reply), {"ok": [123]})

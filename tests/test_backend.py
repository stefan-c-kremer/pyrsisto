import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from pyrsisto import Storage


class BackendTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "store.sqlite3"

    def test_crash_recovery_after_dirty_page_spill(self):
        # Exit with a live journal and more dirty pages than fit in the cache.
        child = """
import os, sys
from pyrsisto import Storage
db = Storage(sys.argv[1])
with db.transaction():
    db.marker = 'committed'
    db.data = db.List()
    db.data.append(42)
db._db.execute('PRAGMA cache_size=8')
with db.transaction():
    db.marker = 'incomplete'
    db.data.append(99)
    for i in range(200):
        db[str(i)] = 'x' * 8192
    os._exit(73)
"""
        result = subprocess.run(
            [sys.executable, "-B", "-c", child, str(self.path)],
            cwd=Path(__file__).resolve().parents[1], timeout=30,
        )
        self.assertEqual(result.returncode, 73)
        journal = Path(str(self.path) + "-journal")
        self.assertGreater(journal.stat().st_size, 512)
        self.assertGreater(self.path.stat().st_size, 500000)
        with Storage(self.path) as db:
            db.check_integrity()
            self.assertEqual(db.marker, "committed")
            self.assertEqual(db.data[:], [42])
            self.assertEqual(set(db), {"marker", "data"})
            db.recovered = True
        with Storage(self.path, readonly=True) as db:
            self.assertTrue(db.recovered)

    def test_transaction_and_savepoint(self):
        with Storage(self.path) as db:
            with db.transaction():
                db.count = 1
                with self.assertRaises(RuntimeError), db.transaction():
                    db.count = 2
                    rolled_back = db.Dict()
                    raise RuntimeError
                self.assertEqual(db.count, 1)
                with self.assertRaises(ValueError):
                    db.bad = rolled_back
                db.done = True
            with self.assertRaises(TypeError), db.transaction():
                db.count = 3
                db.bad = iter([1])
            self.assertEqual(db.count, 1)
            self.assertTrue(db.done)
            self.assertNotIn("bad", db)

    def test_readonly_and_isolation(self):
        with Storage(self.path) as writer:
            with writer.transaction():
                writer.count = 1
                writer.seq = writer.List()
            with Storage(self.path, readonly=True) as reader:
                with writer.transaction():
                    writer.count = 2
                    self.assertEqual(reader.count, 1)
                self.assertEqual(reader.count, 2)
                with self.assertRaises(PermissionError):
                    reader.count = 3
                with self.assertRaises(PermissionError):
                    reader.seq.append(42)
                with self.assertRaises(PermissionError):
                    reader.Object()
                with self.assertRaises(sqlite3.OperationalError):
                    reader._db.execute("DELETE FROM entries")

    def test_settings(self):
        with Storage(self.path) as db:
            for option, expected in [("journal_mode", "delete"), ("fullfsync", 1),
                                     ("synchronous", 3), ("foreign_keys", 1)]:
                self.assertEqual(db._db.execute("PRAGMA " + option).fetchone()[0], expected)

    @unittest.skipUnless(os.name == "posix", "POSIX file permissions")
    def test_private_file(self):
        with Storage(self.path):
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        link = self.path.with_suffix(".link")
        link.symlink_to(self.path)
        with self.assertRaises(PermissionError):
            Storage(link)
        self.path.chmod(0o644)
        with self.assertRaises(PermissionError):
            Storage(self.path)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o644)

    def test_order_and_reopen(self):
        with Storage(self.path) as db, db.transaction():
            db.z = 1
            db.a = 2
            db.z = 3
            db["."] = 4
        with Storage(self.path, readonly=True) as db:
            self.assertEqual(list(db), ["z", "a", "."])
            self.assertEqual(db.z, 3)

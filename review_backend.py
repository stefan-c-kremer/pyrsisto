"""Independent Pyrsisto contract checks. Uses temporary data only.

Run from storserv with python3 -B review_backend.py. A FAIL identifies a
discrepancy with the proposed contract. This is separate from the test suite.
"""
import platform
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch

from pyrsisto import Storage, SubtreeError
from pyrsisto.access import grant, issue_token
from pyrsisto.service import Server
from pyrsisto.workers import ExecutionGrant, MethodFailure


class Review(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "store.db"
        self.address = Path(tmp.name) / "service.sock"

    def test_reentrant_extend(self):
        with Storage(self.path) as db:
            db.rows = [{"n": 1}]
            rows = db.rows

            def update():
                rows[0] = {"n": 2}
                yield "tail"

            try:
                rows.extend(update())
            except (ValueError, RuntimeError):
                self.assertEqual(rows[0]["n"], 1)
                self.assertEqual(len(rows), 1)
                return
        with Storage(self.path) as db:
            db.check_integrity()
            body_id = db.rows._read()[0]["ref"]
            index_id, = db._db.execute(
                "SELECT child FROM refs WHERE parent=? AND slot=0", (db.rows._id,)
            ).fetchone()
            self.assertTrue(body_id == index_id, "body and refs disagree after reopen")
            self.assertEqual(db.rows[0]["n"], 2)

    def test_pop_returns_value_or_refuses(self):
        with Storage(self.path) as db:
            db.rows = [{"n": 1}]
            try:
                item = db.rows.pop()
            except (TypeError, ValueError, RuntimeError):
                self.assertEqual(db.rows[0]["n"], 1)
                return
            self.assertEqual(dict(item), {"n": 1})

    def test_equal_datetime_keys(self):
        now = datetime(2020, 1, 1, tzinfo=timezone.utc)
        other = now.astimezone(timezone(timedelta(hours=3)))
        with Storage(self.path) as db:
            db.table = {now: "first"}
            db.table[other] = "second"
            self.assertEqual(len(db.table), len({now: "first", other: "second"}))

    def test_failed_factory_assignment(self):
        with Storage(self.path) as db:
            db.tree = {"child": []}
            def count():
                return db._db.execute("SELECT count(*) FROM pyrsist_nodes").fetchone()[0]
            before = count()
            with self.assertRaises(SubtreeError):
                db.tree = db.Object()
            self.assertEqual(db.collect_orphans(), 1)
            self.assertEqual(db.collect_orphans(dry_run=False), 1)
            self.assertEqual(count(), before)
            db.check_integrity()

    def test_local_read_only_method_snapshot(self):
        with Storage(self.path) as writer:
            writer.x = writer.y = 0
            writer.pair = writer.Method("""
                def pair(self):
                    import time
                    x = self.x
                    time.sleep(0)
                    return x, self.y
            """)
            digest = writer.pair.digest
            with Storage(self.path, readonly=True, trusted_methods=[digest]) as reader:
                # WAL permits a second connection to commit during a read snapshot.
                if sqlite3.sqlite_version_info < (3, 51, 3):
                    self.skipTest("run on a patched WAL runtime")
        with Storage(self.path, journal_mode="wal") as writer:
            def interleave(_):
                with writer.transaction():
                    writer.x = writer.y = 1
            with Storage(self.path, readonly=True, trusted_methods=[digest]) as reader:
                with patch("time.sleep", side_effect=interleave):
                    self.assertEqual(reader.pair(), (0, 0))

    def run_method(self, source):
        with Storage(self.path) as db, db.transaction():
            db.rows = [{"n": 1}, {"n": 2}]
            db.work = db.Method(source)
            token = issue_token(db, "demo")
            for node in (db, db.rows, *db.rows):
                grant(db, node, "write", user="demo")
            digest = db.work.digest
        rule = ExecutionGrant(digest, users=["demo"], readonly=False)
        with Server(self.path, self.address, executions=[rule]) as server:
            server.run_batch(token, [["call", ["work"], digest, [], {}]])

    def test_worker_saved_reference(self):
        try:
            self.run_method("""
                def work(self):
                    old = self.rows[0]
                    del self.rows[0]
                    old.n = 99
            """)
        except (MethodFailure, KeyError, ValueError):
            pass
        with Storage(self.path) as db:
            self.assertEqual(db.rows[-1]["n"], 2, "assignment reached a different object")

    def test_worker_mapping_keys(self):
        try:
            self.run_method("""
                def work(self):
                    self.result = {1: "number", "1": "text"}
            """)
        except (MethodFailure, TypeError, ValueError):
            pass
        with Storage(self.path) as db:
            if "result" in db:
                self.assertEqual(len(db.result), 2, "worker silently merged two keys")


if __name__ == "__main__":
    print("Python", platform.python_version(), "SQLite", sqlite3.sqlite_version, flush=True)
    unittest.main(verbosity=2)

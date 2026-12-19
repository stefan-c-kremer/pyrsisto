import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pyrsisto import Storage
from pyrsisto.backend import wal_supported
from pyrsisto.client import Client
from pyrsisto.service import (AlreadyCommitted, ReceiptLimitReached, RequestConflict,
                             RequestExpired, Server, new_request_id, request)
from test_retries import INC, provision, serving


class RetentionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "db"
        self.address = Path(tmp.name) / "sock"

    def setup_users(self, mode="delete"):
        self.ada, self.ben = provision(self.path, mode)
        self.client = Client(self.address, self.ada)

    def serve(self, limit):
        return serving(self.path, self.address, receipt_limit=limit)

    def write(self, key, ops=INC):
        return request(self.address, self.ada, ops, request_id=key)

    def test_window_delete(self):
        self.window("delete")

    @unittest.skipUnless(wal_supported(sqlite3.sqlite_version_info), "requires fixed SQLite")
    def test_window_wal(self):
        self.window("wal")

    def window(self, mode):
        self.setup_users(mode)
        with self.serve(2):
            early = self.client.new_request_id()
            delayed = self.client.new_request_id()
            unused = self.client.new_request_id()
            self.assertFalse(self.client.committed(early))
            self.write(early)
            middle = self.client.new_request_id()
            self.write(middle)
            self.write(delayed)
            self.assertTrue(self.client.committed(delayed))
            with self.assertRaises(AlreadyCommitted):
                self.write(delayed)
            with self.assertRaises(RequestConflict):
                self.write(delayed, [["increment", ["counter", "value"], 2]])
            for key in (early, unused):
                with self.assertRaises(RequestExpired):
                    self.client.committed(key)
                with self.assertRaises(RequestExpired):
                    self.write(key)
            self.assertTrue(self.client.committed(middle))
        with self.serve(1):
            self.write(self.client.new_request_id())
            with self.assertRaises(RequestExpired):
                self.write(delayed)
        with self.serve(20):
            for key in (early, delayed, middle):
                with self.assertRaises(RequestExpired):
                    self.write(key)
            self.assertEqual(self.client.counter.value, 4)
        with Storage(self.path) as db:
            db.check_integrity()
            self.assertEqual(db._db.execute("SELECT seq FROM rolling_receipts").fetchall(), [(4,)])

    def test_failed_write_preserves_previous_receipt(self):
        self.setup_users()
        with self.serve(1):
            first = self.client.new_request_id()
            self.write(first)
            second = self.client.new_request_id()
            with self.assertRaises(KeyError):
                self.write(second, INC + [["delete", ["counter", "missing"]]])
            self.assertTrue(self.client.committed(first))
            self.assertFalse(self.client.committed(second))
            self.assertEqual(self.write(second), [2])
            with self.assertRaises(RequestExpired):
                self.write(first)

    def test_opaque_limit_and_user_isolation(self):
        self.setup_users()
        with self.serve(10):
            self.write("legacy")
        with self.serve(1):
            with self.assertRaises(ReceiptLimitReached):
                self.write("new")
            self.assertFalse(self.client.committed("new"))
            self.assertTrue(self.client.committed("legacy"))
            with self.assertRaises(AlreadyCommitted):
                self.write("legacy")
            self.assertEqual(request(self.address, self.ben, INC, request_id="new"), [2])
            other = Client(self.address, self.ben)
            key = other.new_request_id()
            other.with_request_id(key).counter.value = 3
            for _ in range(4):
                self.write(self.client.new_request_id())
            self.assertTrue(other.committed(key))
            self.assertTrue(self.client.committed("legacy"))
            self.assertEqual(self.client.counter.value, 7)
            with self.assertRaises(PermissionError):
                new_request_id(self.address, "revoked")

    def test_concurrent_requests_are_bounded(self):
        self.setup_users()
        with self.serve(8), ThreadPoolExecutor(8) as pool:
            keys = list(pool.map(lambda _: self.client.new_request_id(), range(8)))
            self.assertEqual(len(set(keys)), 8)
            self.assertEqual(sorted(r[0] for r in pool.map(self.write, keys)), list(range(1, 9)))
            key = self.client.new_request_id()

            def retry(_):
                try:
                    return self.write(key)[0]
                except AlreadyCommitted:
                    return 0

            self.assertEqual(sum(pool.map(retry, range(16))), 9)
            self.assertEqual(self.client.counter.value, 9)
        with Storage(self.path) as db:
            self.assertEqual(db._db.execute("SELECT count(*) FROM rolling_receipts").fetchone(), (8,))

    def test_invalid_limit(self):
        for limit in (0, -1, True, 1.5):
            with self.assertRaises(ValueError):
                Server(self.path, self.address, receipt_limit=limit)

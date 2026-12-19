import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from pyrsisto import Storage
from pyrsisto.access import grant, issue_token
from pyrsisto.backend import wal_supported
from pyrsisto.client import Client
from pyrsisto.service import AlreadyCommitted, RequestConflict, Server, committed, request
from pyrsisto.workers import ExecutionGrant, MethodFailure


@contextmanager
def serving(path, address, **kwargs):
    with Server(path, address, **kwargs) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join()


def provision(path, mode="delete"):
    with Storage(path, journal_mode=mode) as db, db.transaction():
        db.counter = db.Object()
        db.counter.value = 0
        for user in ("ada", "ben"):
            grant(db, db, "read", user=user)
            grant(db, db.counter, "write", user=user)
        return issue_token(db, "ada"), issue_token(db, "ben")


INC = [["increment", ["counter", "value"], 1]]


class RetryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "db"
        self.address = Path(tmp.name) / "sock"
        self.ada, self.ben = provision(self.path)
        self.client = Client(self.address, self.ada)
        self.enterContext(serving(self.path, self.address))

    def test_user_scope_and_token_rotation(self):
        self.assertFalse(self.client.committed("a"))
        self.assertEqual(request(self.address, self.ada, INC, request_id="a"), [1])
        self.assertTrue(self.client.committed("a"))
        self.assertFalse(committed(self.address, self.ben, "a"))
        self.assertEqual(request(self.address, self.ben, INC, request_id="a"), [2])
        with Storage(self.path) as db:
            token = issue_token(db, "ada")
        with self.assertRaises(PermissionError):
            self.client.committed("a")
        with self.assertRaises(PermissionError):
            request(self.address, self.ada, INC, request_id="a")
        with self.assertRaises(AlreadyCommitted):
            request(self.address, token, INC, request_id="a")
        self.assertEqual(Client(self.address, token).counter.value, 2)

    def test_atomic_failure_and_duplicate_delete(self):
        ops = INC + [["delete", ["counter", "flag"]]]
        with self.assertRaises(KeyError):
            request(self.address, self.ada, ops, request_id="batch")
        self.assertFalse(self.client.committed("batch"))
        self.assertEqual(self.client.counter.value, 0)
        self.client.counter.flag = True
        self.assertEqual(request(self.address, self.ada, ops, request_id="batch"), [1, None])
        with self.assertRaises(AlreadyCommitted):
            request(self.address, self.ada, ops, request_id="batch")
        self.assertEqual(self.client.counter.value, 1)

    def test_concurrent_duplicates(self):
        def increment(_):
            try:
                return request(self.address, self.ada, INC, request_id="one")[0]
            except AlreadyCommitted:
                return 0
        with ThreadPoolExecutor(8) as pool:
            self.assertEqual(sum(pool.map(increment, range(24))), 1)
        self.assertEqual(self.client.counter.value, 1)

    def test_client_view_and_conflict(self):
        view = self.client.with_request_id("counter:1")
        view.counter.value = 7
        with self.assertRaises(AlreadyCommitted):
            view.counter.value = 7
        with self.assertRaises(RequestConflict):
            view.counter.value = 9
        self.assertEqual(self.client.counter.value, 7)
        del self.client.with_request_id("counter:2").counter.value
        self.assertTrue(self.client.committed("counter:2"))

    def test_invalid_ids_and_read_batches(self):
        for key in (True, "", " ", "x"*129, [], "a/b"):
            with self.assertRaises(ValueError):
                request(self.address, self.ada, INC, request_id=key)
        with self.assertRaises(RuntimeError):
            request(self.address, self.ada, [["get", ["counter"]]], request_id="read")
        self.assertFalse(self.client.committed("read"))


class RecoveryTests(unittest.TestCase):
    def test_method_failure_and_nested_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, address = Path(tmp)/"db", Path(tmp)/"sock"
            ada, _ = provision(path)
            with Storage(path) as db, db.transaction():
                counter = db.counter
                counter.add = db.Method("""
                    def add(self, n):
                        self.value += n
                        return self.value
                """)
                counter.apply = db.Method("""
                    def apply(self, request_id):
                        total = self.add(request_id)
                        if total < 0:
                            raise ValueError
                        return total
                """)
                grants = [ExecutionGrant(fn.digest, users=["ada"], readonly=False)
                          for fn in (counter.apply, counter.add)]
            with serving(path, address, executions=grants, worker_count=1):
                client = Client(address, ada)
                apply = client.with_request_id("method").counter.apply
                with self.assertRaises(MethodFailure):
                    apply(request_id=-1)
                self.assertFalse(client.committed("method"))
                self.assertEqual(apply(request_id=3), 3)
                with self.assertRaises(AlreadyCommitted):
                    apply(request_id=3)
                with self.assertRaises(RequestConflict):
                    apply(request_id=4)
                self.assertEqual(client.counter.value, 3)

    def test_lost_ack_delete(self):
        self.lost_ack("delete")

    @unittest.skipUnless(wal_supported(sqlite3.sqlite_version_info), "requires fixed SQLite")
    def test_lost_ack_wal(self):
        self.lost_ack("wal")

    def lost_ack(self, mode):
        # Kill the process after exiting the transaction, before socket output.
        code = """
import os, signal, sys
from pyrsisto.service import Server
class LostReply(Server):
    def run_batch(self, *args, **kwargs):
        super().run_batch(*args, **kwargs)
        os.kill(os.getpid(), signal.SIGKILL)
with LostReply(sys.argv[1], sys.argv[2]) as server:
    print("ready", flush=True)
    server.serve_forever()
"""
        with tempfile.TemporaryDirectory() as tmp:
            path, address = Path(tmp)/"db", Path(tmp)/"sock"
            token, _ = provision(path, mode)
            with serving(path, address):
                key = Client(address, token).new_request_id()
            with subprocess.Popen([sys.executable, "-B", "-c", code, str(path), str(address)],
                                  cwd=Path(__file__).resolve().parents[1],
                                  stdout=subprocess.PIPE, text=True) as proc:
                try:
                    self.assertEqual(proc.stdout.readline().strip(), "ready")
                    with self.assertRaises(ConnectionError):
                        request(address, token, INC, request_id=key)
                    self.assertEqual(proc.wait(timeout=10), -signal.SIGKILL)
                finally:
                    if proc.poll() is None:
                        proc.kill()
            address.unlink()
            with serving(path, address):
                self.assertTrue(committed(address, token, key))
                with self.assertRaises(AlreadyCommitted):
                    request(address, token, INC, request_id=key)
                self.assertEqual(Client(address, token).counter.value, 1)
            with Storage(path) as db:
                db.check_integrity()

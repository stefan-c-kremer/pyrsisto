import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pyrsisto import Storage
from pyrsisto.access import grant, issue_token, set_groups
from pyrsisto.client import Client
from pyrsisto.service import Server, request
from pyrsisto.workers import ExecutionGrant, MethodFailure


def deposit(self, amount=1):
    self.balance += amount
    self.history.append(amount)
    return self.balance


def status(self, delay=0):
    import os
    import time
    time.sleep(delay)
    return [os.getpid(), self.balance]


def interrupt(self, reason):
    import os
    import time
    self.balance = 0
    if reason == "crash":
        os._exit(7)
    if reason == "timeout":
        time.sleep(10)
    if reason == "denied":
        return self.private
    raise ValueError("private error")


def guard(self, key):
    if key == "private":
        self.require_group("management")
    return self.default_getattr(key)


class Workers(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "db"
        self.address = Path(tmp.name) / "service.sock"
        with Storage(self.path) as db, db.transaction():
            db.bank = db.Object()
            bank = db.bank
            bank.balance = 10
            bank.private = "restricted"
            bank.history = []
            bank.deposit = db.Method(deposit)
            bank.interrupt = db.Method(interrupt)
            bank.status = db.Method(status)
            bank.dry_run = db.Method(deposit)
            bank.hidden = db.Method("def hidden(self): return 1")
            bank.__getattr__ = db.Method(guard)
            self.pin = bank["__getattr__"].digest
            self.token = issue_token(db, "alice")
            other = issue_token(db, "bob")
            for user in ("alice", "bob"):
                grant(db, db, "read", user=user)
                grant(db, bank, "write", user=user)
                grant(db, bank.history, "write", user=user)
            set_groups(db, "alice", ["staff"])
            self.digest = bank.deposit.digest
            approvals = [
                ExecutionGrant(self.digest, groups=["staff"], readonly=False),
                ExecutionGrant(bank.interrupt.digest, users=["alice"], readonly=False),
                ExecutionGrant(bank.status.digest, users=["alice", "bob"]),
                ExecutionGrant(bank.dry_run.digest, users=["alice"]),
            ]
        server = Server(self.path, self.address, executions=approvals, trusted_hooks=[self.pin],
                        worker_count=2, method_timeout=1.5)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.client = Client(self.address, self.token)
        self.other = Client(self.address, other)

    def test_call_and_reuse(self):
        bank = self.client.bank
        pid, value = bank.status()
        self.assertNotEqual(pid, os.getpid())
        self.assertEqual(value, 10)
        self.assertEqual(bank.deposit(amount=15), 25)
        self.assertEqual(bank.history[0], 15)
        self.assertEqual(bank.status(), [pid, 25])
        self.assertEqual(self.other.bank.status()[1], 25)

    def test_grants_are_separate_and_rechecked(self):
        with self.assertRaises(PermissionError):
            self.other.bank.deposit(1)
        with self.assertRaises(PermissionError):
            self.client.bank.hidden()
        method = self.client.bank.deposit
        with Storage(self.path, trusted_hooks=[self.pin]) as db:
            set_groups(db, "alice", [])
        with self.assertRaises(PermissionError):
            method(3)
        with self.assertRaises(PermissionError):
            request(self.address, self.token, [["call", ["bank", "status"], self.digest, [], {}]])

    def test_changed_source_invalidates_handle(self):
        method = self.client.bank.deposit
        with Storage(self.path, trusted_hooks=[self.pin]) as db:
            db.bank.deposit = db.Method("def deposit(self): return 42")
        with self.assertRaises(PermissionError):
            method()
        self.assertEqual(self.client.bank.balance, 10)

    def test_permission_failure_rolls_back(self):
        bank = self.client.bank
        with self.assertRaises(PermissionError):
            bank.dry_run()
        with self.assertRaises(PermissionError):
            bank.interrupt("denied")
        with Storage(self.path, trusted_hooks=[self.pin]) as db:
            grant(db, db.bank.history, "read", user="alice")
        with self.assertRaises(PermissionError):
            bank.deposit(9)
        self.assertEqual(bank.balance, 10)
        with Storage(self.path, trusted_hooks=[self.pin]) as db:
            self.assertEqual(db.bank.history[:], [])

    def test_failed_workers_do_not_commit(self):
        bank = self.client.bank
        for reason in ("error", "crash", "timeout"):
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(MethodFailure, "^Remote method failed$"):
                    bank.interrupt(reason)
                self.assertEqual(bank.status()[1], 10)
        self.assertEqual(bank.deposit(), 11)

    def test_parallel_readers_and_atomic_increments(self):
        bank = self.client.bank
        read = bank.status
        write = bank.deposit
        with ThreadPoolExecutor(max_workers=4) as pool:
            readers = list(pool.map(read, [0.1] * 4))
            self.assertEqual(len({pid for pid, _ in readers}), 2)
            self.assertEqual(sorted(pool.map(write, [1] * 12)), list(range(11, 23)))
        with Storage(self.path, trusted_hooks=[self.pin]) as db:
            self.assertEqual(db.bank.history[:], [1] * 12)

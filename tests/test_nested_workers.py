import tempfile
import threading
import unittest
from pathlib import Path

from pyrsisto import Storage
from pyrsisto.access import grant, issue_token, set_groups
from pyrsisto.client import Client
from pyrsisto.service import Server
from pyrsisto.workers import ExecutionGrant, MethodFailure


def post(self, amount):
    if amount <= 0:
        raise ValueError
    self.total += amount
    return self.total


def deposit(self, amount):
    self.last = amount
    return self.ledger.post(amount=amount)


def submit(self, amount, after=""):
    try:
        result = self["deposit"](amount)
    except ValueError:
        return -1
    if after == "write":
        self.last = 0
    if after == "hook":
        return self.secret
    if after == "fail":
        raise ValueError
    return [result, self.last]


def guard(self, key):
    if key == "secret":
        self.require_group("staff")
    return self.default_getattr(key)


class NestedWorkers(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "db"
        address = Path(tmp.name) / "sock"
        with Storage(self.path) as db, db.transaction():
            token = issue_token(db, "customer")
            db.bank = db.Object()
            bank = db.bank
            bank.last = 0
            bank.secret = 42
            bank.ledger = db.Object()
            bank.ledger.total = 10
            bank.ledger.post = db.Method(post)
            bank.deposit = db.Method(deposit)
            bank.submit = db.Method(submit)
            bank.preview = db.Method("def preview(self): return self.deposit(1)")
            bank.loop = db.Method("def loop(self, n): return self.loop(n-1) if n else 0")
            bank.peek = db.Method("def peek(self): return self.secret")
            bank.__getattr__ = db.Method(guard)
            self.pin = bank["__getattr__"].digest
            grant(db, db, "read", user="customer")
            grant(db, bank, "read", user="customer")
            grant(db, bank.ledger, "read", user="customer")
            grant(db, bank, "write", user="teller")
            grant(db, bank.ledger, "write", user="teller")
            set_groups(db, "teller", ["staff"])
            grants = [
                ExecutionGrant(bank.submit.digest, users=["customer"], readonly=False),
                ExecutionGrant(bank.deposit.digest, users=["customer"], readonly=False,
                               execute_as="teller"),
                ExecutionGrant(bank.ledger.post.digest, groups=["staff"], readonly=False),
                ExecutionGrant(bank.preview.digest, users=["customer"]),
                ExecutionGrant(bank.loop.digest, users=["customer"]),
                ExecutionGrant(bank.peek.digest, users=["customer"], execute_as="teller"),
            ]
        server = Server(self.path, address, executions=grants, worker_count=1,
                        trusted_hooks=[self.pin])
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.bank = Client(address, token).bank

    def test_delegation_and_inheritance(self):
        with self.assertRaises(PermissionError):
            self.bank.last = 99
        with self.assertRaises(PermissionError):
            self.bank.ledger.post(1)
        self.assertEqual(self.bank.submit(3), [13, 3])
        self.assertEqual(self.bank.ledger.total, 13)
        self.assertEqual(self.bank.peek(), 42)
        with self.assertRaises(PermissionError):
            _ = self.bank.secret

    def test_return_restores_acl_and_hook_identity(self):
        for action in ("hook", "write"):
            with self.assertRaises(PermissionError):
                self.bank.submit(3, action)
            self.assertEqual(self.bank.last, 0)
            self.assertEqual(self.bank.ledger.total, 10)

    def test_nested_and_outer_failure_abort_transaction(self):
        for args in ((-1,), (5, "fail")):
            with self.assertRaises(MethodFailure):
                self.bank.submit(*args)
            self.assertEqual(self.bank.last, 0)
            self.assertEqual(self.bank.ledger.total, 10)
        self.assertEqual(self.bank.submit(2), [12, 2])

    def test_readonly_cannot_delegate_writes(self):
        with self.assertRaises(PermissionError):
            self.bank.preview()
        self.assertEqual(self.bank.last, 0)

    def test_nested_grant_rechecked(self):
        with Storage(self.path, trusted_hooks=[self.pin]) as db:
            set_groups(db, "teller", [])
        with self.assertRaises(PermissionError):
            self.bank.submit(2)
        self.assertEqual(self.bank.last, 0)

    def test_replaced_helper_loses_delegation(self):
        with Storage(self.path, trusted_hooks=[self.pin]) as db:
            db.bank.deposit = db.Method("def deposit(self, amount): return 99")
        with self.assertRaises(PermissionError):
            self.bank.submit(2)

    def test_recursion_is_bounded(self):
        self.assertEqual(self.bank.loop(15), 0)
        with self.assertRaises(MethodFailure):
            self.bank.loop(16)
        self.assertEqual(self.bank.loop(1), 0)

    def test_invalid_execution_user(self):
        for name in ("", " ", 1, "a" * 129):
            with self.assertRaises(ValueError):
                ExecutionGrant("a" * 64, users=["customer"], execute_as=name)

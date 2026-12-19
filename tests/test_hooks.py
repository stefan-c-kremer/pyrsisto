import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pyrsisto import Storage, UntrustedMethodError
from pyrsisto.access import grant, issue_token, set_groups
from pyrsisto.client import Client
from pyrsisto.service import Server, request


def read(self, name):
    if name == "salary":
        self.require_group("HR")
    return self.default_getattr(name)


def write(self, name, value):
    if name == "salary":
        self.require_group("HR")
        if value < 0:
            raise ValueError("negative")
    self.default_setattr(name, value)


def remove(self, name):
    if name == "salary":
        self.require_group("HR")
    self.default_delattr(name)


class LocalHooks(unittest.TestCase):
    def test_read_write_delete(self):
        with Storage() as db:
            db.person = db.Object()
            obj = db.person
            obj.__setattr__ = db.Method(write)
            obj.__getattr__ = db.Method(read)
            obj.salary = 20
            with self.assertRaises(PermissionError):
                obj["salary"] = -1
            self.assertEqual(obj.salary, 20)
            obj.__delattr__ = db.Method("""
                def deny(self, name):
                    self.default_delattr(name)
                    raise Exception("after deletion")
            """)
            with self.assertRaises(PermissionError):
                del obj.salary
            self.assertEqual(obj["salary"], 20)
            self.assertEqual(dict(obj), {"salary": 20})
            del obj.__delattr__
            del obj.salary
            self.assertEqual(len(obj), 0)

    def test_items_and_filtering(self):
        with Storage() as db:
            db.data = {"private": 8, "public": "visible"}
            data = db.data
            data.__getitem__ = db.Method("""
                def read(self, key):
                    if key == "private":
                        raise PermissionError
                    return self.default_getitem(key).upper()
            """)
            self.assertEqual(list(data.keys()), ["public"])
            self.assertEqual(list(data.values()), ["VISIBLE"])
            self.assertEqual(list(data.items()), [("public", "VISIBLE")])
            self.assertEqual(len(data), 1)
            with self.assertRaises(PermissionError):
                data.get("private")
            with self.assertRaises(ValueError):
                data["__getattr__"] = db.Method(read)
            del data["__getitem__"]
            self.assertEqual(data["private"], 8)

    def test_delegation_is_bound_and_atomic(self):
        with Storage() as db:
            db.person = db.Object()
            db.person.public = 1
            db.person.secret = 2
            for body in ["return", "self.default_setattr('secret', value)",
                         "self.default_setattr(name, value); self.default_setattr(name, 9)",
                         "self.default_setattr(name, value); raise RuntimeError"]:
                db.person.__setattr__ = db.Method("def check(self, name, value): " + body)
                with self.assertRaises(PermissionError):
                    db.person.public = 0
                self.assertEqual((db.person.public, db.person.secret), (1, 2))

    def test_pins(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "data.db"
            with Storage(path) as db:
                db.obj = {"salary": 4}
                db.obj["__getitem__"] = db.Method(read)
                pin = db.obj["__getitem__"].digest
            with Storage(path, trusted_methods=[pin]) as db:
                with self.assertRaises(UntrustedMethodError):
                    _ = db.obj["salary"]
            with Storage(path, trusted_hooks=[pin]) as db:
                self.assertEqual(db.obj["salary"], 4)
                self.assertEqual(db._db.execute("PRAGMA user_version").fetchone()[0], 4)


class SocketHooks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "store.db"
        self.sock = Path(tmp.name) / "test.sock"
        pins = []
        with Storage(self.path) as db, db.transaction():
            db.employee = db.Object()
            db.employee.salary = 100
            db.employee.name = "Alice"
            db.alias = db.employee
            db.table = {"salary": 100}
            self.hr = issue_token(db, "alice")
            self.staff = issue_token(db, "bob")
            set_groups(db, "alice", ["HR"])
            for user in ("alice", "bob"):
                grant(db, db, "write", user=user)
                for node in (db.employee, db.table):
                    grant(db, node, "write", user=user)
            for node, suffix in [(db.employee, "attr"), (db.table, "item")]:
                for prefix, func in [("get", read), ("set", write), ("del", remove)]:
                    name = "__" + prefix + suffix + "__"
                    node[name] = db.Method(func)
                    pins.append(node[name].digest)
        server = Server(self.path, self.sock, trusted_hooks=pins)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.alice = Client(self.sock, self.hr)
        self.bob = Client(self.sock, self.staff)

    def test_aliases_enumeration_and_mutation(self):
        self.assertEqual(self.alice.employee.salary, 100)
        self.assertEqual(dict(self.bob.alias), {"name": "Alice"})
        self.assertEqual(list(self.bob.employee.values()), ["Alice"])
        self.assertEqual(list(self.bob.employee.items()), [("name", "Alice")])
        self.bob.employee.name = "Allowed"
        for name in ["employee", "alias", "table"]:
            obj = self.bob[name]
            with self.assertRaises(PermissionError):
                _ = obj.salary
            with self.assertRaises(PermissionError):
                _ = obj["salary"]
            with self.assertRaises(PermissionError):
                obj.salary = 1
            with self.assertRaises(PermissionError):
                del obj["salary"]
            with self.assertRaises(PermissionError):
                request(self.sock, self.staff, [["increment", [name, "salary"], 1]])
        self.alice.table["salary"] = 10
        self.assertEqual(self.alice.table["salary"], 10)
        del self.alice.employee.salary
        self.assertEqual(list(self.alice.employee), ["name"])

    def test_acl_before_hook_and_current_groups(self):
        with Storage(self.path) as db:
            grant(db, db.employee, "read", user="alice")
        with self.assertRaises(PermissionError):
            self.alice.employee.salary = 7
        self.assertEqual(self.alice.employee.salary, 100)
        with Storage(self.path) as db:
            set_groups(db, "alice", [])
        with self.assertRaises(PermissionError):
            _ = self.alice.employee.salary

    def test_protected_hooks_and_rollback(self):
        for op in [["get", ["employee", "__getattr__"]],
                   ["set", ["employee", "__setattr__"], "bad"],
                   ["delete", ["employee", "__delattr__"]],
                   ["delete", ["employee"]],
                   ["set", ["employee"], {}],
                   ["set", ["new"], {"__getattr__": "fake"}]]:
            with self.assertRaises(PermissionError):
                request(self.sock, self.staff, [op])
        with self.assertRaises(PermissionError):
            request(self.sock, self.staff, [["set", ["employee", "name"], "x"],
                                             ["delete", ["employee", "salary"]]])
        self.assertEqual(self.bob.employee.name, "Alice")

    def test_unapproved_revision_fails_closed(self):
        with Storage(self.path) as db:
            db.employee.__getattr__ = db.Method("def edited(self, k): return 12")
        with self.assertRaises(PermissionError):
            _ = self.alice.employee.name
        with self.assertRaises(PermissionError):
            list(self.bob.employee)

    def test_concurrent_identities(self):
        def check(i):
            who = self.alice if i % 2 else self.bob
            try:
                return who.employee.salary
            except PermissionError:
                return None
        with ThreadPoolExecutor(8) as pool:
            self.assertEqual(list(pool.map(check, range(60))), [None, 100] * 30)

    def test_missing_is_distinct_from_denied(self):
        obj = self.bob.employee
        self.assertEqual(obj.get("missing", 5), 5)
        self.assertFalse(hasattr(obj, "missing"))
        with self.assertRaises(KeyError):
            _ = obj["missing"]
        with self.assertRaises(PermissionError):
            obj.get("salary", 0)
        with self.assertRaises(PermissionError):
            request(self.sock, self.staff, [["create", ["employee", "salary"], "list"]])

    def test_access_changes_after_each_request(self):
        obj = self.bob.alias
        with self.assertRaises(PermissionError):
            _ = obj.salary
        with Storage(self.path) as db:
            set_groups(db, "bob", ["HR"])
        self.assertEqual(obj.salary, 100)
        with Storage(self.path) as db:
            grant(db, db.employee, None, user="bob")
        with self.assertRaises(PermissionError):
            _ = obj.salary

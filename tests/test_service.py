from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import threading
import unittest

from pyrsisto import Storage
from pyrsisto.access import grant, issue_token, revoke_token, set_groups
from pyrsisto.service import Server, request


class ServiceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "store.sqlite3"
        self.address = Path(tmp.name) / "p.sock"
        with Storage(self.path) as db, db.transaction():
            db.page = db.Object()
            db.alias = db.page
            db.page.views = 0
            db.page.tags = db.List()
            db.page.tags.append("one")
            self.ada = issue_token(db, "ada")
            self.bob = issue_token(db, "bob")
            grant(db, db, "read", user="ada")
            grant(db, db, "read", user="bob")
            grant(db, db.page, "write", group="editors")
            set_groups(db, "ada", ["editors"])
        server = Server(self.path, self.address)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

    def test_denied_on_all_paths(self):
        for path in [["page", "views"], ["alias", "views"], ["page"]]:
            with self.assertRaises(PermissionError):
                request(self.address, self.bob, [["get", path]])
        with self.assertRaises(PermissionError):
            request(self.address, "invalid", [["get", ["page"]]])
        with self.assertRaises(PermissionError):
            request(self.address, self.ada, [["delete", ["page"]]])

    def test_group_and_token_revocation(self):
        op = [["get", ["alias", "views"]]]
        self.assertEqual(request(self.address, self.ada, op), [0])
        with Storage(self.path) as db:
            set_groups(db, "ada", [])
        with self.assertRaises(PermissionError):
            request(self.address, self.ada, op)
        with Storage(self.path) as db, db.transaction():
            grant(db, db.page, "read", user="ada")
        self.assertEqual(request(self.address, self.ada, op), [0])
        with self.assertRaises(PermissionError):
            request(self.address, self.ada, [["set", ["page", "views"], 4]])
        with Storage(self.path) as db:
            revoke_token(db, "ada")
        with self.assertRaises(PermissionError):
            request(self.address, self.ada, op)

    def test_batch_rollback(self):
        with self.assertRaises(PermissionError):
            request(self.address, self.ada, [
                ["set", ["page", "views"], 1],
                ["append", ["page", "tags"], "two"],
            ])
        self.assertEqual(request(self.address, self.ada, [["get", ["page", "views"]]]), [0])

    def test_create_child(self):
        path = ["page", "notes"]
        self.assertEqual(request(self.address, self.ada, [
            ["create", path, "list"], ["append", path, "alpha"], ["get", path + [0]]
        ]), [None, None, "alpha"])

    def test_parallel_increment(self):
        def increment(_):
            return request(self.address, self.ada, [["increment", ["page", "views"], 1]])[0]
        with ThreadPoolExecutor(8) as pool:
            self.assertEqual(sorted(pool.map(increment, range(24))), list(range(1, 25)))

    def test_invalid_operation(self):
        with self.assertRaises(RuntimeError):
            request(self.address, self.ada, [["unknown", ["page"]]])

    def test_guarded_batch(self):
        from pyrsisto import LinkedObjectError
        with Storage(self.path) as db, db.transaction():
            grant(db, db.page.tags, "write", user="ada")
            db.private_alias = db.page.tags
        for op in [["delete", ["page", "tags"]], ["set", ["page", "tags"], None]]:
            with self.assertRaises(LinkedObjectError) as caught:
                request(self.address, self.ada, [["set", ["page", "views"], 9], op])
            self.assertEqual(caught.exception.path, ("page", "tags"))
            self.assertEqual(request(self.address, self.ada, [["get", ["page", "views"]]]), [0])

    def test_no_deleting_protected_child(self):
        with self.assertRaises(PermissionError):
            request(self.address, self.ada, [["delete", ["page", "tags"]]])

    def test_json_containers_grant_only_creator(self):
        source = {"items": [{"ref": "root", "kind": "object"}]}
        path = ["page", "payload"]
        self.assertEqual(request(self.address, self.ada, [
            ["set", path, source],
            ["append", path + ["items"], {"value": 8}],
            ["get", path + ["items", 1, "value"]],
            ["get", path + ["items", 0, "ref"]],
        ]), [None, None, 8, "root"])
        with Storage(self.path) as db:
            grant(db, db.page, "read", user="bob")
        with self.assertRaises(PermissionError):
            request(self.address, self.bob, [["get", path + ["items"]]])
        with self.assertRaises(TypeError):
            request(self.address, self.ada, [["set", path, {1: "not JSON"}]])

    def test_integer_keys_guarded(self):
        with Storage(self.path) as db:
            db.page[5] = []
        with self.assertRaises(PermissionError):
            request(self.address, self.ada, [["delete", ["page", 5]]])

    def test_stored_code_is_local_only(self):
        with Storage(self.path) as db:
            db.page.show = db.Method("def show(self): return self.views")
        path = ["page", "show"]
        for op in [["get", path], ["delete", path], ["set", path, "replacement"]]:
            with self.assertRaises(PermissionError):
                request(self.address, self.ada, [op])
        self.assertEqual(request(self.address, self.ada, [
            ["set", ["page", "fake"], {"method": "def show(self): return 1"}],
            ["get", ["page", "fake", "method"]],
        ]), [None, "def show(self): return 1"])

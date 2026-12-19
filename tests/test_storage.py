import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pyrsisto
from pyrsisto import Storage


class ModuleContextTests(unittest.TestCase):
    def test_configure_once_and_reopen(self):
        original = pyrsisto.sqlfile
        self.addCleanup(setattr, pyrsisto, "sqlfile", original)
        pyrsisto.sqlfile = None
        with self.assertRaisesRegex(RuntimeError, "Set pyrsisto.sqlfile"):
            with pyrsisto:
                pass

        with tempfile.TemporaryDirectory() as folder:
            pyrsisto.sqlfile = Path(folder) / "demo.sqlite3"
            with pyrsisto as po:
                self.assertIsInstance(po, Storage)
                po.people = po.Dict()
                po.people["ada"] = "Ada"
            with pyrsisto as po:
                self.assertEqual(po.people["ada"], "Ada")
                with pyrsisto as nested:
                    self.assertIsNot(nested, po)
                    self.assertEqual(nested.people["ada"], "Ada")
                self.assertEqual(po.people["ada"], "Ada")

    def test_parallel_contexts_have_separate_connections(self):
        original = pyrsisto.sqlfile
        self.addCleanup(setattr, pyrsisto, "sqlfile", original)
        with tempfile.TemporaryDirectory() as folder:
            pyrsisto.sqlfile = Path(folder) / "demo.sqlite3"
            with pyrsisto as po:
                po.answer = 42

            barrier = Barrier(2)

            def read():
                with pyrsisto as po:
                    barrier.wait(timeout=5)
                    return po.answer, id(po)

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: read(), range(2)))
            self.assertEqual([answer for answer, _ in results], [42, 42])
            self.assertNotEqual(results[0][1], results[1][1])


class StorageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.sqlite3"
        self.db = Storage(self.path)
        self.addCleanup(self.db.close)
        self.db.seq = self.db.List()
        self.seq = self.db.seq
        self.seq.extend([1, 2, 3])

    def test_insert_append(self):
        self.seq.insert(1, 9)
        self.assertEqual(len(self.seq), 4)
        self.seq.append(4)
        self.assertEqual(self.seq[:], [1, 9, 2, 3, 4])

    def test_invalid_delete(self):
        with self.assertRaises(IndexError):
            del self.seq[6]
        self.assertEqual(len(self.seq), 3)
        self.assertEqual(self.seq[:], [1, 2, 3])

    def test_slices(self):
        self.assertEqual(self.seq[:0], [])
        self.assertEqual(self.seq[::-1], [3, 2, 1])
        self.seq[-1] = 4
        self.seq[::2] = [8, 9]
        self.assertEqual(self.seq[:], [8, 2, 9])

    def test_dictionary(self):
        self.db.people = self.db.Dict()
        self.db.people[".note"] = "value"
        self.db.people["k"] = 3
        self.assertEqual(len(self.db.people), 2)
        self.assertEqual(self.db.people[".note"], "value")
        with self.assertRaises(AttributeError):
            del self.db.absent

    def test_reopen_and_links(self):
        self.db.person = self.db.Object()
        self.db.person.name = "François"
        self.db.person.numbers = self.seq
        self.db.close()
        with Storage(self.path) as db:
            self.assertEqual(db.person.name, "François")
            db.person.numbers.append(4)
            self.assertEqual(db.seq[:], [1, 2, 3, 4])

    def test_scalars(self):
        values = [None, False, 42, 1.5, "café", b"\x00\xff"]
        self.seq[:] = values
        self.assertEqual(self.seq[:], values)
        self.assertEqual(list(map(type, self.seq)), list(map(type, values)))

    def test_rollback(self):
        with self.assertRaises(TypeError):
            self.seq.extend([4, iter([1])])
        with self.assertRaises(ValueError):
            self.seq.append({float("nan"): 1})
        self.assertEqual(self.seq[:], [1, 2, 3])

    def test_foreign_reference(self):
        with Storage() as other, self.assertRaises(ValueError):
            self.db.link = other.Object()
        self.assertNotIn("link", self.db)

    def test_unrelated_database(self):
        path = self.path.with_name("other.sqlite3")
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE unrelated (id INTEGER)")
        con.close()
        path.chmod(0o600)
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            Storage(path)
        self.assertEqual(path.read_bytes(), before)

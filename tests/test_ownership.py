import tempfile
import unittest
from pathlib import Path

from pyrsisto import (Storage, DeletionError, LinkedObjectError, LinkedSubtreeError,
                     SubtreeError)
from pyrsisto.access import grant


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        self.db = Storage()
        self.addCleanup(self.db.close)

    def test_explicit_delete_and_replace(self):
        db = self.db
        db.a = db.Object()
        db.a.b = db.Dict()
        db.a.b["field"] = 12
        with self.assertRaises(SubtreeError) as caught:
            del db.a
        self.assertEqual(caught.exception.path, ("a",))
        self.assertEqual(caught.exception.descendant_count, 1)
        with self.assertRaises(SubtreeError):
            db.a = 3
        self.assertEqual(db.a.b["field"], 12)
        db.a = db.a
        db.replace("a", 3, recursive=True)
        self.assertEqual(db.a, 3)

    def test_alias_is_not_an_owner(self):
        db = self.db
        db.a = db.Object()
        db.a.name = "Ada"
        db.alias = db.a
        with self.assertRaises(LinkedObjectError) as caught:
            del db.a
        self.assertEqual(caught.exception.link_count, 1)
        with self.assertRaises(LinkedObjectError):
            db.a = None
        db.alias = None
        self.assertEqual(db.a.name, "Ada")
        db.other = db.a
        del db.other
        del db.a
        self.assertNotIn("a", db)

    def test_both_and_independent_overrides(self):
        db = self.db
        db.a = db.Object()
        db.a.b = db.Object()
        db.alias = db.a.b
        db.a.b.back = db.a
        db.a.again = db.a.b
        grant(db, db.a.b, "read", user="example")
        with self.assertRaises(LinkedSubtreeError) as caught:
            del db["a"]
        err = caught.exception
        self.assertIsInstance(err, SubtreeError)
        self.assertIsInstance(err, LinkedObjectError)
        self.assertEqual((err.descendant_count, err.link_count), (1, 1))
        with self.assertRaises(LinkedObjectError):
            db.delete("a", recursive=True)
        with self.assertRaises(SubtreeError):
            db.delete("a", unlink=True)
        self.assertEqual(db.alias.back._id, db.a._id)
        db.delete("a", recursive=True, unlink=True)
        self.assertEqual(list(db), [])
        self.assertEqual(db._db.execute("SELECT count(*) FROM grants").fetchone()[0], 0)
        self.assertEqual(db._db.execute("SELECT count(*) FROM pyrsist_nodes").fetchone()[0], 1)
        db.check_integrity()

    def test_outgoing_and_self_links(self):
        db = self.db
        db.keep = db.Object()
        db.keep.title = "retained"
        db.leaf = db.Object()
        db.leaf.link = db.keep
        db.leaf.loop = db.leaf
        db.leaf.home = db
        del db.leaf
        self.assertEqual(db.keep.title, "retained")
        del db.keep

    def test_list_positions_and_aliases(self):
        db = self.db
        db.seq = db.List()
        seq = db.seq
        seq.append(db.Object())
        seq[0].child = db.Object()
        seq.insert(0, seq[0])
        seq.reverse()
        del seq[-1]
        seq.insert(0, 42)
        with self.assertRaises(SubtreeError) as caught:
            del seq[-1]
        self.assertEqual(caught.exception.path, ("seq", 1))
        with self.assertRaises(SubtreeError):
            seq[:] = [0, 0]
        self.assertEqual(seq[0], 42)
        seq[1] = seq[1]
        seq.append(seq[1])
        with self.assertRaises(LinkedSubtreeError):
            seq.pop(1)
        seq.delete(1, recursive=True, unlink=True)
        self.assertEqual(seq[:], [42])

    def test_unlink_several_list_references(self):
        db = self.db
        db.obj = db.Dict()
        db.seq = db.List()
        db.seq.extend([db.obj, 1, db.obj, db.Object(), db.obj])
        db.seq[3].nested = db.List()
        db.replace("obj", 7, unlink=True)
        self.assertEqual(len(db.seq), 2)
        self.assertEqual(db.seq[0], 1)
        with self.assertRaises(SubtreeError):
            del db.seq[1]

    def test_atomic_bulk_changes_and_catching_errors(self):
        db = self.db
        db.first = 1
        db.second = db.Object()
        db.second.child = db.List()
        with db.transaction():
            with self.assertRaises(DeletionError):
                db.update(first=2, second=None)
            with self.assertRaises(DeletionError):
                db.clear()
            db.third = 3
        self.assertEqual(db.first, 1)
        self.assertEqual(db.third, 3)
        self.assertEqual(db.second.child[:], [])

    def test_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db"
            with Storage(path) as db, db.transaction():
                db.a = db.Dict()
                db.a["owner"] = db.Object()
                db.link = db.a["owner"]
            with Storage(path) as db:
                with self.assertRaises(LinkedObjectError):
                    del db.a["owner"]
                del db.link
                del db.a["owner"]
                del db.a

    def test_replacing_with_descendant_is_atomic(self):
        db = self.db
        db.a = db.Object()
        db.a.child = db.Object()
        with self.assertRaises(ValueError):
            db.replace("a", db.a.child, recursive=True)
        self.assertIsNotNone(db.a.child)

    def test_slice_cannot_drop_owner_and_alias_silently(self):
        db = self.db
        db.seq = db.List()
        db.seq.append(db.Object())
        db.seq.append(db.seq[0])
        with self.assertRaises(LinkedObjectError):
            del db.seq[:]
        self.assertEqual(len(db.seq), 2)
        db.seq.delete(slice(None), unlink=True)
        self.assertEqual(len(db.seq), 0)

    def test_list_cannot_replace_owner_with_deleted_child(self):
        db = self.db
        db.seq = db.List()
        db.seq.append(db.Object())
        db.seq[0].child = db.Dict()
        with self.assertRaises(ValueError):
            db.seq.replace(0, db.seq[0].child, recursive=True, unlink=True)
        self.assertEqual(len(db.seq), 1)
        self.assertEqual(db.seq[0].child, {})

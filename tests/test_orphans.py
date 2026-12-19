import gc
import tempfile
import unittest
from pathlib import Path

from pyrsisto import Storage, SubtreeError


class OrphanCollection(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'db'

    def test_failed_factory_assignment_can_be_collected(self):
        with Storage(self.path) as db:
            db.tree = db.Object()
            db.tree.child = db.Object()
            before = db._db.execute('SELECT count(*) FROM pyrsist_nodes').fetchone()[0]
            with self.assertRaises(SubtreeError):
                db.tree = db.Object()
            gc.collect()
            self.assertEqual(db.collect_orphans(), 1)
            self.assertEqual(db._db.execute('SELECT count(*) FROM pyrsist_nodes').fetchone()[0], before + 1)
            self.assertEqual(db.collect_orphans(dry_run=False), 1)
            self.assertEqual(db.tree.child._id is not None, True)
            db.check_integrity()

    def test_live_detached_graph_is_preserved_then_reclaimed(self):
        with Storage(self.path) as db:
            pending = db.Object()
            pending.child = db.Object()
            db.keep = db.Object()
            self.assertEqual(db.collect_orphans(), 0)
            del pending
            gc.collect()
            self.assertEqual(db.collect_orphans(), 2)
            self.assertEqual(db.collect_orphans(dry_run=False), 2)
            self.assertEqual(db.keep._id is not None, True)
            db.check_integrity()

    def test_reopened_database_and_readonly_guard(self):
        with Storage(self.path) as db:
            db.Object()
        with Storage(self.path) as db:
            self.assertEqual(db.collect_orphans(), 1)
            self.assertEqual(db.collect_orphans(dry_run=False), 1)
            self.assertEqual(db.collect_orphans(), 0)
        with Storage(self.path, readonly=True) as db:
            with self.assertRaises(PermissionError):
                db.collect_orphans()

    def test_invalid_dry_run(self):
        with Storage(self.path) as db:
            with self.assertRaises(TypeError):
                db.collect_orphans(dry_run=0)

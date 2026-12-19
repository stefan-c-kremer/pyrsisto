import tempfile
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
import unittest
from pathlib import Path

from pyrsisto import Storage
from pyrsisto.access import grant, issue_token
from pyrsisto.service import Server
from pyrsisto.workers import ExecutionGrant


class ReferenceInvariants(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'db'

    def test_list_generator_cannot_overwrite_reentrant_edit(self):
        with Storage(self.path) as db:
            db.rows = [{'n': 1}]
            rows = db.rows

            def changes_same_list():
                rows[0] = {'n': 2}
                yield 'tail'

            with self.assertRaises(ValueError):
                rows.extend(changes_same_list())
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['n'], 1)
            db.check_integrity()
        with Storage(self.path) as db:
            self.assertEqual(db.rows[0]['n'], 1)
            db.check_integrity()

    def test_integrity_check_detects_reference_disagreement(self):
        with Storage(self.path) as db:
            db.rows = [{'n': 1}]
            db.check_integrity()
            db._db.execute('UPDATE refs SET child=? WHERE parent=? AND slot=0',
                           ('root', db.rows._id))
            with self.assertRaisesRegex(ValueError, 'ownership index'):
                db.check_integrity()

    def test_owned_pop_does_not_return_deleted_object(self):
        with Storage(self.path) as db:
            db.rows = [{'n': 1}, 4]
            with self.assertRaises(ValueError):
                db.rows.pop(0)
            self.assertEqual(db.rows.pop(), 4)
            self.assertEqual(db.rows[0]['n'], 1)

    def test_equal_aware_datetime_keys_share_slot(self):
        instant = datetime(2020, 1, 1, tzinfo=timezone.utc)
        local = instant.astimezone(timezone(timedelta(hours=3)))
        with Storage(self.path) as db:
            db.samples = {instant: 'first'}
            db.samples[local] = 'second'
            self.assertEqual(len(db.samples), 1)
            self.assertEqual(db.samples[instant], 'second')

    def test_readonly_method_uses_one_snapshot(self):
        from pyrsisto.backend import wal_supported
        import sqlite3
        if not wal_supported(sqlite3.sqlite_version_info):
            self.skipTest('requires patched SQLite')
        with Storage(self.path) as writer:
            writer.x = writer.y = 0
            writer.pair = writer.Method('''
                def pair(self):
                    import time
                    x = self.x
                    time.sleep(0)
                    return x, self.y
            ''')
            digest = writer.pair.digest
        with Storage(self.path, journal_mode='wal') as writer:
            with Storage(self.path, readonly=True, trusted_methods=[digest]) as reader:
                def update(_):
                    with writer.transaction():
                        writer.x = writer.y = 1
                with patch('time.sleep', side_effect=update):
                    self.assertEqual(reader.pair(), (0, 0))

    def test_worker_rejects_nonstring_json_keys(self):
        from pyrsisto.workers import MethodFailure
        with Storage(self.path) as db, db.transaction():
            db.work = db.Method('''
                def work(self):
                    self.result = {1: 'number', '1': 'text'}
            ''')
            token = issue_token(db, 'demo')
            grant(db, db, 'write', user='demo')
            digest = db.work.digest
        address = self.path.with_suffix('.sock')
        with Server(self.path, address,
                    executions=[ExecutionGrant(digest, users=['demo'], readonly=False)]) as server:
            with self.assertRaises(MethodFailure):
                server.run_batch(token, [['call', ['work'], digest, [], {}]])
        with Storage(self.path) as db:
            self.assertNotIn('result', db)
            db.check_integrity()

    def test_worker_saved_item_does_not_follow_shift(self):
        with Storage(self.path) as db, db.transaction():
            db.rows = [{'n': 1}, {'n': 2}]
            db.work = db.Method('''
                def work(self):
                    saved = self.rows[0]
                    del self.rows[0]
                    saved.n = 99
            ''')
            token = issue_token(db, 'demo')
            for node in (db, db.rows, *db.rows):
                grant(db, node, 'write', user='demo')
            digest = db.work.digest
        address = self.path.with_suffix('.sock')
        with Server(self.path, address,
                    executions=[ExecutionGrant(digest, users=['demo'], readonly=False)]) as server:
            with self.assertRaises((KeyError, PermissionError)):
                server.run_batch(token, [['call', ['work'], digest, [], {}]])
        with Storage(self.path) as db:
            self.assertEqual([item['n'] for item in db.rows], [1, 2])
            db.check_integrity()

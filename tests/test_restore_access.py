import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from pyrsisto import Storage, UntrustedMethodError
from pyrsisto.access import grant, issue_token, set_groups
from pyrsisto.backup import backup_database, restore_database
from pyrsisto.backend import wal_supported
from pyrsisto.service import Server
from pyrsisto.workers import ExecutionGrant


class RestoredAccess(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)

    def test_permission_snapshot(self):
        for mode in ('delete', 'wal'):
            if mode == 'wal' and not wal_supported(sqlite3.sqlite_version_info):
                continue
            with self.subTest(mode=mode):
                self.exercise(mode)

    def exercise(self, mode):
        folder = self.folder / mode
        folder.mkdir(mode=0o700)
        live, snapshot, restored = (folder / name for name in ('live.db', 'copy.db', 'restored.db'))
        with Storage(live, journal_mode=mode) as db, db.transaction():
            db.record = db.Object()
            db.record.public = 'visible'
            db.record.secret = 'restricted'
            db.alias = db.record
            db.record.__getattr__ = db.Method('''
                def read(self, key):
                    if key == 'secret':
                        self.require_group('editors')
                    return self.default_getattr(key)
            ''')
            hook = db.record['__getattr__'].digest
            db.record.ping = db.Method('def ping(self): return self.public')
            method = db.record.ping.digest
            ada, ben = issue_token(db, 'ada'), issue_token(db, 'ben')
            for user in ('ada', 'ben'):
                grant(db, db, 'read', user=user)
                grant(db, db.record, 'read', user=user)
            set_groups(db, 'ada', ['editors'])
        backup_database(live, snapshot)
        with Storage(live, trusted_hooks=[hook]) as db:
            set_groups(db, 'ada', [])
            grant(db, db.record, None, user='ben')
        restore_database(snapshot, restored)

        def read(server, token, path):
            return json.loads(server.run_batch(token, [['get', path]]))['ok'][0]

        with Server(restored, folder / 'noapproval.sock') as server:
            with self.assertRaises((PermissionError, UntrustedMethodError)):
                read(server, ada, ['record', 'public'])
        with Server(restored, folder / 'approved.sock', trusted_hooks=[hook],
                    executions=[ExecutionGrant(method, users=['ada'])]) as server:
            self.assertEqual(read(server, ada, ['record', 'secret']), 'restricted')
            self.assertEqual(read(server, ada, ['alias', 'secret']), 'restricted')
            self.assertEqual(read(server, ben, ['record', 'public']), 'visible')
            with self.assertRaises(PermissionError):
                read(server, ben, ['record', 'secret'])
            with self.assertRaises(PermissionError):
                read(server, ben, ['record', 'ping'])
            self.assertEqual(json.loads(server.run_batch(
                ada, [['call', ['record', 'ping'], method, [], {}]])), {'ok': ['visible']})
            with self.assertRaises(PermissionError):
                server.run_batch(ben, [['call', ['record', 'ping'], method, [], {}]])
        with Storage(restored) as db:
            db.check_integrity()

import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from pyrsisto import Storage
from pyrsisto.access import grant, issue_token
from pyrsisto.backup import backup_database, restore_database
from pyrsisto.backend import wal_supported
from pyrsisto.client import Client
from pyrsisto.service import AlreadyCommitted, Server, request
from pyrsisto.workers import ExecutionGrant


class Backups(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)

    def exercise(self, mode):
        path = self.folder / 'live.db'
        address = self.folder / 'service.sock'
        snapshot = self.folder / 'backup.db'
        restored = self.folder / 'restored.db'
        with Storage(path, journal_mode=mode) as db, db.transaction():
            db.account = db.Object()
            db.account.balance = 10
            db.account.history = [1]
            db.alias = db.account
            db.account.add = db.Method('def add(self, n): self.balance += n; return self.balance')
            token = issue_token(db, 'ada')
            other = issue_token(db, 'ben')
            grant(db, db, 'read', user='ada')
            grant(db, db.account, 'write', user='ada')
            grant(db, db.account.history, 'write', user='ada')
            digest = db.account.add.digest
        with Server(path, address, executions=[ExecutionGrant(digest, users=['ada'], readonly=False)]) as server:
            thread = threading.Thread(target=server.serve_forever, args=(0.01,))
            thread.start()
            try:
                client = Client(address, token)
                first_id = client.new_request_id()
                self.assertEqual(client.with_request_id(first_id).account.add(5), 15)
                backup_database(path, snapshot)
                self.assertEqual(client.account.add(7), 22)
                self.assertEqual(snapshot.stat().st_mode & 0o777, 0o600)
                with self.assertRaises(FileExistsError):
                    backup_database(path, snapshot)
                restore_database(snapshot, restored)
            finally:
                server.shutdown()
                thread.join()
        with Storage(restored) as db:
            db.check_integrity()
            self.assertEqual(db._db.execute('PRAGMA journal_mode').fetchone(), (mode,))
            self.assertEqual(db.account.balance, 15)
            self.assertEqual(db.account.history[:], [1])
            self.assertEqual(db.alias._id, db.account._id)
            self.assertEqual(db.account.add.digest, digest)
        second_address = self.folder / 'restored.sock'
        with Server(restored, second_address, executions=[ExecutionGrant(digest, users=['ada'], readonly=False)]) as server:
            self.assertTrue(server.committed(token, first_id))
            with self.assertRaises(PermissionError):
                server.run_batch(other, [['get', ['account', 'balance']]])
            with self.assertRaises(AlreadyCommitted):
                server.run_batch(token, [['call', ['account', 'add'], digest, [5], {}]], first_id)
            self.assertEqual(server.run_batch(token, [['get', ['account', 'balance']]]), b'{"ok":[15]}\n')
            self.assertEqual(server.run_batch(token, [['call', ['account', 'add'], digest, [1], {}]]),
                             b'{"ok":[16]}\n')
        with Storage(restored) as db:
            db.check_integrity()

    def test_rollback_snapshot(self):
        self.exercise('delete')

    @unittest.skipUnless(wal_supported(sqlite3.sqlite_version_info), 'requires patched SQLite')
    def test_wal_snapshot(self):
        self.exercise('wal')

    def test_rejects_existing_or_public_destination(self):
        path = self.folder / 'live.db'
        with Storage(path) as db:
            db.value = 1
        output = self.folder / 'existing.db'
        output.write_text('keep')
        with self.assertRaises(FileExistsError):
            backup_database(path, output)
        self.assertEqual(output.read_text(), 'keep')
        public = self.folder / 'public'
        public.mkdir(mode=0o755)
        with self.assertRaises(PermissionError):
            backup_database(path, public / 'copy.db')
        self.assertFalse((public / 'copy.db').exists())

    def test_snapshot_during_writes(self):
        for mode in ('delete', 'wal'):
            if mode == 'wal' and not wal_supported(sqlite3.sqlite_version_info):
                continue
            with self.subTest(mode=mode):
                self._snapshot_during_writes(mode)

    def _snapshot_during_writes(self, mode):
        folder = self.folder / mode
        folder.mkdir(mode=0o700)
        path = folder / 'live.db'
        address = folder / 'service.sock'
        snapshot = folder / 'backup.db'
        with Storage(path, journal_mode=mode) as db, db.transaction():
            db.left = 0
            db.right = 0
            db.padding = 'x' * 4_000_000
            token = issue_token(db, 'ada')
            grant(db, db, 'write', user='ada')
        with Server(path, address) as server:
            thread = threading.Thread(target=server.serve_forever, args=(0.01,))
            thread.start()
            try:
                started = threading.Event()
                finished = threading.Event()

                def update():
                    try:
                        for value in range(1, 12):
                            request(address, token, [['set', ['left'], value],
                                                     ['set', ['right'], value]])
                            started.set()
                    finally:
                        finished.set()

                writer = threading.Thread(target=update)
                writer.start()
                self.assertTrue(started.wait(10))
                backup_database(path, snapshot)
                self.assertTrue(finished.wait(10))
                writer.join()
            finally:
                server.shutdown()
                thread.join()
        with Storage(snapshot, readonly=True) as db:
            db.check_integrity()
            self.assertEqual(db.left, db.right)
            self.assertTrue(1 <= db.left <= 11)
        with Storage(path) as db:
            self.assertEqual((db.left, db.right), (11, 11))

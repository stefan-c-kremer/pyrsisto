"""Disposable backup and restore check for a larger Pyrsisto object graph."""
import sqlite3
import tempfile
import time
from pathlib import Path

from pyrsisto import Storage
from pyrsisto.access import grant, issue_token
from pyrsisto.backup import backup_database, restore_database
from pyrsisto.backend import wal_supported


def run(mode):
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        live, copy, restored = (root / name for name in ('live.db', 'copy.db', 'restored.db'))
        with Storage(live, journal_mode=mode) as db, db.transaction():
            db.records = db.Dict()
            db.aliases = db.Dict()
            token = issue_token(db, 'tester')
            grant(db, db, 'read', user='tester')
            grant(db, db.records, 'read', user='tester')
            grant(db, db.aliases, 'read', user='tester')
            for index in range(500):
                record = db.Object()
                record.number = index
                record.payload = 'x' * 1024
                db.records[str(index)] = record
                grant(db, record, 'read', user='tester')
                if index % 10 == 0:
                    db.aliases[str(index)] = record
        start = time.perf_counter()
        backup_database(live, copy)
        copied = time.perf_counter()
        restore_database(copy, restored)
        restored_at = time.perf_counter()
        with Storage(restored) as db:
            db.check_integrity()
            assert len(db.records) == 500 and len(db.aliases) == 50
            for index in range(500):
                assert db.records[str(index)].number == index
                if index % 10 == 0:
                    assert db.aliases[str(index)]._id == db.records[str(index)]._id
            assert db._db.execute('SELECT count(*) FROM grants').fetchone()[0] == 503
            assert db._db.execute('SELECT count(*) FROM credentials').fetchone()[0] == 1
            assert db._db.execute('PRAGMA journal_mode').fetchone()[0] == mode
        print(mode, 'source bytes', live.stat().st_size, 'copy bytes', copy.stat().st_size,
              'backup ms', round((copied-start)*1000, 1),
              'restore ms', round((restored_at-copied)*1000, 1), flush=True)


if __name__ == '__main__':
    run('delete')
    if wal_supported(sqlite3.sqlite_version_info):
        run('wal')

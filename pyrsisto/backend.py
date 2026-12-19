"""Local SQLite connection policy and format checks for Pyrsisto."""
import os
import sqlite3
import stat
from pathlib import Path

VERSION = 3
APP_ID = 0x50595253  # PYRS


def _private_file(path, readonly):
    # Use only paths in a trusted directory. Do not change existing permissions.
    if not readonly:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise PermissionError("Use a regular database file without links")
    if os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
        raise PermissionError("Database must be owner-only and owned by this user")


def wal_supported(version):
    # SQLite's WAL-reset race was also fixed on two maintenance branches.
    return version >= (3, 51, 3) or version in ((3, 44, 6), (3, 50, 7))


def require_wal():
    if not wal_supported(sqlite3.sqlite_version_info):
        raise RuntimeError(
            f"SQLite {sqlite3.sqlite_version} lacks a confirmed WAL-reset fix. "
            "Use SQLite 3.51.3 or newer, 3.44.6 or 3.50.7 for WAL."
        )


def connect(path, readonly, *, pooled=False, journal_mode=None):
    if journal_mode not in (None, "wal", "delete"):
        raise ValueError("journal_mode must be 'wal', 'delete' or None")
    if journal_mode == "wal":
        require_wal()
    memory = os.fspath(path) == ":memory:"
    if memory:
        if journal_mode is not None:
            raise ValueError("Journal selection requires a file")
        if readonly:
            raise ValueError("A read-only connection needs an existing file")
        target = ":memory:"
    else:
        path = Path(path).absolute()
        _private_file(path, readonly)
        target = path.as_uri() + ("?mode=ro" if readonly else "?mode=rw")
    db = sqlite3.connect(target, uri=True, isolation_level=None, check_same_thread=not pooled)
    try:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA foreign_keys=ON")
        if readonly:
            db.execute("PRAGMA query_only=ON")
        else:
            db.execute("PRAGMA synchronous=EXTRA")
            db.execute("PRAGMA fullfsync=ON")
        current = db.execute("PRAGMA journal_mode").fetchone()[0]
        if current == "wal":
            require_wal()
        if not memory and current not in ("delete", "wal"):
            raise ValueError("Unsupported journal mode")
        if readonly and journal_mode and journal_mode != current:
            raise ValueError("A reader cannot change journal mode")
        if not readonly:
            db.execute("BEGIN IMMEDIATE")
        if not readonly and not db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
            db.execute("CREATE TABLE pyrsist_nodes (id TEXT PRIMARY KEY, body TEXT NOT NULL)")
            db.execute("INSERT INTO pyrsist_nodes VALUES ('root', '{}')")
            db.execute("""CREATE TABLE entries (
                node TEXT NOT NULL REFERENCES pyrsist_nodes(id),
                key TEXT NOT NULL, value TEXT NOT NULL, UNIQUE(node,key))""")
            # TEXT mapping keys and INTEGER list indices are distinct.
            db.execute("""CREATE TABLE refs (
                parent TEXT NOT NULL REFERENCES pyrsist_nodes(id),
                slot NOT NULL, child TEXT NOT NULL REFERENCES pyrsist_nodes(id),
                owning INTEGER NOT NULL CHECK(owning IN (0,1)),
                PRIMARY KEY(parent,slot))""")
            db.execute("CREATE UNIQUE INDEX one_owner ON refs(child) WHERE owning=1")
            db.execute("CREATE INDEX incoming ON refs(child)")
            db.execute("CREATE INDEX entry_order ON entries(node)")
            db.execute("""CREATE TABLE credentials (
                user TEXT PRIMARY KEY, digest BLOB UNIQUE NOT NULL)""")
            db.execute("""CREATE TABLE members (
                user TEXT, team TEXT, PRIMARY KEY(user,team))""")
            db.execute("""CREATE TABLE grants (
                node TEXT REFERENCES pyrsist_nodes(id), subject TEXT,
                writable INTEGER NOT NULL, PRIMARY KEY(node,subject))""")
            db.execute(f"PRAGMA application_id={APP_ID}")
            db.execute(f"PRAGMA user_version={VERSION}")
        if (db.execute("PRAGMA application_id").fetchone()[0] != APP_ID or
                db.execute("PRAGMA user_version").fetchone()[0] not in (VERSION, 4)):
            raise ValueError("Expected Pyrsisto v3 or v4. Earlier formats have no ownership metadata.")
        if not db.execute("SELECT 1 FROM pyrsist_nodes WHERE id='root'").fetchone():
            raise ValueError("Missing Pyrsisto root")
        db.commit()
        # Changing mode is persistent. Validate the Pyrsisto schema first.
        if journal_mode is not None and journal_mode != current:
            actual = db.execute("PRAGMA journal_mode=" + journal_mode).fetchone()[0]
            if actual != journal_mode:
                raise RuntimeError(f"Could not select {journal_mode} journaling")
        if not readonly and (journal_mode or current) == "wal":
            if db.execute("PRAGMA wal_autocheckpoint=1000").fetchone() != (1000,):
                raise RuntimeError("Could not enable WAL autocheckpoints")
        return db
    except BaseException:
        db.close()
        raise

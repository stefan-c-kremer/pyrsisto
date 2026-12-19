"""Per-principal retry windows. All operations use the service transaction."""
import re
from uuid import uuid4

DEFAULT_LIMIT = 10_000


class AlreadyCommitted(RuntimeError):
    """The same user already committed this exact request."""


class RequestConflict(RuntimeError):
    """The same user committed a different operation with this ID."""


class RequestExpired(RuntimeError):
    """The outcome is unknown. Never automatically resubmit under another ID."""


class ReceiptLimitReached(RuntimeError):
    """An opaque ID cannot safely be forgotten to make room for another."""


def check_id(value):
    # '~' was never legal in opaque IDs. Older services reject these IDs.
    if type(value) is not str or not re.fullmatch(
        r"(?:[A-Za-z0-9_.:-]{1,128}|~[1-9][0-9]{0,18}\.[0-9a-f]{32})", value
    ):
        raise ValueError("Expected a server-issued ID or 1–128 ASCII letters, digits or _ . : -")


def _exists(conn, table):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def _next(conn, user):
    row = conn.execute(
        "SELECT seq FROM rolling_receipts WHERE user=? ORDER BY seq DESC LIMIT 1", (user,)
    ).fetchone()
    return row[0] + 1 if row else 1


def issue(conn, user):
    # Issuance is read-only. Concurrent callers share a position but not a UUID.
    position = _next(conn, user) if _exists(conn, "rolling_receipts") else 1
    return f"~{position}.{uuid4().hex}"


def _lookup(conn, user, key):
    rolling = key.startswith("~")
    table = "rolling_receipts" if rolling else "request_receipts"
    exists = _exists(conn, table)
    if exists:
        row = conn.execute(
            f"SELECT fingerprint FROM {table} WHERE user=? AND request_id=?", (user, key)
        ).fetchone()
        if row:
            return row[0]
    if rolling:
        position = int(key[1:key.index(".")])
        if exists:
            first = conn.execute(
                "SELECT seq FROM rolling_receipts WHERE user=? ORDER BY seq LIMIT 1", (user,)
            ).fetchone()
            # Every evicted key was issued at or before its commit position.
            # A retained late commit wins over this test, even after a resize.
            if first and position < first[0]:
                raise RequestExpired(key)
        if position > (_next(conn, user) if exists else 1):
            raise ValueError("Request ID is ahead of this database")
    return None


def committed(conn, user, key):
    check_id(key)
    return _lookup(conn, user, key) is not None


def reserve(conn, user, key, fingerprint, limit):
    """Reserve and prune under BEGIN IMMEDIATE. Failure rolls both back."""
    previous = _lookup(conn, user, key)
    if previous is not None:
        if previous != fingerprint:
            raise RequestConflict(key)
        raise AlreadyCommitted(key)

    if key.startswith("~"):
        conn.execute("""CREATE TABLE IF NOT EXISTS rolling_receipts (
            user TEXT NOT NULL, seq INTEGER NOT NULL, request_id TEXT NOT NULL,
            fingerprint BLOB NOT NULL, PRIMARY KEY(user, seq),
            UNIQUE(user, request_id)) WITHOUT ROWID""")
        seq = _next(conn, user)
        conn.execute("INSERT INTO rolling_receipts VALUES (?,?,?,?)",
                     (user, seq, key, fingerprint))
        # Always retain the newest row. Its sequence survives restarts.
        if seq > limit:
            conn.execute("DELETE FROM rolling_receipts WHERE user=? AND seq<=?",
                         (user, seq-limit))
    else:
        conn.execute("""CREATE TABLE IF NOT EXISTS request_receipts (
            user TEXT NOT NULL, request_id TEXT NOT NULL, fingerprint BLOB NOT NULL,
            PRIMARY KEY(user, request_id)) WITHOUT ROWID""")
        count = conn.execute(
            "SELECT count(*) FROM request_receipts WHERE user=?", (user,)
        ).fetchone()[0]
        if count >= limit:
            raise ReceiptLimitReached(key)
        conn.execute("INSERT INTO request_receipts VALUES (?,?,?)", (user, key, fingerprint))

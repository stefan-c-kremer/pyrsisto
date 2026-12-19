"""Compare journal modes in disposable databases only. No backend policy change."""
import platform
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

from benchmark_requests import read, nested, advance, advance_nested, measure
from pyrsisto import Storage
from pyrsisto.access import grant, issue_token
from pyrsisto.client import Client
from pyrsisto.service import Server
from pyrsisto.workers import ExecutionGrant


def configure(conn, mode):
    settings = {name: conn.execute("PRAGMA " + name).fetchone()[0]
                for name in ("journal_mode", "synchronous", "fullfsync", "wal_autocheckpoint")}
    if list(settings.values()) != [mode, 3, 1, 1000]:
        raise RuntimeError(settings)
    print(settings, flush=True)


def run(folder, mode, *, sustained=False):
    path = Path(folder) / "db"
    address = Path(folder) / "service.sock"
    with Storage(path) as db, db.transaction():
        db.counter = db.Object()
        counter = db.counter
        counter.value = 0
        token = issue_token(db, "demo")
        grant(db, db, "read", user="demo")
        grant(db, counter, "write", user="demo")
        rules = []
        for fn in (read, nested, advance, advance_nested):
            counter[fn.__name__] = db.Method(fn)
            rules.append(ExecutionGrant(counter[fn.__name__].digest, users=["demo"],
                                        readonly=fn in (read, nested)))
    with Server(path, address, executions=rules, worker_count=2, journal_mode=mode) as server:
        conn = server.db._db
        configure(conn, mode)
        for reader in server.connections[1:]:
            reader._db.execute("SELECT * FROM credentials").fetchall()
            if reader._db.execute("PRAGMA journal_mode").fetchone()[0] != mode:
                raise RuntimeError("reader journal mode mismatch")
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            counter = Client(address, token).counter
            get, put = counter.nested, counter.advance_nested
            measure("warmup", 8, 80, lambda _: get(), counter)
            for clients in (1, 8):
                measure("nested read", clients, 800, lambda _: get(), counter)
                measure("nested increment", clients, 120, lambda _: put(), counter, 1)
                measure("nested 90R/10W", clients, 1600,
                        lambda i: get() if i % 10 else put(), counter, 1, mixed=True)
            if sustained:
                # A changed WAL header salt indicates reuse after a checkpoint.
                wal = Path(str(path) + "-wal")
                salts = set()
                for i in range(10):
                    measure("extended 90R/10W", 8, 4000,
                            lambda i: get() if i % 10 else put(), counter, 1, mixed=True)
                    with wal.open("rb") as stream:
                        header = stream.read(32)
                    if len(header) != 32:
                        raise AssertionError("missing WAL header")
                    salts.add(header[16:24])
                    print("round", i+1, "WAL bytes", wal.stat().st_size,
                          "distinct salts", len(salts), flush=True)
                if len(salts) < 4:
                    raise AssertionError("insufficient WAL reuse")
            if mode == "wal":
                start = time.perf_counter()
                status = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                print("final checkpoint ms", round(1000*(time.perf_counter()-start), 3), status)
                if status != (0, 0, 0):
                    raise RuntimeError(status)
        finally:
            server.shutdown()
            thread.join()
    with Storage(path, readonly=True) as db:
        db.check_integrity()
        expected = 4560 if sustained else 560
        if db.counter.value != expected:
            raise AssertionError(db.counter.value)
        print("reopened, verified", expected, "increments and integrity", flush=True)


if __name__ == "__main__":
    import argparse
    from pyrsisto.backend import require_wal
    parser = argparse.ArgumentParser()
    parser.add_argument("--sustained", action="store_true")
    args = parser.parse_args()
    require_wal()
    print(platform.python_version(), platform.system(), platform.machine(), sqlite3.sqlite_version)
    print("operation                C     n    p50 ms    p95 ms      req/s")
    for mode in (("wal",) if args.sustained else ("delete", "wal", "wal", "delete")):
        with tempfile.TemporaryDirectory() as folder:
            run(folder, mode, sustained=args.sustained)

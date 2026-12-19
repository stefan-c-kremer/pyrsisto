"""Kill disposable Pyrsisto writers. Run with python3 -B journal_recovery.py."""
import multiprocessing as mp
import signal
import sqlite3
import tempfile
import time
from pathlib import Path

from pyrsisto import Storage


def writer(path, mode, stage, pipe):
    with Storage(path, journal_mode=mode) as db:
        conn = db._db
        if conn.execute("PRAGMA journal_mode").fetchone()[0] != mode:
            raise RuntimeError(mode)
        conn.execute("PRAGMA cache_size=8")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        with db.transaction():
            db.left = 60
            db.right = 40
            db.log = [1]
        pipe.send("committed")
        if stage != "committed":
            with db.transaction():
                db.left = 20
                db.right = 80
                db.log.append(2)
                db.payload = "x" * 524288
                pipe.send("dirty")
                if stage == "dirty":
                    pipe.recv()
            pipe.send("second")
        pipe.recv()


def trial(path, mode, stage, delay):
    parent, child = mp.Pipe()
    proc = mp.Process(target=writer, args=(path, mode, stage, child))
    proc.start()
    child.close()
    try:
        for expected in (["committed"] if stage == "committed" else ["committed", "dirty"]):
            if not parent.poll(15) or parent.recv() != expected:
                raise RuntimeError("unexpected writer state")
        if delay:
            time.sleep(delay)
        proc.kill()
        proc.join(10)
        if proc.exitcode != -signal.SIGKILL:
            raise RuntimeError(proc.exitcode)
        try:
            acknowledged = parent.recv() == "second"
        except EOFError:
            acknowledged = False
    finally:
        parent.close()
        if proc.is_alive():
            proc.kill()
            proc.join()
    sidecar = Path(str(path) + ("-wal" if mode == "wal" else "-journal"))
    if (mode == "wal" or stage == "dirty") and sidecar.stat().st_size < 512:
        raise AssertionError("missing journal")
    start = time.perf_counter()
    with Storage(path) as db:
        elapsed = (time.perf_counter()-start)*1000
        if db._db.execute("PRAGMA journal_mode").fetchone()[0] != mode:
            raise AssertionError("mode changed during recovery")
        db.check_integrity()
        state = (db.left, db.right, db.log[:], set(db))
        base = {"left", "right", "log"}
        if state == (60, 40, [1], base) and not acknowledged:
            version = 1
        elif (state == (20, 80, [1, 2], base | {"payload"}) and
              stage == "race" and db.payload == "x"*524288):
            version = 2
        else:
            raise AssertionError((stage, state, acknowledged))
    return version, acknowledged, elapsed


if __name__ == "__main__":
    from pyrsisto.backend import require_wal
    require_wal()
    print("SQLite", sqlite3.sqlite_version)
    for mode in ("delete", "wal"):
        for stage, delays in [("committed", [0]*3), ("dirty", [0]*3),
                              ("race", [0, .001, .003, .006, .010, .025]*2)]:
            results = []
            for delay in delays:
                with tempfile.TemporaryDirectory() as folder:
                    results.append(trial(Path(folder)/"db", mode, stage, delay))
            print(mode, stage, "trials", len(results), "second committed",
                  sum(v == 2 for v, _, _ in results), "second acknowledged",
                  sum(a for _, a, _ in results), "Storage reopen ms",
                  [round(t, 2) for _, _, t in results], flush=True)

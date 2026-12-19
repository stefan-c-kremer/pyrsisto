"""Local storage microbenchmark. No historical files are opened."""
import platform
import sqlite3
import statistics
import tempfile
import time
from pathlib import Path

from pyrsisto import Storage


def measure(label, repeats, operation):
    durations = []
    for i in range(repeats):
        start = time.perf_counter_ns()
        operation(i)
        durations.append((time.perf_counter_ns() - start) / 1000)
    print(f"{label:30s} {repeats:5d}   {statistics.median(durations):9.1f}   "
          f"{sorted(durations)[(95 * repeats - 1) // 100]:9.1f}")


def run():
    print(platform.python_version(), platform.system(), platform.machine(), sqlite3.sqlite_version)
    print("operation                          n   median µs      p95 µs")
    with tempfile.TemporaryDirectory() as tmp, Storage(Path(tmp) / "bench.db") as db:
        print("journal, sync, fullfsync", [db._db.execute("PRAGMA " + key).fetchone()[0]
                                           for key in ("journal_mode", "synchronous", "fullfsync")])
        db.records = db.Dict()
        records = db.records
        for size in (100, 10000):
            # Bulk setup for the original v1 format avoids timing 10k commits.
            if db._db.execute("PRAGMA user_version").fetchone()[0] == 1:
                with records._edit() as data:
                    data.update({str(i): i for i in range(size)})
            else:
                with db.transaction():
                    for i in range(size):
                        records[str(i)] = i
            measure(f"read key, {size} keys", 500, lambda i: records[str(i * 97 % size)])
            measure(f"commit key, {size} keys", 40, lambda i: records.__setitem__("0", -i))
        if hasattr(type(db), "transaction"):
            def batch(i):
                with db.transaction():
                    for j in range(100):
                        records[str(j)] = i + j
            measure("commit 100 keys, 10000 keys", 30, batch)


if __name__ == "__main__":
    run()

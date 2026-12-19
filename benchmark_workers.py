"""Small local worker benchmark. Uses temporary data and a private Unix socket."""
import platform
import sqlite3
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path

from pyrsisto import Storage
from pyrsisto.access import grant, issue_token
from pyrsisto.client import Client
from pyrsisto.service import Server
from pyrsisto.workers import ExecutionGrant


def read(self):
    return self.value


def advance(self):
    self.value += 1
    return self.value


def measure(label, operation, n):
    samples = []
    for _ in range(n):
        started = time.perf_counter_ns()
        operation()
        samples.append((time.perf_counter_ns() - started) / 1e6)
    p95 = sorted(samples)[(n * 95 - 1) // 100]
    print(f"{label:34s}{n:5d}{statistics.median(samples):12.3f}{p95:12.3f}")


def main():
    print(sys.version.split()[0], platform.system(), platform.machine(), sqlite3.sqlite_version)
    print(f"{'operation':34s}{'n':>5s}{'median ms':>12s}{'p95 ms':>12s}")
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "store.db"
        address = Path(folder) / "service.sock"
        with Storage(path) as db, db.transaction():
            db.counter = db.Object()
            db.counter.value = 0
            db.counter.read = db.Method(read)
            db.counter.advance = db.Method(advance)
            token = issue_token(db, "demo")
            grant(db, db, "read", user="demo")
            grant(db, db.counter, "write", user="demo")
            rules = [ExecutionGrant(db.counter.read.digest, users=["demo"]),
                     ExecutionGrant(db.counter.advance.digest, users=["demo"], readonly=False)]
        with Server(path, address, executions=rules) as server:
            thread = threading.Thread(target=server.serve_forever, args=(0.01,))
            thread.start()
            try:
                client = Client(address, token)
                counter = client.counter
                method = counter.read
                write = counter.advance
                measure("first call including startup", method, 1)
                measure("socket field read", lambda: counter.value, 300)
                measure("worker read via saved method", method, 300)
                measure("worker read via full path", lambda: client.counter.read(), 300)
                measure("worker increment and commit", write, 40)
                assert counter.value == 40
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    main()

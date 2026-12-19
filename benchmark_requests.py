"""Local request benchmark. Run from storserv with python3 -B benchmark_requests.py."""
import platform
import sqlite3
import statistics
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pyrsisto import Storage
from pyrsisto.access import grant, issue_token
from pyrsisto.client import Client
from pyrsisto.service import Server, request
from pyrsisto.workers import ExecutionGrant


def read(self, n=1):
    total = 0
    for _ in range(n):
        total += self.value
    return total


def nested(self):
    return self.read()


def pause(self):
    import time
    time.sleep(0.005)
    return self.value


def advance(self):
    self.value += 1
    return self.value


def advance_nested(self):
    return self.advance()


def advance_ten(self):
    for _ in range(10):
        self.value += 1
    return self.value


def measure(label, clients, count, operation, counter, delta=0, mixed=False):
    # Synchronized closed-loop clients. Exclude thread creation and verification.
    before = counter.value
    starts = []
    barrier = threading.Barrier(clients, action=lambda: starts.append(time.perf_counter_ns()))

    def run(client):
        samples = []
        writes = []
        barrier.wait(timeout=10)
        for i in range(client, count, clients):
            index = (i // clients + client) if mixed else i
            start = time.perf_counter_ns()
            result = operation(index)
            end = time.perf_counter_ns()
            writing = bool(delta and (not mixed or index % 10 == 0))
            samples.append(((end - start) / 1e6, writing))
            if writing:
                writes.append(result)
            elif not mixed and result != before:
                raise AssertionError((label, result, before))
            elif mixed and not before <= result <= before + count // 10:
                raise AssertionError(result)
        return samples, writes, end

    with ThreadPoolExecutor(clients) as pool:
        runs = list(pool.map(run, range(clients)))
    seconds = (max(end for _, _, end in runs) - starts[0]) / 1e9
    times = sorted(t for samples, _, _ in runs for t, _ in samples)
    writes = sorted(w for _, values, _ in runs for w in values)
    after = before + delta * (count // 10 if mixed else count)
    if counter.value != after or (delta and writes != list(range(before + delta, after + 1, delta))):
        raise AssertionError(f"Incorrect updates in {label}")
    breakdown = ""
    if mixed:
        for flag, name in ((False, "read"), (True, "write")):
            group = sorted(t for samples, _, _ in runs for t, w in samples if w == flag)
            breakdown += f"  {name} p95 {group[(95*len(group)-1)//100]:.3f} ms"
    print(f"{label:23} {clients:2} {count:5} {statistics.median(times):9.3f}"
          f" {times[(95*count-1)//100]:9.3f} {count/seconds:10.1f}{breakdown}", flush=True)


def suite(address, token, workers):
    client = Client(address, token)
    counter = client.counter
    lookup, helper, update = counter.read, counter.nested, counter.advance_nested
    print(f"\nworkers={workers}")
    print("operation                C     n    p50 ms    p95 ms      req/s")
    measure("first worker call", 1, 1, lambda _: helper(), counter)
    # Force all lazy slots to start before measuring concurrent use.
    wait = counter.pause
    with ThreadPoolExecutor(workers) as pool:
        list(pool.map(lambda _: wait(), range(workers)))
    if workers == 2:
        get = ["get", ["counter", "value"]]
        inc = ["increment", ["counter", "value"], 1]
        for label, op in [
            ("full path nested", lambda _: client.counter.nested()),
            ("worker 0 reads", lambda _: lookup(0)),
        ]:
            measure(label, 1, 800, op, counter)
        write = counter.advance
        ten = counter.advance_ten
        for label, op, delta in [
            ("socket increment", lambda _: request(address, token, [inc])[0], 1),
            ("worker increment", lambda _: write(), 1),
            ("nested increment", lambda _: update(), 1),
            ("worker 10 increments", lambda _: ten(), 10),
            ("batch 10 increments", lambda _: request(address, token, [inc]*10)[-1], 10),
        ]:
            measure(label, 1, 100, op, counter, delta)
    for clients in (1, 4, 8):
        if workers == 2:
            measure("socket field", clients, 1600, lambda _: counter.value, counter)
            measure("worker read", clients, 1600, lambda _: lookup(), counter)
            measure("worker 10 reads", clients, 800, lambda _: lookup(10) / 10, counter)
            measure("batch 10 reads", clients, 800,
                    lambda _: sum(request(address, token, [get]*10)) / 10, counter)
        measure("nested read", clients, 1600, lambda _: helper(), counter)
        measure("5ms wait + read", clients, 160, lambda _: wait(), counter)
        if workers == 2 or clients == 8:
            measure("nested 90R/10W", clients, 800,
                    lambda i: helper() if i % 10 else update(), counter, 1, mixed=True)
        if workers == 2 and clients > 1:
            measure("nested increment", clients, 120, lambda _: update(), counter, 1)


def main():
    print(platform.python_version(), platform.system(), platform.machine(), sqlite3.sqlite_version)
    for workers in (2, 1, 4):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "store.db"
            address = Path(folder) / "service.sock"
            with Storage(path) as db, db.transaction():
                db.counter = db.Object()
                counter = db.counter
                counter.value = 0
                token = issue_token(db, "demo")
                grant(db, db, "read", user="demo")
                grant(db, counter, "write", user="demo")
                rules = []
                for fn in (read, nested, pause, advance, advance_nested, advance_ten):
                    counter[fn.__name__] = db.Method(fn)
                    rules.append(ExecutionGrant(counter[fn.__name__].digest, users=["demo"],
                                                readonly=fn in (read, nested, pause)))
            with Server(path, address, executions=rules, worker_count=workers) as server:
                if workers == 2:
                    print({k: server.db._db.execute("PRAGMA " + k).fetchone()[0]
                           for k in ("journal_mode", "synchronous", "fullfsync")})
                thread = threading.Thread(target=server.serve_forever, args=(0.01,))
                thread.start()
                try:
                    suite(address, token, workers)
                finally:
                    server.shutdown()
                    thread.join()
            with Storage(path) as db:
                db.check_integrity()


if __name__ == "__main__":
    main()

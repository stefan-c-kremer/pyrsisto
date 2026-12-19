"""Disposable local comparison. The filesystem fixture is NOT a general service."""
import fcntl
import hashlib
import json
import os
import platform
import sqlite3
import statistics
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pyrsisto import Storage
from pyrsisto.access import grant, issue_token, set_groups
from pyrsisto.service import Server, _frame, request


BRANCH = ["site", "pages", "article"]


def sync(fd):
    if hasattr(fcntl, "F_FULLFSYNC"):
        fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
    else:
        os.fsync(fd)


def replace(path, value, checkpoint=lambda phase: None):
    """One durable key replacement. Caller holds the sole writer lock."""
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(json.dumps(value).encode())
            stream.flush()
            sync(fd)
        checkpoint("before")
        os.replace(tmp, path)
        checkpoint("after")
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            sync(directory)
        finally:
            os.close(directory)
    finally:
        Path(tmp).unlink(missing_ok=True)


def load(path):
    return json.loads(path.read_bytes())


class FileFixture(Server):
    """Only synthetic numeric keys on one object. Scalar get and increment."""
    def run_batch(self, token, ops):
        folder = self.database.parent / "files"
        if len(ops) != 1:
            raise ValueError
        op = ops[0]
        action, path = op[:2]
        if path[:-1] not in ([], BRANCH) or type(path[-1]) is not str or not path[-1].isascii() or not path[-1].isdigit():
            raise ValueError
        user = load(folder / "tokens").get(hashlib.sha256(token.encode()).hexdigest())
        if not user:
            raise PermissionError
        groups = load(folder / "groups")[user]
        for segment in path[:-1]:
            rights = load(folder / "permissions")
            if not any(rights.get(g) in ("read", "write") for g in groups):
                raise PermissionError
            folder = folder / segment
        rights = load(folder / "permissions")
        allowed = {rights.get(group) for group in groups}
        field = folder / path[-1]
        if action == "get" and allowed.intersection({"read", "write"}):
            return _frame({"ok": [load(field)]})
        if action == "increment" and "write" in allowed and type(op[2]) is int:
            with self.writer:
                value = load(field) + op[2]
                replace(field, value)
                return _frame({"ok": [value]})
        raise PermissionError


def prepare(root):
    folder = root / "files"
    folder.mkdir(mode=0o700)
    with Storage(root / "store.db") as db, db.transaction():
        token = issue_token(db, "demo")
        set_groups(db, "demo", ["editors"])
        grant(db, db, "write", group="editors")
        (folder / "tokens").write_text(json.dumps({hashlib.sha256(token.encode()).hexdigest(): "demo"}))
        (folder / "groups").write_text('{"demo":["editors"]}')
        (folder / "permissions").write_text('{"editors":"write"}')
        child, nested = db, folder
        for name in BRANCH:
            child[name] = db.Object()
            child = child[name]
            grant(db, child, "write", group="editors")
            nested = nested / name
            nested.mkdir(mode=0o700)
            (nested / "permissions").write_text('{"editors":"write"}')
        for i in range(100):
            child[str(i)] = i
            (nested / str(i)).write_text(str(i))
        for i in range(10000):
            db[str(i)] = i
            (folder / str(i)).write_text(str(i))
    return token


def report(name, durations, elapsed):
    p95 = sorted(durations)[(95 * len(durations) - 1) // 100]
    print(f"{name:32s} {len(durations):5d} {statistics.median(durations):9.1f} "
          f"{p95:9.1f} {len(durations) / elapsed:8.1f}", flush=True)


def time_calls(name, func, count, workers=1):
    def run(i):
        start = time.perf_counter_ns()
        func(i)
        return (time.perf_counter_ns() - start) / 1000
    with ThreadPoolExecutor(workers) as pool:
        start = time.perf_counter()
        durations = list(pool.map(run, range(count))) if workers > 1 else list(map(run, range(count)))
        report(name, durations, time.perf_counter() - start)


def main():
    print(platform.python_version(), platform.system(), platform.machine(), sqlite3.sqlite_version)
    print("operation                            n median µs    p95 µs    ops/s")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        database = root / "store.db"
        folder = root / "files"
        token = prepare(root)
        for label, path in [("files", folder), ("sqlite", database)]:
            files = [p for p in path.rglob("*") if p.is_file()] if path.is_dir() else [path]
            print(label, "allocated file bytes", sum(p.stat().st_blocks * 512 for p in files))
        with Storage(database) as db:
            time_calls("sqlite direct get", lambda i: db[str(i*97 % 10000)], 1000)
            time_calls("files direct get", lambda i: load(folder / str(i*97 % 10000)), 1000)
            article = db.site.pages.article
            article_dir = folder.joinpath(*BRANCH)
            time_calls("sqlite nested get", lambda i: db.site.pages.article[str(i%100)], 1000)
            time_calls("files nested get", lambda i: load(folder.joinpath(*BRANCH, str(i%100))), 1000)
            time_calls("sqlite resolved get", lambda i: article[str(i%100)], 1000)
            time_calls("files resolved get", lambda i: load(article_dir / str(i%100)), 1000)
            time_calls("sqlite direct set", lambda i: db.__setitem__("0", i+1), 40)
            time_calls("files direct set", lambda i: replace(folder / "0", i+1), 40)
        for cls, label in [(Server, "sqlite"), (FileFixture, "files")]:
            address = root / "p.sock"
            with cls(database, address) as server:
                thread = threading.Thread(target=server.serve_forever, args=(0.01,))
                thread.start()
                try:
                    def read(i):
                        key = 1 + i * 97 % 9999
                        assert request(address, token, [["get", [str(key)]]]) == [key]
                    def mixed(i):
                        if i % 10:
                            read(i)
                        else:
                            request(address, token, [["increment", ["0"], 1]])
                    read(1)
                    time_calls(label + " socket get x8", read, 600, 8)
                    time_calls(label + " socket 90/10 x8", mixed, 400, 8)
                    assert request(address, token, [["get", ["0"]]]) == [80]
                    def nested(i):
                        k = 1 + i % 99
                        assert request(address, token, [["get", BRANCH + [str(k)]]]) == [k]
                    def nested_mix(i):
                        if i % 10:
                            nested(i)
                        else:
                            request(address, token, [["increment", BRANCH + ["0"], 1]])
                    time_calls(label + " nested get x8", nested, 600, 8)
                    time_calls(label + " nested 90/10 x8", nested_mix, 400, 8)
                    assert request(address, token, [["get", BRANCH + ["0"]]]) == [40]
                finally:
                    server.shutdown()
                    thread.join()


if __name__ == "__main__":
    main()

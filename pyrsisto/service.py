"""Bounded local JSON service. Only the owner process opens database files."""
import hashlib
import json
import math
import os
import queue
import socket
import socketserver
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from . import (BoundMethod, Storage, _Dict, _List, _Node, DeletionError, LinkedObjectError,
               LinkedSubtreeError, SubtreeError)
from .access import grant
from . import receipts
from .receipts import (AlreadyCommitted, RequestConflict, RequestExpired,
                       ReceiptLimitReached, check_id as _check_id)
from .workers import ExecutionGrant, Invocation, MethodFailure, WorkerPool
from . import hooks, UntrustedMethodError

LIMIT = 256 * 1024
OPS = {"call": 5, "keys": 2, "get": 2, "set": 3, "delete": 2, "increment": 3, "append": 3, "create": 3}


def _json_value(value, depth=0):
    # The service has a narrower contract than local Python. Reject inputs
    # that JSON would silently coerce, such as tuples and integer map keys.
    if depth > 24:
        raise ValueError("Nested value exceeds service depth limit")
    if type(value) is dict:
        for key, field in value.items():
            if type(key) is not str:
                raise TypeError("JSON object keys must be strings")
            _json_value(field, depth + 1)
    elif type(value) is list:
        for item in value:
            _json_value(item, depth + 1)
    elif type(value) is float:
        if not math.isfinite(value):
            raise ValueError("Expected a finite JSON number")
    elif type(value) not in (bool, str, type(None), int):
        raise TypeError("Use the local API for non-JSON values")


def _validate(ops):
    if type(ops) is not list or not 1 <= len(ops) <= 128:
        raise ValueError
    for op in ops:
        if type(op) is not list or not op or len(op) != OPS.get(op[0]):
            raise ValueError
        path = op[1]
        if type(path) is not list or len(path) > 32 or (not path and op[0] != "keys"):
            raise ValueError
        if any(type(k) not in (str, int) for k in path):
            raise ValueError
        if op[0] == "call":
            if (len(ops) != 1 or type(op[2]) is not str or type(op[3]) is not list
                    or type(op[4]) is not dict):
                raise ValueError
            _json_value(op[3])
            _json_value(op[4])
        if len(op) == 3:
            if op[0] in ("set", "append"):
                _json_value(op[2])
            elif type(op[2]) not in (str, int):
                raise ValueError


class _Batch:
    """All authorization and data operations run in one SQLite transaction."""

    def __init__(self, db, token, workers=None):
        self.workers = workers
        self.db = db
        row = db._db.execute("SELECT user FROM credentials WHERE digest=?",
                             (hashlib.sha256(token.encode()).digest(),)).fetchone()
        if row is None:
            raise PermissionError
        self.user = row[0]

    def require(self, node, write=False):
        if not isinstance(node, _Node):
            raise ValueError
        allowed = self.db._db.execute("""
            SELECT 1 FROM grants WHERE node=? AND writable>=? AND
            (subject=? OR subject IN (SELECT 'g:' || team FROM members WHERE user=?))
            LIMIT 1""", (node._id, int(write), "u:" + self.user, self.user)).fetchone()
        if not allowed:
            raise PermissionError

    def _copy(self, value):
        memo = {}
        result = self.db._copy_native(value, memo)
        for _, node in memo.values():
            grant(self.db, node, "write", user=self.user)
        return result

    def _keys(self, node):
        self.require(node)
        if not isinstance(node, _Dict):
            raise ValueError
        visible = []
        for key in node._keys():
            if type(key) not in (str, int):
                continue
            try:
                value = node[key]
                if isinstance(value, BoundMethod):
                    continue
                if isinstance(value, _Node):
                    self.require(value)
            except UntrustedMethodError:
                raise
            except PermissionError:
                continue
            visible.append(key)
        return visible

    def _approval(self, node, key, method):
        if (self.workers is None or not isinstance(method, BoundMethod)
                or method.__self__ is not node or method.key != key):
            raise PermissionError
        policy = self.workers.grants.get(method.digest)
        if policy is None:
            raise PermissionError
        policy.authorize(self)
        return policy

    @contextmanager
    def _as_user(self, user):
        previous = self.user
        self.user = user
        object.__setattr__(self.db, "_actor", user)
        try:
            yield
        finally:
            self.user = previous
            object.__setattr__(self.db, "_actor", previous)

    def _invocation(self, node, key, op, readonly):
        method = node[key]
        policy = self._approval(node, key, method)
        if op[2] != policy.digest or (readonly and not policy.readonly):
            raise PermissionError
        # Authorize as the caller before applying the administrator's grant.
        effective = policy.execute_as or self.user
        if effective != self.user:
            with self._as_user(effective):
                self.require(node)

        def operate(relative, guard=None):
            _validate([relative])
            action = relative[0]
            if action not in ("get", "call", "set", "delete", "append"):
                raise PermissionError
            if policy.readonly and action not in ("get", "call"):
                raise PermissionError
            with self._as_user(effective):
                if guard is not None:
                    if (type(guard) is not dict or set(guard) != {"path", "id"}
                            or type(guard["path"]) is not list
                            or type(guard["id"]) is not str
                            or relative[1][:len(guard["path"])] != guard["path"]):
                        raise PermissionError
                    _validate([["get", guard["path"]]])
                    current = self.execute(["get", guard["path"]], root=node,
                                           readonly=policy.readonly)
                    if (type(current) is not dict or
                            current.get("id") != guard["id"]):
                        raise KeyError("Saved object reference changed")
                try:
                    value = self.execute(relative, root=node, readonly=policy.readonly)
                except KeyError:
                    if action == "get":
                        return {"missing": True}
                    raise
                return value if action == "call" else {"value": value}

        job = {"name": method.__name__, "source": method.source,
               "args": op[3], "kwargs": op[4]}
        return Invocation(job, operate)

    def execute(self, op, *, root=None, readonly=False):
        action, path = op[:2]
        node = self.db if root is None else root
        for key in (path if action == "keys" else path[:-1]):
            self.require(node)
            node = node[key]
        if action == "keys":
            return self._keys(node)
        key = path[-1]
        self.require(node, action not in ("get", "append", "call"))
        if hooks.reserved(key):
            raise PermissionError
        if action == "call":
            if not isinstance(node, _Dict):
                raise PermissionError
            invocation = self._invocation(node, key, op, readonly)
            if root is not None:
                return invocation
            result = self.workers.run(invocation)
            _json_value(result)
            return result
        if isinstance(node, _Dict) and action in ("set", "delete", "increment", "create"):
            row = self.db._db.execute(
                "SELECT value FROM entries WHERE node=? AND key=?", (node._id, node._key(key))
            ).fetchone()
            if row:
                if action == "create":
                    raise PermissionError
                encoded = json.loads(row[0])
                if isinstance(encoded, dict) and "method" in encoded:
                    raise PermissionError
        if action == "get":
            value = node[key]
            if isinstance(value, BoundMethod):
                policy = self._approval(node, key, value)
                return {"type": "method", "digest": policy.digest}
            if isinstance(value, _Node):
                self.require(value)
                return {"type": "list" if isinstance(value, _List) else "mapping",
                        "id": value._id}
            _json_value(value)
            return value
        if action in ("set", "delete", "increment"):
            slot = node._key(key) if isinstance(node, _Dict) else key
            if isinstance(node, _List) and type(key) is int and key < 0:
                slot = len(node) + key
            owned = self.db._db.execute(
                "SELECT child FROM refs WHERE parent=? AND slot=? AND owning=1",
                (node._id, slot),
            ).fetchone()
            if owned:
                if action == "increment":
                    raise PermissionError
                # Authorize the stored target even when a getter masks its value.
                target = node._raw_get(key, node) if isinstance(node, _Dict) else node[key]
                self.require(target, True)
                if hooks.has_hooks(self.db, owned[0]):
                    raise PermissionError
        if action == "delete":
            del node[key]
            return None
        value = op[2]
        if action == "append":
            target = node[key]
            self.require(target, True)
            if not isinstance(target, _List):
                raise ValueError
            target.append(self._copy(value))
            return None
        if action == "increment":
            current = node[key]
            if type(current) is not int or type(value) is not int:
                raise ValueError
            value += current
        if action == "create":
            if not isinstance(node, _Dict):
                raise ValueError
            child = {"object": self.db.Object, "dict": self.db.Dict, "list": self.db.List}[value]()
            grant(self.db, child, "write", user=self.user)
            node[key] = child
            return None
        node[key] = self._copy(value)
        return value if action == "increment" else None


def _frame(obj):
    data = json.dumps(obj, allow_nan=False, separators=(",", ":")).encode() + b"\n"
    if len(data) > LIMIT:
        raise ValueError("Frame too large")
    return data


def _receive(stream):
    line = stream.readline(LIMIT + 1)
    if len(line) > LIMIT or not line.endswith(b"\n"):
        raise ValueError("Invalid frame")
    return json.loads(line)


def _run(db, token, ops, workers=None, request_id=None, receipt_limit=receipts.DEFAULT_LIMIT):
    # Encode before commit so unrepresentable responses roll back the batch.
    batch = _Batch(db, token, workers)
    if request_id is not None:
        # Python methods can observe keyword and dict insertion order.
        digest = hashlib.sha256(_frame(ops)).digest()
        receipts.reserve(db._db, batch.user, request_id, digest, receipt_limit)
    object.__setattr__(db, "_actor", batch.user)
    try:
        return _execute_batch(batch, ops)
    finally:
        object.__setattr__(db, "_actor", None)


def _execute_batch(batch, ops):
    parts = []
    size = 16
    for op in ops:
        try:
            part = _frame(batch.execute(op)).rstrip(b"\n")
        except DeletionError as exc:
            exc.path = tuple(op[1])
            raise
        size += len(part) + 1
        if size > LIMIT:
            raise ValueError
        parts.append(part)
    return b'{"ok":[' + b','.join(parts) + b']}\n'


class _Handler(socketserver.StreamRequestHandler):
    timeout = 5

    def handle(self):
        try:
            request = _receive(self.rfile)
            if type(request) is not dict or set(request) not in (
                {"token", "ops"}, {"token", "ops", "request_id"},
                {"token", "committed"}, {"token", "new_request_id"}
            ):
                raise ValueError
            token = request["token"]
            if type(token) is not str:
                raise ValueError
            if "new_request_id" in request:
                if request["new_request_id"] is not True:
                    raise ValueError
                response = _frame({"ok": self.server.new_request_id(token)})
            elif "committed" in request:
                response = _frame({"ok": self.server.committed(token, request["committed"])})
            else:
                ops = request["ops"]
                _validate(ops)
                if "request_id" in request:
                    _check_id(request["request_id"])
                response = self.server.run_batch(token, ops, request.get("request_id"))
        except RequestExpired:
            response = _frame({"error": "request expired"})
        except ReceiptLimitReached:
            response = _frame({"error": "receipt limit reached"})
        except AlreadyCommitted:
            response = _frame({"error": "already committed"})
        except RequestConflict:
            response = _frame({"error": "request conflict"})
        except DeletionError as exc:
            # Report the requested path, never disclose a private canonical path.
            response = _frame({"error": type(exc).__name__, "path": exc.path,
                               "descendants": exc.descendant_count, "links": exc.link_count})
        except MethodFailure:
            response = _frame({"error": "method failed"})
        except PermissionError:
            response = _frame({"error": "denied"})
        except KeyError:
            response = _frame({"error": "missing key"})
        except (ValueError, TypeError, LookupError, OverflowError, RecursionError):
            response = _frame({"error": "invalid request"})
        except sqlite3.Error:
            response = _frame({"error": "database unavailable"})
        except OSError:
            return
        try:
            self.wfile.write(response)
        except OSError:
            pass


class Server(socketserver.UnixStreamServer):
    """Use an owner-only directory. Configure OS group access separately if needed."""
    request_queue_size = 32

    def __init__(self, database, address, *, socket_gid=None, trusted_hooks=(),
                 executions=(), worker_count=2, method_timeout=3, journal_mode=None,
                 receipt_limit=receipts.DEFAULT_LIMIT):
        if type(receipt_limit) is not int or receipt_limit < 1:
            raise ValueError("receipt_limit must be a positive integer")
        self.receipt_limit = receipt_limit
        self.workers = WorkerPool(executions, worker_count, method_timeout)
        trusted_hooks = frozenset(trusted_hooks)
        self.database = Path(database).absolute()
        self.address = Path(address).absolute()
        info = self.address.parent.stat()
        if socket_gid is not None and (info.st_gid != socket_gid or not info.st_mode & 0o010):
            raise PermissionError("Use a socket directory with the selected group and mode 0710")
        forbidden = 0o077 if socket_gid is None else 0o067
        if info.st_uid != os.geteuid() or info.st_mode & forbidden:
            raise PermissionError("Socket directory must be private to the service owner")
        if not self.database.is_file():
            raise FileNotFoundError(self.database)
        self.readers = queue.LifoQueue()
        self.connections = []
        self.writer = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=8)
        self.slots = threading.BoundedSemaphore(16)
        self.bound = False
        super().__init__(str(self.address), _Handler)
        self.bound = True
        try:
            self.db = Storage(self.database, _pooled=True, trusted_hooks=trusted_hooks,
                              journal_mode=journal_mode)
            self.connections.append(self.db)
            self.db.check_integrity()
            mode = self.db._db.execute("PRAGMA journal_mode").fetchone()[0]
            for _ in range(8):
                reader = Storage(self.database, readonly=True, _pooled=True,
                                 trusted_hooks=trusted_hooks, journal_mode=mode)
                self.connections.append(reader)
                self.readers.put(reader)
            if socket_gid is not None:
                os.chown(self.address, -1, socket_gid)
            os.chmod(self.address, 0o600 if socket_gid is None else 0o660)
        except BaseException:
            self.server_close()
            raise

    def new_request_id(self, token):
        with self._reader() as db:
            return receipts.issue(db._db, _Batch(db, token).user)

    def committed(self, token, request_id):
        with self._reader() as db:
            return receipts.committed(db._db, _Batch(db, token).user, request_id)

    @contextmanager
    def _reader(self):
        reader = self.readers.get()
        try:
            with reader._db:
                reader._db.execute("BEGIN")
                yield reader
        finally:
            self.readers.put(reader)

    def run_batch(self, token, ops, request_id=None):
        if request_id is not None:
            _check_id(request_id)
        if ops[0][0] == "call":
            policy = self.workers.grants.get(ops[0][2])
            if policy is None:
                raise PermissionError
            reading = policy.readonly
        else:
            reading = all(op[0] in ("get", "keys") for op in ops)
        if reading:
            if request_id is not None:
                raise ValueError("Request IDs require a write-capable batch")
            with self._reader() as reader:
                return _run(reader, token, ops, self.workers)
        with self.writer, self.db.transaction():
            return _run(self.db, token, ops, self.workers, request_id, self.receipt_limit)

    def process_request(self, request, client_address):
        self.slots.acquire()
        self.pool.submit(self._serve, request, client_address)

    def _serve(self, request, client_address):
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)
            self.slots.release()

    def server_close(self):
        super().server_close()
        self.pool.shutdown()
        self.workers.close()
        for db in self.connections:
            db.close()
        if self.bound:
            self.address.unlink(missing_ok=True)
            self.bound = False


def _exchange(address, message):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(10)
        sock.connect(os.fspath(address))
        sock.sendall(_frame(message))
        with sock.makefile("rb") as stream:
            try:
                reply = _receive(stream)
            except ValueError as error:
                raise ConnectionError("No complete service reply. Outcome unknown.") from error
    if reply.get("error") == "denied":
        raise PermissionError("Access denied")
    if reply.get("error") == "request expired":
        raise RequestExpired(message.get("request_id", message.get("committed")))
    if reply.get("error") == "receipt limit reached":
        raise ReceiptLimitReached(message["request_id"])
    return reply


def new_request_id(address, token):
    """Issue a retry ID without a database write. Save it before submission."""
    reply = _exchange(address, {"token": token, "new_request_id": True})
    if "error" in reply:
        raise RuntimeError(reply["error"])
    return reply["ok"]


def committed(address, token, request_id):
    """Check the current user's receipt. False can also mean still in flight."""
    _check_id(request_id)
    reply = _exchange(address, {"token": token, "committed": request_id})
    if "error" in reply:
        raise RuntimeError(reply["error"])
    return reply["ok"]


def request(address, token, ops, *, request_id=None):
    """Submit a batch. One response means the entire transaction committed."""
    for op in ops:
        if op[0] == "call":
            _validate(ops)
        if len(op) == 3 and op[0] in ("append", "set"):
            _json_value(op[2])
    message = {"token": token, "ops": ops}
    if request_id is not None:
        _check_id(request_id)
        message["request_id"] = request_id
    reply = _exchange(address, message)
    if reply.get("error") == "already committed":
        raise AlreadyCommitted(request_id)
    if reply.get("error") == "request conflict":
        raise RequestConflict(request_id)
    if reply.get("error") == "method failed":
        raise MethodFailure("Remote method failed")
    if reply.get("error") == "missing key":
        raise KeyError(ops[0][1][-1] if len(ops) == 1 and ops[0][1] else "missing key")
    for error in (SubtreeError, LinkedObjectError, LinkedSubtreeError):
        if reply.get("error") == error.__name__:
            raise error(reply["path"], reply["descendants"], reply["links"])
    if "error" in reply:
        raise RuntimeError(reply["error"])
    return reply["ok"]


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database")
    parser.add_argument("socket")
    parser.add_argument("--journal-mode", choices=("delete", "wal"),
                        help="Persistently select a journal mode (default: preserve current mode)")
    parser.add_argument("--socket-gid", type=int)
    parser.add_argument("--trusted-hook", action="append", default=[], metavar="SHA256",
                        help="Allow a reviewed access hook revision (repeatable)")
    parser.add_argument("--execution-policy", type=Path, help="Trusted JSON execution grants")
    parser.add_argument("--receipt-limit", type=int, default=receipts.DEFAULT_LIMIT,
                        help="Per-user limit for each receipt type (default: %(default)s)")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--method-timeout", type=float, default=3)
    args = parser.parse_args()
    grants = []
    if args.execution_policy:
        grants = [ExecutionGrant(**item) for item in json.loads(args.execution_policy.read_text())]
    with Server(args.database, args.socket, socket_gid=args.socket_gid,
                trusted_hooks=args.trusted_hook, executions=grants, journal_mode=args.journal_mode,
                worker_count=args.workers, method_timeout=args.method_timeout,
                receipt_limit=args.receipt_limit) as server:
        server.serve_forever()

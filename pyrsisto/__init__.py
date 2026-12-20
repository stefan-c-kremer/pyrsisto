"""Local persistent objects. Prototype database format, version 3."""
import json
import sys
from collections import deque
from collections.abc import MutableMapping, MutableSequence, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from types import ModuleType
from uuid import uuid4
from weakref import WeakValueDictionary

from . import hooks, values
from .backend import connect
from .containers import BinaryBehavior, SetBehavior
from .methods import (BoundMethod, Declaration, StaleMethodError, UntrustedMethodError,
                      declare)
from .registry import Registry, UnregisteredError
from .ownership import (DeletionError, LinkedObjectError, LinkedSubtreeError,
                        SubtreeError, sync_field, sync_list)

__all__ = ["Storage", "BoundMethod", "UntrustedMethodError", "StaleMethodError", "UnregisteredError", "DeletionError", "SubtreeError", "LinkedObjectError",
           "LinkedSubtreeError"]


def _flags(recursive, unlink):
    if type(recursive) is not bool or type(unlink) is not bool:
        raise TypeError("recursive and unlink must be booleans")


class _Node:
    __slots__ = ("_store", "_id")

    def __init__(self, store, node_id):
        object.__setattr__(self, "_store", store)
        object.__setattr__(self, "_id", node_id)

    def _read(self):
        row = self._store._db.execute(
            "SELECT body FROM pyrsist_nodes WHERE id=?", (self._id,)
        ).fetchone()
        if row is None:
            raise KeyError(self._id)
        return json.loads(row[0])

    @contextmanager
    def _edit(self, recursive=False, unlink=False):
        _flags(recursive, unlink)
        with self._store._write():
            body = self._read()
            before = body.copy()
            yield body
            # A callback or generator may have edited this node while the
            # outer operation was preparing its replacement. Roll both back.
            if self._read() != before:
                raise ValueError("Container changed during this operation")
            self._store._db.execute(
                "UPDATE pyrsist_nodes SET body=? WHERE id=?",
                (json.dumps(body, allow_nan=False), self._id),
            )
            sync_list(self._store._db, self._id, before, body, recursive, unlink)


class _Dict(_Node, MutableMapping):
    _key = staticmethod(values.slot)

    def __setattr__(self, name, value):
        if not hooks.reserved(name):
            raise AttributeError(name)
        self[name] = value

    def __delattr__(self, name):
        if not hooks.reserved(name):
            raise AttributeError(name)
        del self[name]

    def __eq__(self, other):
        if self is other:
            return True
        return super().__eq__(other)

    def copy(self):
        return dict(self)

    def __getitem__(self, key):
        return self._get_bound(key, self)

    def _get_bound(self, key, receiver):
        return hooks.dispatch(self, "read", key, lambda: self._raw_get(key, receiver))

    def _raw_get(self, key, receiver):
        row = self._store._db.execute(
            "SELECT value FROM entries WHERE node=? AND key=?", (self._id, self._key(key))
        ).fetchone()
        if row is None:
            raise KeyError(key)
        encoded = json.loads(row[0])
        if isinstance(encoded, dict) and "original_key" in encoded:
            encoded = encoded["item"]
        if isinstance(encoded, dict) and "method" in encoded:
            return BoundMethod(self._store, receiver, key, encoded["method"])
        return self._store._decode(encoded)

    def __setitem__(self, key, value):
        self.replace(key, value)

    def replace(self, key, value, *, recursive=False, unlink=False):
        _flags(recursive, unlink)
        with self._store._write():
            if hooks.reserved(key):
                hooks.protect(self, key, value)
            def write(new_value):
                self._raw_replace(key, new_value, recursive, unlink)
            hooks.dispatch(self, "write", key, write, value)

    def _raw_replace(self, key, value, recursive, unlink):
        original = key
        key = self._key(key)
        if isinstance(value, Declaration):
            if value.store is not self._store or type(key) is not str:
                raise ValueError("A method needs a string field on the declaring store")
            encoded = {"method": value.source}
        else:
            encoded = self._store._encode(value)
        sync_field(self._store._db, self._id, key, encoded, recursive, unlink)
        if type(key) is bytes:
            # Keep the first key's type even when updating via an equal key.
            row = self._store._db.execute(
                "SELECT value FROM entries WHERE node=? AND key=?", (self._id, key)
            ).fetchone()
            display = values.encode(original)
            if row:
                display = json.loads(row[0])["original_key"]
            encoded = {"original_key": display, "item": encoded}
        self._store._db.execute(
            """INSERT INTO entries(node,key,value) VALUES (?,?,?)
               ON CONFLICT(node,key) DO UPDATE SET value=excluded.value""",
            (self._id, key, json.dumps(encoded, allow_nan=False)),
        )

        if isinstance(value, Declaration):
            method = BoundMethod(self._store, self, key, value.source)
            if hooks.reserved(key):
                self._store._trusted_hooks.add(method.digest)
            else:
                self._store._trusted_methods.add(method.digest)

    def __delitem__(self, key):
        self.delete(key)

    def delete(self, key, *, recursive=False, unlink=False):
        _flags(recursive, unlink)
        with self._store._write():
            if hooks.reserved(key):
                hooks.protect(self, key, deleting=True)
            hooks.dispatch(self, "delete", key, lambda: self._raw_delete(key, recursive, unlink))

    def _raw_delete(self, key, recursive, unlink):
        key = self._key(key)
        sync_field(self._store._db, self._id, key, None, recursive, unlink)
        deleted = self._store._db.execute(
            "DELETE FROM entries WHERE node=? AND key=?", (self._id, key)
        )
        if not deleted.rowcount:
            raise KeyError(key)

    def clear(self):
        with self._store._write():
            # Process owners first so deleting an alias earlier in iteration
            # cannot silently bypass the incoming-link safeguard.
            owners = self._store._db.execute(
                "SELECT slot FROM refs WHERE parent=? AND owning=1", (self._id,)
            ).fetchall()
            for (key,) in owners:
                del self[values.unslot(key)]
            for key in self._keys():
                del self[key]

    def update(self, *args, **kwargs):
        with self._store._write():
            memo = {}
            for key, value in dict(*args, **kwargs).items():
                self[key] = self._store._copy_native(value, memo)

    def setdefault(self, key, default=None):
        if self._store._readonly:
            return self[key]
        with self._store._write():
            if key not in self:
                self[key] = default
            return self[key]

    def _keys(self):
        rows = self._store._db.execute(
            """SELECT key, CASE WHEN typeof(key)='blob' THEN value END
               FROM entries WHERE node=? ORDER BY rowid""", (self._id,)
        )
        return [key if data is None else values.decode(json.loads(data)["original_key"])
                for key, data in rows if not hooks.reserved(key)]

    def __iter__(self):
        keys = self._keys()
        if not hooks._lookup(self, "read"):
            return iter(keys)
        visible = []
        for key in keys:
            try:
                self[key]
            except UntrustedMethodError:
                raise
            except PermissionError:
                continue
            visible.append(key)
        return iter(visible)

    def __len__(self):
        if hooks.has_hooks(self._store, self._id):
            return sum(1 for _ in self)
        return self._store._db.execute(
            "SELECT count(*) FROM entries WHERE node=?", (self._id,)
        ).fetchone()[0]


class _Object(_Dict):
    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None

    def _check_name(self, name):
        if hooks.reserved(name):
            return
        if name.startswith("_") or hasattr(type(self), name):
            raise AttributeError(f"Reserved attribute {name!r}, use item access")

    def __setattr__(self, name, value):
        self._check_name(name)
        self[name] = value

    def __delattr__(self, name):
        self._check_name(name)
        try:
            del self[name]
        except KeyError:
            raise AttributeError(name) from None


class _List(_Node, MutableSequence):
    def pop(self, index=-1):
        # An owned child is deleted with its slot. Returning its proxy would
        # hand the caller a reference to an object that no longer exists.
        body = self._read()
        encoded = body[index]
        if isinstance(encoded, dict) and "ref" in encoded:
            position = index % len(body)
            row = self._store._db.execute(
                "SELECT child,owning FROM refs WHERE parent=? AND slot=?",
                (self._id, position),
            ).fetchone()
            if row and row[1] and not self._store._db.execute(
                "SELECT 1 FROM refs WHERE child=? AND owning=0 UNION ALL "
                "SELECT 1 FROM refs WHERE parent=? AND owning=1 LIMIT 1",
                (row[0], row[0]),
            ).fetchone():
                raise ValueError("Cannot pop an owned object; explicitly unlink or copy it")
        return super().pop(index)

    def __len__(self):
        return len(self._read())

    def __getitem__(self, index):
        value = self._read()[index]
        if isinstance(index, slice):
            return [self._store._decode(v) for v in value]
        return self._store._decode(value)

    def __iter__(self):
        return iter(self[:])

    def __eq__(self, other):
        if self is other:
            return True
        if isinstance(other, _List):
            other = other[:]
        if isinstance(other, list):
            return self[:] == other
        return NotImplemented

    def copy(self):
        return self[:]

    def sort(self, *, key=None, reverse=False):
        with self._edit() as body:
            def order(item):
                value = self._store._decode(item)
                return value if key is None else key(value)
            body.sort(key=order, reverse=reverse)

    def __setitem__(self, index, value):
        self.replace(index, value)

    def replace(self, index, value, *, recursive=False, unlink=False):
        with self._edit(recursive, unlink) as body:
            if isinstance(index, slice):
                body[index] = self._store._encode_many(value)
            else:
                body[index] = self._store._encode(value)

    def __delitem__(self, index):
        self.delete(index)

    def delete(self, index, *, recursive=False, unlink=False):
        with self._edit(recursive, unlink) as body:
            del body[index]

    def clear(self):
        del self[:]

    def reverse(self):
        with self._edit() as body:
            body.reverse()

    def insert(self, index, value):
        with self._edit() as body:
            body.insert(index, self._store._encode(value))

    def append(self, value):
        with self._edit() as body:
            body.append(self._store._encode(value))

    def extend(self, values):
        with self._edit() as body:
            body.extend(self._store._encode_many(values))


class _Set(_Node, SetBehavior):
    pass


class _ByteArray(_Node, BinaryBehavior):
    pass


class _Opaque(_Node):
    """Identity-only sentinel copied from object()."""
    __slots__ = ("__weakref__",)


class _MemoryView(_ByteArray):
    """Persistent writable view over an independent byte buffer."""
    @property
    def readonly(self):
        return False

    @property
    def nbytes(self):
        return len(self)

    def tobytes(self):
        return bytes(self)

    def tolist(self):
        return list(self)

    def __setitem__(self, index, value):
        with self._buffer() as data:
            memoryview(data)[index] = value

    def _fixed(self, *args):
        raise TypeError("Memory views have a fixed length")

    __delitem__ = insert = extend = clear = _fixed


class _Tuple(_Node, Sequence):
    """Immutable view when a tuple contains persistent references."""
    def __len__(self):
        return len(self._read())

    def __getitem__(self, index):
        item = self._read()[index]
        if isinstance(index, slice):
            return tuple(map(self._store._decode, item))
        return self._store._decode(item)

    def __iter__(self):
        return iter(self[:])

    def __eq__(self, other):
        if self is other:
            return True
        return self[:] == (other[:] if isinstance(other, _Tuple) else other)

    def __hash__(self):
        return hash(self[:])


class _Instance(_Node):
    """Attribute storage for explicitly registered plain Python classes."""
    def __getattribute__(self, name):
        if name in {"_store", "_id", "_registered_name", "__class__"}:
            return object.__getattribute__(self, name)
        attrs = _Dict(self._store, self._id)
        if name == "__dict__":
            return attrs
        try:
            return attrs._get_bound(name, self)
        except KeyError:
            return object.__getattribute__(self, name)

    def __setattr__(self, name, value):
        if name in {"_store", "_id", "_registered_name", "__class__", "__dict__"}:
            raise AttributeError(name)
        descriptor = getattr(type(self), name, None)
        if isinstance(descriptor, property):
            descriptor.__set__(self, value)
        else:
            _Dict(self._store, self._id)[name] = value

    def __delattr__(self, name):
        try:
            del _Dict(self._store, self._id)[name]
        except KeyError:
            raise AttributeError(name) from None


_NATIVE = {list: "list", dict: "dict", set: "set", bytearray: "bytearray", object: "opaque"}
_TYPES = {"object": _Object, "dict": _Dict, "list": _List, "set": _Set,
          "bytearray": _ByteArray, "tuple": _Tuple, "opaque": _Opaque, "view": _MemoryView}
_KINDS = {cls: kind for kind, cls in _TYPES.items()}


class Storage(_Object):
    """Open a trusted local Pyrsisto database or a temporary in-memory store."""

    def __init__(self, path=":memory:", *, readonly=False, journal_mode=None,
                 trusted_methods=(), trusted_hooks=(), _pooled=False):
        super().__init__(self, "root")
        object.__setattr__(self, "_pooled", _pooled)
        object.__setattr__(self, "_actor", None)
        object.__setattr__(self, "_trusted_hooks", set(trusted_hooks))
        object.__setattr__(self, "_registry", Registry())
        object.__setattr__(self, "_trusted_methods", set(trusted_methods))
        object.__setattr__(self, "_method_code", {})
        object.__setattr__(self, "_nodes", WeakValueDictionary(root=self))
        object.__setattr__(self, "_readonly", readonly)
        object.__setattr__(self, "_db", connect(path, readonly, pooled=_pooled,
                                               journal_mode=journal_mode))

    @contextmanager
    def transaction(self):
        """Commit a group of changes together. Nested blocks use savepoints."""
        if self._readonly:
            raise PermissionError("Read-only Pyrsisto connection")
        if self._db.in_transaction:
            self._db.execute("SAVEPOINT pyrsist_edit")
            try:
                yield self
                self._db.execute("RELEASE pyrsist_edit")
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK TO pyrsist_edit")
                    self._db.execute("RELEASE pyrsist_edit")
                raise
            return
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield self
            self._db.commit()
        except BaseException:
            self._db.rollback()
            raise

    _write = transaction

    @contextmanager
    def _readonly_transaction(self):
        self._db.execute("BEGIN")
        try:
            yield self
        finally:
            self._db.rollback()

    def check_integrity(self):
        """Run SQLite's full structural and foreign-key checks on demand."""
        if (self._db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                or self._db.execute("PRAGMA foreign_key_check").fetchone()):
            raise ValueError("Database integrity check failed")
        expected = set()
        for node, slot, value in self._db.execute("SELECT node,key,value FROM entries"):
            encoded = json.loads(value)
            if isinstance(encoded, dict) and "original_key" in encoded:
                encoded = encoded["item"]
            if isinstance(encoded, dict) and "ref" in encoded:
                expected.add((node, slot, encoded["ref"]))
        for node, body in self._db.execute("SELECT id,body FROM pyrsist_nodes"):
            decoded = json.loads(body)
            if isinstance(decoded, list):
                for slot, encoded in enumerate(decoded):
                    if isinstance(encoded, dict) and "ref" in encoded:
                        expected.add((node, slot, encoded["ref"]))
        actual = set(self._db.execute("SELECT parent,slot,child FROM refs"))
        if expected != actual:
            raise ValueError("Stored references disagree with ownership index")

    def collect_orphans(self, *, dry_run=True):
        """Count or remove nodes unreachable from root or live local handles."""
        if type(dry_run) is not bool:
            raise TypeError("dry_run must be a boolean")
        if self._readonly or self._pooled or self._actor is not None:
            raise PermissionError("Orphan collection requires a writable local owner")

        def candidates():
            self.check_integrity()
            all_nodes = {row[0] for row in self._db.execute("SELECT id FROM pyrsist_nodes")}
            edges = {}
            for parent, child in self._db.execute("SELECT parent,child FROM refs"):
                edges.setdefault(parent, set()).add(child)
            roots = {"root"} | (set(self._nodes) & all_nodes)
            reachable = set()
            pending = list(roots)
            while pending:
                current = pending.pop()
                if current not in reachable:
                    reachable.add(current)
                    pending.extend(edges.get(current, ()))
            return all_nodes - reachable

        if dry_run:
            return len(candidates())
        with self.transaction():
            stale = candidates()
            for node_id in stale:
                self._db.execute("DELETE FROM refs WHERE parent=? OR child=?",
                                 (node_id, node_id))
                self._db.execute("DELETE FROM entries WHERE node=?", (node_id,))
                self._db.execute("DELETE FROM grants WHERE node=?", (node_id,))
                self._db.execute("DELETE FROM pyrsist_nodes WHERE id=?", (node_id,))
            self.check_integrity()
            return len(stale)

    def register(self, name, target, *, encode=None, decode=None):
        """Bind a versioned identifier to trusted local code on this connection."""
        if target in (bool, int, float, complex, str, bytes, list, dict, tuple, set,
                      frozenset, bytearray, memoryview, object, slice, range, type):
            if encode is not None or decode is not None:
                raise TypeError("Cannot override a built-in codec")
        self._registry.register(name, target, encode=encode, decode=decode)

    def _new(self, kind):
        node_id = uuid4().hex
        with self._write():
            self._db.execute(
                "INSERT INTO pyrsist_nodes VALUES (?, ?)",
                (node_id, "[]" if kind in ("list", "tuple", "set", "bytearray", "view") else "{}"),
            )
        return self._proxy(kind, node_id)

    def _proxy(self, kind, node_id):
        # Aliases should return the same live Python handle within this store.
        node = self._nodes.get(node_id)
        if node is None:
            if kind in ("class", "member"):
                if self._pooled or self._actor is not None:
                    raise PermissionError("Persistent classes require local access")
                node = classes.restore(self, kind, node_id)
            elif kind.startswith("instance:"):
                proxy = self._registry.proxy(kind[9:], _Instance)
                node = object.__new__(proxy)
                _Node.__init__(node, self, node_id)
            else:
                node = _TYPES[kind](self, node_id)
            self._nodes[node_id] = node
        return node

    def Method(self, function):
        """Declare trusted source for assignment to an object or mapping field."""
        return declare(self, function)

    def Class(self, name, base=None, *additional_bases):
        """Create a persistent Python class with ordered persistent bases."""
        if self._pooled or self._actor is not None:
            raise PermissionError("Persistent classes require local access")
        if additional_bases:
            bases = (base, *additional_bases)
        elif isinstance(base, tuple):
            bases = base
        else:
            bases = () if base is None else (base,)
        return classes.create(self, name, bases)

    def Object(self):
        return self._new("object")

    def Dict(self):
        return self._new("dict")

    def List(self):
        return self._new("list")

    def _kind(self, item):
        kind = _NATIVE.get(type(item))
        if kind is not None:
            return kind
        if type(item) is memoryview and not item.readonly:
            if item.ndim != 1 or item.format != "B":
                raise TypeError("Writable views must use one-dimensional unsigned bytes")
            return "view"
        if type(item) is tuple:
            try:
                values.encode(item)
            except TypeError:
                return "tuple"
        name = self._registry.names.get(id(type(item)))
        if name in self._registry.codecs or type(item).__module__ == "builtins":
            return None
        if name is not None and not isinstance(item, _Node):
            return "instance:" + name
        return None

    def _copy_native(self, value, memo=None):
        """Copy a native graph inside the enclosing write transaction."""
        if self._kind(value) is None:
            return value
        if memo is None:
            memo = {}
        pending = deque()

        def reference(item):
            kind = self._kind(item)
            if kind is None:
                return item
            if id(item) not in memo:
                node = self._new(kind)
                # Keep the original alive even when consuming a generator.
                memo[id(item)] = (item, node)
                pending.append((item, node))
            return memo[id(item)][1]

        root = reference(value)
        # Populate parents first so back-references become non-owning links.
        while pending:
            original, node = pending.popleft()
            if type(original) in (list, tuple):
                with node._edit() as body:
                    body.extend(self._encode(reference(item)) for item in original)
            elif type(original) is object:
                continue
            elif type(original) is memoryview:
                with node._edit() as body:
                    body.extend(original)
            elif type(original) is set:
                node.update(original)
            elif type(original) is bytearray:
                node.extend(original)
            else:
                fields = original if type(original) is dict else vars(original)
                dest = _Dict(self, node._id)
                for key, item in fields.items():
                    if isinstance(node, _Instance) and key in {"_store", "_id", "_registered_name"}:
                        raise ValueError(f"Reserved persistent attribute {key!r}")
                    dest[key] = reference(item)
        return root

    def _encode_many(self, items):
        memo = {}
        return [self._encode(self._copy_native(item, memo)) for item in items]

    def _encode(self, value):
        if value is None or type(value) in (bool, int, float, str, bytes):
            return values.encode(value)
        binding = self._registry.names.get(id(value))
        if binding is not None:
            return {"binding": binding}
        codec = self._registry.names.get(id(type(value)))
        if codec in self._registry.codecs:
            state = self._registry.codecs[codec][0](value)
            return {"codec": codec, "state": values.encode(state)}
        value = self._copy_native(value)
        is_class = isinstance(value, classes.PersistentClass)
        if is_class:
            value = value._record
        if isinstance(value, _Node):
            if value._store is not self:
                raise ValueError("References must use the same open store")
            if not self._db.execute(
                "SELECT 1 FROM pyrsist_nodes WHERE id=?", (value._id,)
            ).fetchone():
                raise ValueError("Cannot link a deleted or rolled-back node")
            if is_class:
                kind = "class"
            elif isinstance(value, classes.Member):
                kind = "member"
            elif isinstance(value, _Instance):
                kind = "instance:" + value._registered_name
            else:
                kind = "object" if value is self else _KINDS[type(value)]
            return {"ref": value._id, "kind": kind}
        return values.encode(value)

    def _decode(self, value):
        if isinstance(value, dict):
            if "ref" in value:
                return self._proxy(value["kind"], value["ref"])
            if "codec" in value:
                return self._registry.restore(value["codec"], values.decode(value["state"]))
            if "binding" in value:
                return self._registry.resolve(value["binding"])
        return values.decode(value)

    def close(self):
        self._db.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


from . import classes


_module_stores = ContextVar("pyrsisto_module_stores", default=())


class _PyrsistoModule(ModuleType):
    """Open a configured store for each ``with pyrsisto`` block."""

    sqlfile = None

    def __enter__(self):
        if self.sqlfile is None:
            raise RuntimeError("Set pyrsisto.sqlfile before entering pyrsisto")
        store = Storage(self.sqlfile)
        _module_stores.set((*_module_stores.get(), store))
        return store

    def __exit__(self, *exc):
        stores = _module_stores.get()
        if not stores:
            raise RuntimeError("Pyrsisto module context was not entered")
        _module_stores.set(stores[:-1])
        return stores[-1].__exit__(*exc)


sys.modules[__name__].__class__ = _PyrsistoModule

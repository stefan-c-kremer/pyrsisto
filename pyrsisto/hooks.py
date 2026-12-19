"""Approved per-container access methods shared by attribute and item syntax."""
import json

from .methods import BoundMethod, Declaration, UntrustedMethodError

HOOKS = {
    "read": ("__getattr__", "__getitem__"),
    "write": ("__setattr__", "__setitem__"),
    "delete": ("__delattr__", "__delitem__"),
}
NAMES = frozenset(name for names in HOOKS.values() for name in names)


def reserved(key):
    return type(key) is str and key in NAMES


def _lookup(node, action):
    return node._store._db.execute(
        "SELECT key,value FROM entries WHERE node=? AND key IN (?,?)",
        (node._id, *HOOKS[action]),
    ).fetchall()


def protect(node, key, value=None, *, deleting=False):
    """Only local owners can change hook definitions, never service clients."""
    if node._store._pooled or node._store._actor is not None:
        raise PermissionError("Hook administration requires the database owner")
    if deleting:
        return
    if not isinstance(value, Declaration):
        raise TypeError("Access hooks must be declared with Storage.Method")
    action = next(a for a, names in HOOKS.items() if key in names)
    if any(name != key for name, _ in _lookup(node, action)):
        raise ValueError("Only one hook per operation and container is allowed")
    # Older readers have no hook enforcement. Make them reject this file.
    node._store._db.execute("PRAGMA user_version=4")


def has_hooks(store, node_id):
    return store._db.execute(
        "SELECT 1 FROM entries WHERE node=? AND key IN (?,?,?,?,?,?) LIMIT 1",
        (node_id, *NAMES),
    ).fetchone() is not None


class _Access:
    """One approved hook invocation. The default operation is key-bound."""
    def __init__(self, node, action, key, default):
        self._node = node
        self._id = node._id
        self._action = action
        self._key = key
        self._default = default
        self._called = False
        self._denied = False
        self._error = None
        self.user = node._store._actor

    def require_group(self, group):
        if type(group) is not str or not group:
            self._deny()
        # Local owner connections have no service principal.
        if self.user is not None and not self._node._store._db.execute(
            "SELECT 1 FROM members WHERE user=? AND team=?", (self.user, group)
        ).fetchone():
            self._deny()

    def _deny(self):
        self._denied = True
        raise PermissionError("Access denied")

    def _delegate(self, action, key, *args):
        if (self._called or self._action != action or
                type(key) is not type(self._key) or key != self._key):
            self._deny()
        self._called = True
        try:
            return self._default(*args)
        except Exception as error:
            self._error = error
            raise

    def default_getattr(self, name):
        return self._delegate("read", name)

    def default_setattr(self, name, value):
        return self._delegate("write", name, value)

    def default_delattr(self, name):
        return self._delegate("delete", name)

    default_getitem = default_getattr
    default_setitem = default_setattr
    default_delitem = default_delattr


def dispatch(node, action, key, default, *args):
    """The service has already checked the container ACL in this transaction."""
    store = node._store
    if reserved(key):
        if store._pooled or store._actor is not None:
            raise PermissionError("Access denied")
        return default(*args)
    if store._pooled and store._actor is None:
        raise PermissionError("Missing request identity")
    rows = _lookup(node, action)
    if not rows:
        return default(*args)
    context = _Access(node, action, key, default)
    try:
        (name, encoded), = rows
        source = json.loads(encoded)["method"]
        hook = BoundMethod(store, context, name, source)
        if hook.digest not in store._trusted_hooks:
            raise UntrustedMethodError("Unapproved access hook")
        result = hook._invoke(key, *args)
    except UntrustedMethodError:
        raise
    except Exception as error:
        if error is context._error and not context._denied:
            raise
        raise PermissionError("Access hook denied the operation") from error
    if context._denied or context._error is not None:
        raise PermissionError("Access denied")
    if action != "read" and not context._called:
        raise PermissionError("Write or delete hook did not delegate")
    return result

"""Local, source-backed classes. Only method calls execute stored Python."""
import keyword

from . import _Dict, _Node
from .methods import BoundMethod, Declaration
from .ownership import BASE_SLOT as BASE, CLASS_SLOT as CLASS, base_slot

NAME = "__pyrsisto_name__"


def _name(key):
    if key == "__init__":
        return
    if (not isinstance(key, str) or not key.isidentifier() or keyword.iskeyword(key)
            or key.startswith("_") or hasattr(type, key)):
        raise AttributeError(f"Invalid or reserved class member: {key!r}")


class _Field:
    """A non-data descriptor. Read through SQLite even after a rollback."""
    def __init__(self, defining, key):
        self.defining = defining
        self.key = key

    def __get__(self, instance, owner):
        # super() selected this descriptor. If its field was deleted or
        # rolled back, continue along the receiver's MRO, including siblings.
        return _lookup(owner, self.key, instance, start=self.defining)


def _lookup(cls, key, instance, start=None):
    mro = cls.__mro__
    if start is not None:
        mro = mro[mro.index(start):]
    for defining in mro:
        if not isinstance(defining, PersistentClass):
            continue
        try:
            value = defining._record[key]
        except KeyError:
            continue
        if isinstance(value, BoundMethod):
            return value.for_class(defining, instance)
        return value
    if key == "__init__":
        return object.__init__.__get__(instance, cls)
    raise AttributeError(key)


class PersistentClass(type):
    """Metaclass of persistent types. There is one type per open store and ID."""
    def __call__(cls, *args, **kwargs):
        record = cls._record
        store = record._store
        with store.transaction():
            fields = store._new("dict")
            fields[CLASS] = cls
            obj = _instance(cls, fields)
            store._nodes[fields._id] = obj
            if _lookup(cls, "__init__", obj)(*args, **kwargs) is not None:
                raise TypeError("__init__ must return None")
            return obj

    def __setattr__(cls, key, value):
        _name(key)
        if key == "__init__" and not isinstance(value, Declaration):
            raise TypeError("__init__ must be a stored method")
        cls._record[key] = value
        type.__setattr__(cls, key, _Field(cls, key))

    def __delattr__(cls, key):
        _name(key)
        try:
            del cls._record[key]
        except KeyError:
            raise AttributeError(key) from None

    def __getattribute__(cls, key):
        # A second connection can add an override after this type was built.
        if key.startswith("_") or hasattr(type, key):
            return type.__getattribute__(cls, key)
        return _lookup(cls, key, None)

    def __dir__(cls):
        # Descriptors installed in an aborted transaction can remain in
        # the Python type dictionary. Only report committed/current fields.
        names = set(dir(Member))
        for base in cls.__mro__:
            if isinstance(base, PersistentClass):
                names.update(k for k in base._record if k != NAME and not base_slot(k))
        return sorted(names)


class Member(_Node):
    __init__ = object.__init__
    __slots__ = ("__weakref__",)

    def __getattribute__(self, key):
        if not key.startswith("_"):
            try:
                return _Dict(self._store, self._id)._get_bound(key, self)
            except KeyError:
                return _lookup(type(self), key, self)
        return object.__getattribute__(self, key)

    def __setattr__(self, key, value):
        _name(key)
        if key == "__init__":
            raise AttributeError(key)
        _Dict(self._store, self._id)[key] = value

    def __delattr__(self, key):
        _name(key)
        try:
            del _Dict(self._store, self._id)[key]
        except KeyError:
            raise AttributeError(key) from None

    def __dir__(self):
        return sorted(set(dir(type(self))) | (set(_Dict(self._store, self._id)) - {CLASS}))


def _instance(cls, fields):
    if not isinstance(cls, PersistentClass):
        raise ValueError("Invalid stored class")
    obj = object.__new__(cls)
    _Node.__init__(obj, fields._store, fields._id)
    return obj


def create(store, name, bases):
    if not isinstance(name, str) or not name.isidentifier() or keyword.iskeyword(name):
        raise ValueError("Expected a Python class name")
    if any(not isinstance(base, PersistentClass) or base._record._store is not store
           for base in bases):
        raise TypeError("Expected a persistent base class from this store")
    with store.transaction():
        record = store._new("dict")
        record[NAME] = name
        for index, base in enumerate(bases):
            record[BASE if index == 0 else BASE + str(index)] = base
        cls = restore(store, "class", record._id)
        store._nodes[record._id] = cls
        return cls


def restore(store, kind, node_id):
    fields = _Dict(store, node_id)
    if kind == "member":
        return _instance(fields[CLASS], fields)
    keys = fields._keys()
    count = sum(base_slot(key) for key in keys)
    bases = tuple(fields[BASE if i == 0 else BASE + str(i)] for i in range(count))
    if any(not isinstance(base, PersistentClass) for base in bases):
        raise ValueError("Invalid persistent base")
    # Python checks duplicate bases and inconsistent C3 ordering here.
    cls = PersistentClass(fields[NAME], bases or (Member,), {"__slots__": (), "_record": fields})
    for key in keys:
        if key != NAME and not base_slot(key):
            _name(key)
            type.__setattr__(cls, key, _Field(cls, key))
    return cls

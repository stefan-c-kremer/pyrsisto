"""Application-provided code bindings. No automatic imports or source execution."""
from types import BuiltinFunctionType, FunctionType


class UnregisteredError(LookupError):
    """The application has not bound a required versioned code name."""


class Registry:
    def __init__(self):
        self.names = {}
        self.bindings = {}
        self.proxies = {}
        self.codecs = {}

    def register(self, name, target, *, encode=None, decode=None):
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Use a nonempty versioned name")
        if not isinstance(target, (type, FunctionType, BuiltinFunctionType)):
            raise TypeError("Expected a class or function")
        if name in self.bindings or id(target) in self.names:
            raise ValueError("Duplicate registration")
        if encode is not None or decode is not None:
            if not isinstance(target, type) or not callable(encode) or not callable(decode):
                raise TypeError("Snapshot codecs require a class and both conversion functions")
            self.codecs[name] = (encode, decode)
        self.names[id(target)] = name
        self.bindings[name] = target

    def resolve(self, name):
        try:
            return self.bindings[name]
        except KeyError:
            raise UnregisteredError(f"Register {name!r} on this Storage before reading it") from None

    def restore(self, name, state):
        cls = self.resolve(name)
        if name not in self.codecs:
            raise UnregisteredError(f"Missing snapshot codec for {name!r}")
        result = self.codecs[name][1](state)
        if type(result) is not cls:
            raise TypeError(f"Snapshot decoder for {name!r} returned the wrong type")
        return result

    def proxy(self, name, base):
        if name not in self.proxies:
            cls = self.resolve(name)
            if not isinstance(cls, type) or type(cls) is not type:
                raise TypeError("Expected a plain registered class")
            for ancestor in cls.__mro__[:-1]:
                if any(attr in vars(ancestor) for attr in (
                        "__slots__", "__getattribute__", "__setattr__", "__delattr__",
                        "__del__", "__new__", "__init_subclass__")):
                    raise TypeError("Expected a plain class with ordinary attribute storage")
            self.proxies[name] = type(f"Persistent{cls.__name__}", (base, cls),
                                      {"_registered_name": name})
        return self.proxies[name]

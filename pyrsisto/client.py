"""Python mapping and attribute access via the authenticated Unix socket."""
from collections.abc import MutableMapping

from .service import _check_id, committed, new_request_id, request


class Client(MutableMapping):
    """A path-based view. Every operation checks current service permissions."""
    __slots__ = ("_address", "_token", "_path", "_request_id")

    def __init__(self, address, token, *, _path=(), _request_id=None):
        object.__setattr__(self, "_address", address)
        object.__setattr__(self, "_token", token)
        object.__setattr__(self, "_path", _path)
        object.__setattr__(self, "_request_id", _request_id)

    def new_request_id(self):
        return new_request_id(self._address, self._token)

    def with_request_id(self, request_id):
        """Return a view for one logical mutation or writable method call."""
        _check_id(request_id)
        return type(self)(self._address, self._token, _path=self._path, _request_id=request_id)

    def committed(self, request_id):
        return committed(self._address, self._token, request_id)

    def _request(self, action, path, *args):
        key = None if action in ("get", "keys") else self._request_id
        return request(self._address, self._token, [[action, list(path), *args]],
                       request_id=key)[0]

    def __getitem__(self, key):
        path = (*self._path, key)
        value = self._request("get", path)
        if isinstance(value, dict) and value.get("type") == "method":
            def call(*args, **kwargs):
                return self._request("call", path, value["digest"], list(args), kwargs)
            return call
        if isinstance(value, dict) and value.get("type") in ("mapping", "list"):
            return type(self)(self._address, self._token, _path=path, _request_id=self._request_id)
        return value

    def __setitem__(self, key, value):
        self._request("set", (*self._path, key), value)

    def __delitem__(self, key):
        self._request("delete", (*self._path, key))

    def __iter__(self):
        return iter(self._request("keys", self._path))

    def __len__(self):
        return len(self._request("keys", self._path))

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None

    def __setattr__(self, name, value):
        if name.startswith("_") or hasattr(type(self), name):
            raise AttributeError(name)
        self[name] = value

    def __delattr__(self, name):
        if name.startswith("_") or hasattr(type(self), name):
            raise AttributeError(name)
        try:
            del self[name]
        except KeyError:
            raise AttributeError(name) from None

"""Mutable set and binary data proxies. Public mutations commit as a unit."""
from collections.abc import MutableSequence, MutableSet
from contextlib import contextmanager

from . import values


class SetBehavior(MutableSet):
    @classmethod
    def _from_iterable(cls, it):
        return set(it)

    def copy(self):
        return set(map(values.decode, self._read()))

    def __iter__(self):
        return iter(self.copy())

    def __len__(self):
        return len(self._read())

    def __contains__(self, value):
        return value in self.copy()

    def _change(self, method, *args):
        with self._edit() as body:
            data = set(map(values.decode, body))
            result = method(data, *args)
            body[:] = [values.encode(item) for item in data]
            return result

    def add(self, value):
        self._change(set.add, value)

    def discard(self, value):
        self._change(set.discard, value)

    def remove(self, value):
        self._change(set.remove, value)

    def pop(self):
        return self._change(set.pop)

    def clear(self):
        self._change(set.clear)

    def update(self, *others):
        self._change(set.update, *others)

    def intersection_update(self, *others):
        self._change(set.intersection_update, *others)

    def difference_update(self, *others):
        self._change(set.difference_update, *others)

    def symmetric_difference_update(self, other):
        self._change(set.symmetric_difference_update, other)

    def __getattr__(self, name):
        if name in {"union", "intersection", "difference", "symmetric_difference",
                    "issuperset", "issubset", "isdisjoint"}:
            return getattr(self.copy(), name)
        raise AttributeError(name)


class BinaryBehavior(MutableSequence):
    def copy(self):
        return bytearray(self._read())

    def __bytes__(self):
        return bytes(self._read())

    def __len__(self):
        return len(self._read())

    def __iter__(self):
        return iter(self._read())

    def __eq__(self, other):
        if isinstance(other, BinaryBehavior):
            other = bytes(other)
        return self.copy() == other

    def __getitem__(self, index):
        return self.copy()[index]

    @contextmanager
    def _buffer(self):
        with self._edit() as body:
            data = bytearray(body)
            yield data
            body[:] = data

    def __setitem__(self, index, value):
        with self._buffer() as data:
            data[index] = value

    def __delitem__(self, index):
        with self._buffer() as data:
            del data[index]

    def insert(self, index, value):
        with self._buffer() as data:
            data.insert(index, value)

    def extend(self, values):
        with self._buffer() as data:
            data.extend(values)

    def reverse(self):
        with self._buffer() as data:
            data.reverse()

    def clear(self):
        with self._buffer() as data:
            data.clear()

    def __getattr__(self, name):
        if not name.startswith("_") and hasattr(bytearray, name):
            return getattr(self.copy(), name)
        raise AttributeError(name)

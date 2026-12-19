"""Data-only encoding of immutable Python values and dictionary keys."""
import base64
import json
import math
import datetime as dt
from decimal import Decimal
from fractions import Fraction
from pathlib import Path, PurePosixPath, PureWindowsPath
from uuid import UUID
from zoneinfo import ZoneInfo


def encode(value):
    kind = type(value)
    if value is None or kind in (bool, str):
        return value
    if kind is int:
        return value if value.bit_length() < 1024 else {"int": hex(value)}
    if kind is float:
        return value if math.isfinite(value) else {"float": value.hex()}
    if kind is complex:
        return {"complex": [value.real.hex(), value.imag.hex()]}
    if kind is memoryview and value.readonly:
        return {"view": [encode(value.tobytes()), value.format, value.shape]}
    if kind is bytes:
        return {"bytes": base64.b64encode(value).decode("ascii")}
    if kind is range:
        return {"range": [encode(value.start), encode(value.stop), encode(value.step)]}
    if kind is slice:
        return {"slice": [encode(value.start), encode(value.stop), encode(value.step)]}
    if kind is tuple:
        return {"tuple": [encode(item) for item in value]}
    if kind is frozenset:
        return {"frozenset": [encode(item) for item in value]}
    if value is Ellipsis:
        return {"singleton": "Ellipsis"}
    if value is NotImplemented:
        return {"singleton": "NotImplemented"}
    if kind in _STANDARD:
        tag, pack, _ = _STANDARD[kind]
        return {tag: pack(value)}
    raise TypeError(f"Unsupported Pyrsisto value type: {kind.__qualname__}")


def decode(value):
    if not isinstance(value, dict):
        return value
    (tag, data), = value.items()
    if tag == "int":
        return int(data, 16)
    if tag == "float":
        return float.fromhex(data)
    if tag == "complex":
        return complex(*map(float.fromhex, data))
    if tag == "view":
        view = memoryview(decode(data[0]))
        if data[1] == "B" and len(data[2]) == 1:
            return view
        return view.cast(data[1], data[2])
    if tag == "bytes":
        return base64.b64decode(data, validate=True)
    if tag == "range":
        return range(*map(decode, data))
    if tag == "slice":
        return slice(*map(decode, data))
    if tag == "tuple":
        return tuple(map(decode, data))
    if tag == "frozenset":
        return frozenset(map(decode, data))
    if tag == "singleton":
        return {"Ellipsis": Ellipsis, "NotImplemented": NotImplemented}[data]
    if tag in _RESTORE:
        return _RESTORE[tag](data)
    raise ValueError(f"Unknown value tag {tag!r}")


def _canonical(key):
    # Equal numeric keys share a slot, just as in a built-in dictionary.
    if type(key) is dt.datetime and key.tzinfo is not None:
        key = key.astimezone(dt.timezone.utc)
    if type(key) is complex:
        if not key.imag:
            key = key.real
        elif not key.real:
            key = complex(0, key.imag)
    if type(key) is bool or (type(key) is float and key.is_integer()):
        key = int(key)
    if type(key) is Fraction or (type(key) is Decimal and key.is_finite()):
        key = Fraction(key)
        if key.denominator == 1:
            key = key.numerator
        else:
            return {"fraction": [encode(key.numerator), encode(key.denominator)]}
    if type(key) is float and math.isfinite(key):
        return _canonical(Fraction(key))
    if type(key) is Decimal and key.is_infinite():
        return encode(float(key))
    if type(key) is range:
        if not key:
            key = range(0)
        else:
            step = key.step if key[0] != key[-1] else 1
            key = range(key[0], key[-1] + step, step)
    if type(key) is tuple:
        return {"tuple": [_canonical(item) for item in key]}
    if type(key) is frozenset:
        return {"frozenset": sorted(map(_canonical, key), key=json.dumps)}
    if type(key) is slice:
        return {"slice": [_canonical(x) for x in (key.start, key.stop, key.step)]}
    if key != key:
        raise ValueError("NaN cannot be used as a persistent dictionary key")
    return encode(key)


def slot(key):
    if type(key) is str:
        try:
            key.encode("utf-8")
            return key
        except UnicodeEncodeError:
            pass
    hash(key)
    # A SQLite BLOB cannot collide with text names or integer list positions.
    return json.dumps(_canonical(key), separators=(",", ":")).encode("ascii")


def unslot(key):
    return decode(json.loads(key)) if type(key) is bytes else key


# These codecs handle values only. No module name or constructor is supplied
# by the database. Named time zones are restricted to the standard ZoneInfo.
def _zone(zone):
    if zone is None:
        return None
    if type(zone) is dt.timezone:
        return ["offset", encode(zone.utcoffset(None)), zone.tzname(None)]
    if type(zone) is ZoneInfo and zone.key:
        return ["zone", zone.key]
    raise TypeError("Expected a fixed offset or a named ZoneInfo time zone")


def _restore_zone(data):
    if data is None:
        return None
    if data[0] == "zone":
        return ZoneInfo(data[1])
    return dt.timezone(decode(data[1]), data[2])


def _temporal(cls, data):
    return cls.fromisoformat(data[0]).replace(tzinfo=_restore_zone(data[1]), fold=data[2])


_STANDARD = {
    Decimal: ("decimal", str, Decimal),
    Fraction: ("fraction", lambda v: [encode(v.numerator), encode(v.denominator)],
               lambda v: Fraction(*map(decode, v))),
    UUID: ("uuid", str, UUID),
    type(Path()): ("path", str, Path),
    PurePosixPath: ("posix", str, PurePosixPath),
    PureWindowsPath: ("windows", str, PureWindowsPath),
    dt.date: ("date", dt.date.isoformat, dt.date.fromisoformat),
    dt.timedelta: ("duration", lambda v: [v.days, v.seconds, v.microseconds],
                   lambda v: dt.timedelta(*v)),
    dt.timezone: ("offset", _zone, _restore_zone),
    ZoneInfo: ("zoneinfo", _zone, _restore_zone),
    dt.datetime: ("datetime", lambda v: [v.isoformat(), _zone(v.tzinfo), v.fold],
                  lambda v: _temporal(dt.datetime, v)),
    dt.time: ("time", lambda v: [v.isoformat(), _zone(v.tzinfo), v.fold],
              lambda v: _temporal(dt.time, v)),
}
_RESTORE = {tag: unpack for tag, _, unpack in _STANDARD.values()}

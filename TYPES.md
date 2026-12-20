# Assigning Python objects to Pyrsisto

**Native containers are copied on assignment. Existing Pyrsisto objects are linked.** A copy includes nested containers and preserves shared references and cycles within one assignment. Separate assignments start separate copies. Persistent references embedded in a native structure remain links to their existing objects. Cross-store links are rejected.

```python
from pyrsisto import Storage

source = {"scores": [1, 2, 3]}
with Storage() as db:
    db.student = source
    db.other = source
    db.alias = db.student
    source["scores"].append(4)
    db.alias["scores"].append(5)
    assert source["scores"] == [1, 2, 3, 4]
    assert db.student["scores"] == [1, 2, 3, 5]
    assert db.other["scores"] == [1, 2, 3]
    assert db.alias is db.student
```

A weak cache preserves the identity of live handles within one open connection. Reopening a database creates new Python handles. All conversion, link changes and ownership checks for an assignment share a transaction. If a nested item fails conversion, the operation rolls back. An existing object with owned descendants or outside links is still protected against accidental replacement.

## Local API coverage

| Input | Stored behavior |
|---|---|
| None, bool, int, float, complex, str, bytes, Ellipsis, NotImplemented | Immutable values, including large integers, signed zeros, infinities and NaN |
| list, dict | Persistent mutable containers with nested ownership, item access, iteration and update operations |
| set, bytearray | Persistent mutable containers. Set members use the immutable value codec |
| tuple | Plain tuple for immutable data. An immutable sequence proxy holds references when a tuple contains persistent children |
| frozenset, range, slice | Values reconstructed from immutable components |
| memoryview | Read-only views use a byte snapshot. Writable one-dimensional unsigned-byte views use an independent fixed-size persistent buffer. Views do not share the source buffer |
| object() | A persistent identity sentinel |
| date, time, datetime, timedelta, timezone, ZoneInfo | Temporal values with fixed offsets or named zones. Named zones require a compatible local time-zone database |
| Decimal, Fraction, UUID, Path, PurePosixPath, PureWindowsPath | Typed snapshots |
| [Persistent class or instance](CLASSES.md) | Class definition and instance state stored in the same database |
| Registered plain class instance | A persistent subclass whose fields are stored individually. Its methods come from the registered application class |
| Explicit `db.Method(...)` declaration | [Stored source bound to its receiver](METHODS.md) |
| Registered class or function | A symbolic binding to trusted application code |
| Registered snapshot type | Application-provided conversion to and from immutable data |

Mapping keys can be strings or supported immutable, hashable values including tuples and frozensets. Equal numeric keys such as True, 1 and 1.0 share a slot. Iteration preserves the original key type. NaN is supported as a value only. Use ordinary string keys for attribute access. A dictionary remains a mapping, so use `db.people["Ada"]` for its entries.

Proxies are Python objects that implement common container operations. Exact built-in type checks, every specialized method, the C buffer protocol and live iteration during mutation are outside the current contract. Slices of persistent lists return ordinary lists. The copied items can still be persistent references. Converting an object into a set member or mapping key requires a supported immutable value representation.

## Plain classes, functions and methods

Register versioned names separately on each trusted connection. The following example assumes a fresh local database.

```python
from dataclasses import dataclass
from pyrsisto import Storage

@dataclass
class Counter:
    count: int = 0

    def increment(self):
        self.count += 1
        return self.count

def double(n):
    return 2 * n

def configure(db):
    db.register("demo.Counter/v1", Counter)
    db.register("demo.double/v1", double)

original = Counter()
with Storage("example.sqlite3") as db, db.transaction():
    configure(db)
    db.counter = original
    db.counter_type = Counter
    db.calculate = double
    assert db.counter.increment() == 1
    assert original.count == 0

with Storage("example.sqlite3") as db:
    configure(db)
    assert isinstance(db.counter, db.counter_type)
    assert db.calculate(db.counter.increment()) == 4
```

The fields in the instance dictionary are copied. Reading an instance does not rerun its initializer. Plain Python classes with conventional attribute access are the intended case. The proxy reserves _store, _id and _registered_name. Custom metaclasses, slots, custom attribute hooks, unusual descriptors, frozen dataclasses and extension types may need a snapshot codec. A method that changes multiple fields needs an explicit transaction to make the operation atomic.

### Executable objects across restarts

For a function or class assigned via the registration API, only a versioned name is stored. For source-backed behavior, see [stored methods](METHODS.md). Unknown names raise `UnregisteredError`. Resolving a registration does not import a module or run database-supplied source. Application code is trusted, including descriptors and decoders. Only bind code appropriate for the database and validate inputs before invoking it. The caller controls which code version a name resolves to. The name alone does not verify source integrity.

For reproducible behavior, keep the implementing package and its dependencies in version control, pin the artifact version and digest in deployment configuration, and retain old implementations until their records are migrated. A changed implementation should have a new binding name. Historical methods require individual review and explicit porting. Closures do not capture their runtime environments in Pyrsisto, and an already bound method is not a portable snapshot. Persist the instance and call its registered class method instead.

## Custom snapshots

For value types that need explicit reconstruction, supply both converters. The encoder must return an immutable value described above. The decoder must return the registered type. A change to a decoded snapshot requires reassignment to persist.

```python
from dataclasses import dataclass
from pyrsisto import Storage

@dataclass(frozen=True, slots=True)
class Point:
    x: int
    y: int

with Storage() as db:
    db.register("demo.Point/v1", Point,
                encode=lambda p: (p.x, p.y),
                decode=lambda xy: Point(*xy))
    db.location = Point(2, 3)
    assert db.location == Point(2, 3)
```

## Boundaries

Open files, sockets, active generators, coroutines, threads, frames and interpreter state cannot in general be resumed from saved object fields. Store a reopenable resource description or an explicit checkpoint, then recreate the live resource in trusted application code. Unsupported inputs fail explicitly.

The Unix socket service accepts nested JSON data for set and append. The creator receives write grants on new nodes and may grant access to others via the trusted owner API. Wire requests do not carry Python object identities, custom encodings or executable code. Use local Python for richer values. Database files using these additional types require this version of the Python client.

## Factory allocation and failed assignments

`db.Object()`, `db.Dict()` and `db.List()` allocate a persistent node immediately. If a later assignment fails, the unattached node remains in the database unless its creation and assignment were in one transaction that rolls back. This can happen even when the temporary Python handle is discarded. It does not change existing owned data, but repeated failures can grow the database. A writable local owner can preview the cleanup with `db.collect_orphans()` and remove abandoned nodes with `db.collect_orphans(dry_run=False)`. The collector retains everything reachable from the root or a live local proxy. It checks structural and reference integrity before and after deletion. It never runs automatically. Close other Storage connections before applying cleanup, since their live Python handles cannot be seen by this connection. Review the count and make a backup before using it on valuable data. A detached object that is no longer held by a Python handle is eligible for removal, including one deliberately prepared for later use.

Keep factory creation and assignment in one `with db.transaction():` block, and let an exception leave the block before catching it. The collector provides explicit cleanup when a failed assignment happened outside such a transaction.

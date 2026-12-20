# Pyrsisto

> “When the gods created man they allotted to him death, but life they retained in their own keeping.”  
> — *The Epic of Gilgamesh*, Tablet X, Siduri ([N. K. Sandars translation](https://richmond.la.utexas.edu/wp-content/uploads/2015/09/2_Sept-2-Gilgamesh-31-42.pdf))

> “Ephemeral as the flamelike budding leaves, men flourish on the ripe wheat of the grainland, then in spiritless age they waste and die.”  
> — *The Iliad*, Book 21, Apollo ([Robert Fitzgerald translation](https://maryh10000.substack.com/p/deities-fight-each-other))

Alas, objects are ephemeral. The classes we define live on in the code we write, but when we instantiate an object, we allot it a death at the end of the program: it wastes and dies.

We provide a magical incantation—`pyrsisto`—that frees objects from certain death and allows them to continue past the end of a program and even the apocalypse of machine shutdown.

Pyrsisto (pronounced “persist-oh”) makes it easy to transform your existing objects and data in Python code into values in a persistent hierarchy. When your program restarts, your objects and data are restored. Objects, dictionaries and lists retain familiar attribute and item access (so you don't have to modify your code); SQLite handles storage and transactions, while a local service adds per-object permissions and approved stored methods.

Pyrsisto is a working prototype under active use and development.

**Design principle.** Match Python semantics wherever possible. Let Python resolve behaviour such as inheritance and method binding. When persistence, transactions or access controls require a difference, document the reason and test the observable behaviour against an ordinary Python example, including after reopening the database.

It requires Python 3.11+ and uses the standard library. Run from this folder to use the local source, or install the package with `python3 -m pip install .`. Direct `Storage` use needs no server. Licensed under [Apache-2.0](LICENSE).

```python
import pyrsisto

pyrsisto.sqlfile = "demo.sqlite3"

with pyrsisto as po:
    if "people" not in po:
        po.people = po.Dict()
        person = po.Object()
        person.name = "Ada"
        po.people["ada"] = person

with pyrsisto as po:
    print(po.people["ada"].name)
```

[Persistent classes](CLASSES.md) let local programs store and edit shared Python behaviour directly in an image.

Set `pyrsisto.sqlfile` once when your program starts. Each `with pyrsisto` block opens a fresh connection and closes it on exit. Use `Storage()` for a disposable in-memory database. Run `python3 -B -m unittest discover -s tests -v` here to verify the prototype.

## Python object assignment

Assign a Python list or dictionary directly to make an independent persistent copy. Assign a stored object to another name to create a link. See [Python types and registered classes](TYPES.md) for supported values, examples, code versioning and limitations.

## Access control

Users receive grants directly or through groups. Optional [persistent access hooks](ACCESS.md) protect selected attributes and dictionary entries. The authenticated Python client uses the same checks as other socket requests. Installing the first hook marks the database as v4. Stop older processes before upgrading.

## Stored methods

Use `db.counter.advance = db.Method(source)` to persist a Python method on an object. The call `db.counter.advance()` binds the counter as `self`. See [stored methods](METHODS.md) for examples, execution privileges, transactions and how to approve a revision across restarts.

## Dedicated execution workers

[Run approved methods through the service](WORKERS.md) using normal Python calls such as `client.counter.advance(4)`. Execution is disabled until an administrator grants specific users or groups access to a reviewed revision. Nested calls share one worker and transaction. Each method inherits the calling user's permissions unless its administrator-approved grant specifies an execution user. They are separate processes running trusted code.

## Backend prototype

Read the [backend decision and performance measurements](BACKEND.md) before choosing a deployment model. Formats v3 and v4 index individual mapping fields. Lists are still rewritten as a unit. Keys can be supported immutable hashable values. Mutable Python data is stored using persistent proxies. Use item access for names that overlap methods.

Use a fresh path in a private directory. Files must be owner-only on Unix. Use `Storage(path, readonly=True)` for a read-only owner connection and `with db.transaction():` to commit a group of related changes together. Nested blocks use savepoints. [Factory objects are allocated immediately](TYPES.md#factory-allocation-and-failed-assignments), so create and attach them in a transaction when assignment may fail. Direct calls run as the trusted owner. Do not hand a database handle to untrusted code.

### Write-ahead logging

New files default to rollback journaling. Open an existing file without a mode to preserve its current mode. To select WAL, use a Python runtime linked to SQLite 3.51.3 or newer, or the confirmed backports 3.44.6 and 3.50.7. Check the Python runtime with `python3 -c "import sqlite3; print(sqlite3.sqlite_version)"`. The standalone sqlite3 command may use a different library.

```python
from pyrsisto import Storage

with Storage("store.db", journal_mode="wal") as db:
    db.check_integrity()
```

The service accepts `Server(path, socket_path, journal_mode="wal")` or `python3 -m pyrsisto.service store.db service.sock --journal-mode wal`. The service requires an existing Pyrsisto file in a private directory. A mode selection persists across restarts. To switch back, use `journal_mode="delete"` with a patched runtime. Stop other connections and take a SQLite-aware backup before changing modes. Read-only connections can require a mode but cannot change it. Older runtimes refuse WAL, including an existing WAL file.

Use local storage. Both modes retain synchronous EXTRA and macOS fullfsync. WAL uses a 1,000-page automatic checkpoint threshold. Long reads can delay reuse, so monitor log growth. See the [journal tests and local runtime instructions](JOURNALS.md).

See [online backup and restore](BACKUPS.md) for a tested snapshot procedure while the service is running.

## Ownership and guarded deletion

The first assignment of a new persistent object, dictionary or list establishes its owning container. Further references are links. The storage root cannot be owned. A reference back to an ancestor is a link. Primitive values and outgoing links do not count as owned children. Deleting an alias only removes the alias.

Both `del` and replacement check the entire owned subtree inside the write transaction. A blocked operation leaves the previous hierarchy intact. Reassigning the same object is safe.

| Condition | Exception |
|---|---|
| The target owns one or more descendants | `SubtreeError` |
| An outside link targets the object or any owned descendant | `LinkedObjectError` |
| Both conditions apply | `LinkedSubtreeError`, a subclass of both |

Catch `DeletionError` to handle all three. Each exception has a tuple `path`, a `descendant_count` excluding the target, and a `link_count` excluding internal links. A service error reports the requested path.

```python
from pyrsisto import Storage, DeletionError

with Storage() as db:
    db.report = db.Object()
    db.report.notes = db.List()
    db.shortcut = db.report.notes
    try:
        del db.report
    except DeletionError as error:
        print(error.path, error.descendant_count, error.link_count)
    assert db.report.notes[:] == []
```

Catching the exception skips the change. After reviewing the impact, a trusted owner can explicitly opt into deleting descendants with `db.delete("report", recursive=True)` or removing incoming links with `unlink=True`. The example requires both. For replacement use `db.replace("report", value, recursive=True, unlink=True)`. Apply these methods to the immediate container. Lists accept integer indices and slices. Removing external links can change other containers and shift list positions.

Service clients cannot override the guards. They need write access to the parent and to an owned object being removed. Rejected service batches roll back as a unit. The local owner API bypasses application permissions.

Object factories allocate a node before assignment. Wrap creation and assignment together in `with db.transaction():` and catch errors outside the block to roll back both. Standalone factory calls can leave unassigned nodes. There is no background collector for them. Older prototype files lack ownership information and are left untouched.

## Local service example

Under the service account, provision a disposable database in a private directory. Deliver the generated token privately to the authenticated application.

```python
from pyrsisto import Storage
from pyrsisto.access import issue_token, grant, set_groups

with Storage("pages.sqlite3") as db, db.transaction():
    db.article = db.Object()
    db.article.views = 0
    token = issue_token(db, "ada")
    set_groups(db, "ada", ["editors"])
    grant(db, db, "read", group="editors")
    grant(db, db.article, "write", group="editors")
```

Start the service with `python3 -m pyrsisto.service pages.sqlite3 /path/to/private/pyrsisto.sock`. Its default socket directory must already exist with mode 0700. For separate service and web accounts, keep the database directory private and use a separate socket directory owned by the service with mode 0710 and the designated web group. Pass its numeric group ID using `--socket-gid`. Keep paths short enough for Unix sockets. After an abnormal exit, confirm the old server is gone before removing a stale socket.

```python
from pyrsisto.service import request

result = request(address, token, [
    ["increment", ["article", "views"], 1],
    ["get", ["article", "views"]],
])
```

The client supplies the socket address and provisioned token. Data operations are get, keys, set, increment, delete, append and create. An approved method call uses a standalone call request. Paths use string or integer mapping keys and integer list indices. Create accepts object, dict or list. Set and append accept nested JSON objects and arrays with finite numbers. New containers receive creator write grants. Each batch is atomic and limited to 128 operations, 32 path segments and 256 KiB per frame. This is an experimental local service. Do not use irreplaceable data.

### Retrying a write after a lost reply

Use one server-issued ID per logical update. Call `event_id = client.new_request_id()` or `event_id = new_request_id(address, token)` from `pyrsisto.service` once, just before the first attempt. Save the exact ID with the operation before sending it. Reuse it after a timeout or client restart. Issuance is an authenticated read and consumes no receipt space.

```python
from pyrsisto.service import AlreadyCommitted, request

def record_view(address, token, event_id):
    try:
        request(address, token, [["increment", ["article", "views"], 1]],
                request_id=event_id)
    except AlreadyCommitted:
        return  # This exact update previously succeeded.
```

If a timeout or connection failure leaves the outcome unknown, call `record_view` again with the same event ID. The client never retries automatically. For an approved writable method, use `client.with_request_id(event_id).counter.advance(1)`. The ID covers the entire method call, including nested helpers. Normal attribute lookups on that view remain ordinary reads. Use one view per logical mutation. For a read-modify-write operation, use a single service increment or a writable method. Client-side `+=` performs separate requests and can compute a different value on retry.

- A successful first attempt returns its normal result. While the receipt is retained, an identical retry raises `AlreadyCommitted`. Reusing the ID with different operations, argument order, values or method revision raises `RequestConflict` for a valid writable request. Both exceptions are in `pyrsisto.service`. Handle a conflict as an application error.
- `client.committed(event_id)` or `pyrsisto.service.committed(address, token, event_id)` reports whether the current user has committed that ID. A false result may mean the original request is still running. Always retry with the same ID. A positive status alone cannot verify the intended arguments. Resubmitting the exact operation also checks its fingerprint.
- The service authenticates every attempt. Receipts belong to a Pyrsisto username within one database and survive token rotation. Keep usernames stable. A receipt stores the ID and a fingerprint of the ordered operations. It does not store method results or credentials. To see current data, read it with current permissions.
- Receipt creation and the update share one SQLite transaction in both journal modes. Failed transactions leave no receipt. Untagged requests retain their original behavior. Read-only batches and read-only methods reject request IDs. External side effects such as emails are outside the transaction.

### Receipt retention

`Server(..., receipt_limit=10_000)` or `--receipt-limit 10000` sets a positive limit per user for each of two independent receipt types. The default is 10,000 of each. Choose a window larger than the number of protected writes one account could complete during the longest expected retry delay. For example, at 100 protected writes per second the default covers about 100 seconds of continuous activity for that account. There is no clock-based expiry.

**Server-issued IDs** use a rolling window. Each successful protected write keeps the latest receipts in commit order and removes older ones in the same transaction. A failed write leaves the window unchanged. Lowering the limit takes effect for a user on their next successful rolling write. Raising it cannot restore deleted history.

- Each ID includes the next possible commit position and a random UUID. Concurrent issuances can share a position. Treat the entire ID as opaque. The service looks for an exact receipt before checking its position.
- If the position predates the oldest retained commit and the ID has no receipt, both submission and `committed()` raise `RequestExpired`. Even an unused ID can expire. The service can no longer distinguish an unused ID from a forgotten commit. Reconcile the outcome with application records before taking further action. **Never automatically retry an expired operation with a fresh ID.**
- The rolling table always keeps the newest commit position. Stop older service processes before upgrading. Do not manually clear receipt tables. Restoring an older backup can also discard retry history.

**Caller-supplied IDs**, including existing UUID strings and job identifiers, keep their previous meaning. They accept 1–128 ASCII letters, digits, underscores, periods, colons and hyphens. They carry no ordering information, so deleting their receipts could permit duplicate writes. The service keeps these receipts permanently and raises `ReceiptLimitReached` before executing a new caller-supplied ID at capacity. All existing receipts remain valid, including any already above a reduced limit. Use server-issued IDs for new work. For queued jobs, persist the issued ID alongside the job before submitting the write. Both exceptions are available from `pyrsisto.service`.

## Origin

The author created an earlier implementation called storserv.

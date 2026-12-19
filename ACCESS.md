# Optional access hooks

The default is the containing object's access control list. A grant names a user or a group. Membership is stored separately from objects. Write includes read, and no matching grant means no access. Owning a child in the storage hierarchy is independent of user and group grants.

The service checks the caller's ACL on every container it traverses. A hook can further restrict a field. A returned persistent child must also pass its own ACL. Scalar values do not need a separate ACL record.

| Operation | Object spelling | Dictionary spelling |
|---|---|---|
| Read | `__getattr__` | `__getitem__` |
| Write or replace | `__setattr__` | `__setitem__` |
| Delete | `__delattr__` | `__delitem__` |

Install one spelling per operation on a container. Both Python access styles use the same hook. Each operation is independent. Install all three to protect a field against reading, modification and deletion. The six special names are reserved for hook metadata and omitted from ordinary enumeration. List positions continue to use the list ACL.

## Example

This runnable demo uses a temporary database and private Unix socket. It simulates two users with the same object grants. Only Alice belongs to HR.

```python
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from pyrsisto import Storage
from pyrsisto.access import grant, issue_token, set_groups
from pyrsisto.client import Client
from pyrsisto.service import Server

with TemporaryDirectory() as folder:
    path = Path(folder) / "company.db"
    address = Path(folder) / "company.sock"
    with Storage(path) as db, db.transaction():
        db.employee = db.Object()
        employee = db.employee
        employee.name = "Pat"
        employee.salary = 100000
        alice = issue_token(db, "alice")
        bob = issue_token(db, "bob")
        for user in ("alice", "bob"):
            grant(db, db, "read", user=user)
            grant(db, employee, "write", user=user)
        set_groups(db, "alice", ["HR"])

        employee.__getattr__ = db.Method("""
            def read(self, name):
                if name == "salary":
                    self.require_group("HR")
                return self.default_getattr(name)
        """)
        employee.__setattr__ = db.Method("""
            def write(self, name, value):
                if name == "salary":
                    self.require_group("HR")
                    if type(value) is not int or value < 0:
                        raise ValueError("Invalid salary")
                self.default_setattr(name, value)
        """)
        employee.__delattr__ = db.Method("""
            def remove(self, name):
                if name == "salary":
                    self.require_group("HR")
                self.default_delattr(name)
        """)
        # Capture only the revisions just authored by the trusted administrator.
        pins = {employee[k].digest for k in ("__getattr__", "__setattr__", "__delattr__")}

    with Server(path, address, trusted_hooks=pins) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            hr = Client(address, alice)
            staff = Client(address, bob)
            hr.employee.salary = 110000
            assert hr.employee["salary"] == 110000
            assert dict(staff.employee) == {"name": "Pat"}
            try:
                del staff.employee["salary"]
            except PermissionError:
                print("Bob cannot delete salary")
            assert hr.employee.salary == 110000
        finally:
            server.shutdown()
            thread.join()
```

For a dictionary, assign `table["__getitem__"] = db.Method(source)` and delegate with `self.default_getitem(key)`. Use `default_setitem(key, value)` and `default_delitem(key)` for writes and deletion. Remove a hook through the local owner API, for example `del employee.__getattr__`. Removing it restores ordinary ACL behavior for that operation.

## Dispatch and authorization

- The hook's `self` is a context for one access. It exposes the authenticated username as `self.user`, current membership via `self.require_group("HR")`, and default accessors bound to that operation and key. A read can return a computed value. A write or deletion must delegate exactly once. Validation can run before delegation, and a setter can normalize the value.
- Group denial, a mismatched delegation, a raised hook exception or an unapproved revision denies the operation. The default operation's own errors, including a missing key and deletion safeguards, retain their normal semantics. Failed writes roll back their transaction. Exceptions do not undo external side effects. Keep hooks short and avoid side effects.
- The socket client's keys, items, values and length reflect readable fields. Enumeration checks each getter and skips denied keys, method definitions and children without read permission. Direct access to denied fields raises PermissionError. A missing field raises KeyError via item syntax or AttributeError via attribute syntax. A sequence of client operations can span multiple transactions. Use service.request for an atomic batch.
- A link to a protected object reaches the same hooks. A field rule on a reference only protects that path. To protect the referenced data everywhere, set the target's own ACL and hooks. Service clients cannot administer hooks or destroy an owned target with installed hooks. The database owner retains administrative control.
- Direct Storage connections are trusted owner connections. They run the hooks with `self.user` set to None and pass group checks. Use the authenticated Client for application users. The proxy supports mapping fields and indexed access. It is not a full remote Python runtime.

## Deployment

Approved hook source runs as Python with the service process's privileges. The context is a programming interface, not a security sandbox. Only deploy reviewed administrator code. Never compile client data or automatically approve source read from a database. Remote calls require a separate [execution policy](WORKERS.md). Hook approval never grants remote execution.

Save approved digests separately from user-controlled data. Reopen with `Storage(path, trusted_hooks=pins)` or `Server(path, address, trusted_hooks=pins)`. On the command line repeat `--trusted-hook SHA256` for each reviewed revision. Service approvals are fixed at startup. Redeploy approvals after an edit. Ordinary trusted_methods approvals do not enable hooks. When a hook is unapproved, access through that operation fails closed.

The first installed hook upgrades the database's format marker from v3 to v4 within the same transaction. New code reads both versions. Stop older clients and services before installing hooks. They have no enforcement logic and cannot reopen a v4 file.

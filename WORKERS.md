# Server-side method execution

Pyrsisto can run selected stored methods in dedicated Python processes. With no execution grants the server starts no worker processes and rejects method calls. A grant is specific to one receiver, field and source revision. The caller needs permission to reach and read the receiver and an execute grant for the method.

## Responsibilities

| Component | Responsibility |
|---|---|
| Client | Resolves a method handle and submits a digest, arguments and keyword arguments. It receives no method source. |
| Service | Authenticates the caller, checks the current path, revision and group membership, applies hooks and ACLs, and owns the transaction. |
| Worker | Runs reviewed Python with a receiver proxy. Each field operation returns to the service under the current method's execution identity. |

The original 6.0 client reconstructed a function from marshalled code in legacy/pstorage.py lines 1048–1060. The new service keeps ordinary method execution out of the database process. The existing separately approved access hooks still run in the service on each applicable operation.

## Example

Run from the storserv folder. Only the administrator's setup code needs the method source. The client simply calls the method.

```python
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from pyrsisto import Storage
from pyrsisto.access import grant, issue_token, set_groups
from pyrsisto.client import Client
from pyrsisto.service import Server
from pyrsisto.workers import ExecutionGrant

with TemporaryDirectory() as folder:
    path = Path(folder) / "store.db"
    socket = Path(folder) / "service.sock"
    with Storage(path) as db, db.transaction():
        db.counter = db.Object()
        db.counter.value = 1
        db.counter.advance = db.Method("""
            def advance(self, amount=1):
                if type(amount) is not int or amount <= 0:
                    raise ValueError
                return self.add(amount)
        """)
        db.counter.add = db.Method("""
            def add(self, amount):
                self.value += amount
                return self.value
        """)
        token = issue_token(db, "ada")
        set_groups(db, "ada", ["editors"])
        grant(db, db, "read", user="ada")
        grant(db, db.counter, "read", group="editors")
        grant(db, db.counter, "write", user="counter_writer")
        rules = [
            ExecutionGrant(db.counter.advance.digest, groups=["editors"],
                           readonly=False, execute_as="counter_writer"),
            ExecutionGrant(db.counter.add.digest, users=["counter_writer"],
                           readonly=False),
        ]

    with Server(path, socket, executions=rules, worker_count=1) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            client = Client(socket, token)
            assert client.counter.advance(4) == 5
            assert client.counter.value == 5
        finally:
            server.shutdown()
            thread.join()
```

For a persistent deployment keep a reviewed, administrator-controlled JSON policy separate from user data. Replace each placeholder with the corresponding 64-character digest recorded at approval. Never generate the allowlist automatically from the current contents of an untrusted database.

```json
[
  {"digest": "<advance digest>", "groups": ["editors"], "readonly": false,
   "execute_as": "counter_writer"},
  {"digest": "<add digest>", "users": ["counter_writer"], "readonly": false}
]
```

```sh
python3 -m pyrsisto.service store.db /path/to/private/service.sock \
    --execution-policy /path/to/reviewed-policy.json --workers 2 --method-timeout 3
```

Each grant accepts users and groups, with a match on either sufficient. Read-only is the default. Execution grants are loaded at startup. Restart to change the policy. Changes to token validity, group membership and object permissions apply to subsequent calls, including saved handles. Editing the source invalidates approval. An alias to the same receiver can use the same method if the entire alias path is accessible.

## Calling another method

Ada can read the counter and invoke `advance`. She cannot set the value directly or call `add`. The service authorizes `advance` as Ada, then runs its operations as `counter_writer`. The nested call to `self.add(amount)` needs its own approval for that user. It inherits the writer identity by default. A call such as `self.ledger.post(amount)` binds the helper to the ledger and checks the path to it.

- Only the administrator's external policy can set `execute_as`. It names a Pyrsisto user who must have read permission on the receiver. No login token is needed for that user. Object ACLs and field hooks see the same effective user. The calling method resumes with its own identity. The OS account stays unchanged.
- Grant the execution user only the rights the method needs. Review methods it can call, especially when a caller can choose a field name or replace a link. A helper has an independent approval. Approving a new helper revision can change an unchanged parent's behavior.
- A read-only method can call only read-only helpers. The entire call tree uses one worker, one transaction, one timeout and 128 receiver operations total. A helper lookup and invocation count separately. At most 16 method calls can be active, including the outermost call.
- A failed nested invocation aborts the entire request, even if the parent catches the exception. There are no remote savepoints. For an expected business outcome, return a value before making changes. Ordinary missing field lookups can still be handled with `KeyError` or `AttributeError`.

## Current contract and tradeoffs

- The receiver supports attribute and item reads, assignment, deletion and appending to a referenced list. Arguments and results should be JSON data. Return data explicitly instead of returning the receiver or another persistent proxy. Arbitrary library dependencies, files uploaded as code and HTTP routing are outside this prototype.
- One call occupies one transaction. Read-only calls use reader connections and may run concurrently. A write-capable call holds the service's single SQLite writer from authorization through execution. Keep write methods short. A failed operation, worker crash, deadline expiry or failed result encoding rolls back database changes. External effects cannot be rolled back. A connection loss after commit leaves the outcome unknown. Calls are never retried automatically. Use a [stable request ID](README.md#retrying-a-write-after-a-lost-reply) to retry a writable method without repeating a committed update.
- The pool starts workers lazily and reuses healthy processes. Defaults are two workers and three seconds for worker checkout and communication. These limits do not bound time waiting for the SQLite writer or running a service-side hook. A failed worker is discarded. The next call can create a replacement.
- Only reviewed code belongs in this pool. Workers receive no client credential, database connection or database path from the service. Their protocol uses framed JSON on a private socket pair. Python starts with isolated mode and without site packages. They still have the service account's OS permissions. Process separation contains an ordinary interpreter crash but does not sandbox malicious code. Python module state can persist across calls. Do not retain request data in module globals. For mutually untrusted authors, separate OS identities, filesystem and network restrictions, resource limits and additional review would be required.

## Measurements

See the [concurrent request benchmark](PERFORMANCE.md) for nested calls, worker pool sizes, batching and mixed read/write latency.

[Local results](worker-results.txt) from [benchmark_workers.py](benchmark_workers.py) use a temporary database, local sockets, one caller and no HTTP layer. Startup is a single observation. A saved method avoids two path lookups on each call. The test suite also verifies parallel readers, concurrent increments, revoked permissions, source changes, failed hooks, crashes and deadlines.

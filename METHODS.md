# Stored Python methods

A method belongs to a string field on a persistent object, dictionary, registered instance or the storage root. Its Python source lives in the database. Calling the field binds the containing object to `self`. A link to the container sees the same implementation and state.

## Create and reopen a method

Run the following in a fresh local directory. The two blocks can run in separate Python processes. Keep the approval file in a trusted location with write access limited to the application owner, separate from data supplied by users.

```python
from pathlib import Path
from pyrsisto import Storage

with Storage("counter.sqlite3") as db, db.transaction():
    db.counter = db.Object()
    db.counter.value = 0
    db.counter.advance = db.Method("""
        def advance(self, step=1):
            self.value += step
            return self.value
    """)
    assert db.counter.advance(3) == 3
    approved = db.counter.advance.digest

Path("counter.approved").write_text(approved, encoding="ascii")
```

The next process only needs the database and the trusted approval. It does not import the original function.

```python
from pathlib import Path
from pyrsisto import Storage

approved = Path("counter.approved").read_text(encoding="ascii").strip()
with Storage("counter.sqlite3", trusted_methods={approved}) as db:
    assert db.counter.advance() == 4
    print(db.counter.advance.source)
```

You can also supply a Python function to `db.Method(advance)` when its source is available. Use source text for interactive definitions. Functions must be synchronous, undecorated, with a first positional parameter named `self` and literal defaults. Import dependencies inside the function. Closures, generator functions and captured module state are unsupported. Syntax checks do not establish safety.

## Approval and revisions

- Assigning a declaration made with `db.Method(...)` authorizes the exact source, receiver ID and key on the declaring connection. Treat this API like installing application code. Never pass it unreviewed input.
- Reopening a database loads methods without running them. The local owner can inspect `.source` and `.digest` without approval. Calling an unapproved method raises `UntrustedMethodError`. Never automatically trust the digest of code just read from a database.
- To update, assign a new declaration and approve its digest after review. A previously saved handle to changed or deleted code raises `StaleMethodError`. The digest identifies content and location. Restoring identical source at the same location restores the same digest. Retire old approvals when retiring old revisions.
- Use `del db.counter.advance` to remove the field. A method is stored by value and follows the lifetime of its containing object. For shared behavior, link the container. To reuse the implementation on another receiver, explicitly declare the reviewed source there.
- A writable call uses one transaction or a nested savepoint. An uncaught failure rolls back that call's database edits. Files, network effects and other external actions are outside the transaction. Read-only connections can execute approved methods but cannot mutate the store.
- Compiled code is cached in memory. Each call gets fresh globals and defaults. No Python bytecode is stored. Existing named registrations still work independently, including methods supplied by registered classes.

## Trust boundary

Approved methods run as ordinary Python with the full privileges of the local process. The digest pins a revision. It does not authenticate its author, constrain imports, verify dependencies or sandbox execution. See [Python's execution semantics](https://docs.python.org/3/library/functions.html#exec). Review how approved code uses mutable data as carefully as the source itself.

The socket service executes only methods listed in the [worker execution policy](WORKERS.md). A permitted client receives a callable handle bound to the approved digest. It cannot fetch source or install code. Ordinary application reads still use [separately approved access hooks](ACCESS.md). JSON containing a key named `method` stays ordinary data. Parent deletion rules still apply. Webjects.py will need explicit routing before exposing selected methods to HTTP requests.

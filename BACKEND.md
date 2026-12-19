# Choosing the Pyrsisto backend

**Recommendation for the next iteration** — use SQLite as a transactional store for an object graph. Give every object a stable ID, and index each named relationship by parent ID and name. Keep filesystem storage in contention for large immutable files. Revisit the decision if the real workload is predominantly independent single-file writes.

## Update for format v3

The [ownership index](pyrsisto/ownership.py) distinguishes a single owning edge from additional links. It indexes incoming references and enforces a unique owner with a partial unique index. Ownership survives list reindexing and reopening the database. Both explicit deletion and replacement protect descendants and incoming links. See [guard behavior](README.md#ownership-and-guarded-deletion). Service deletion of an owned object now requires write access to that object as well as its parent.

The measurements below describe v2. They predate the extra cost of maintaining the ownership index.

## Does a relational model fit?

Consider a route such as `db.site.pages.article.title`. Most Python code sees a tree. Assigning `db.featured = db.site.pages.article` gives one object two incoming references. A method or page can also point back to its parent. This is a graph. Object identity should survive a rename, another link and deletion of one link.

| Model | How it serves the hierarchy | Where it costs us |
|---|---|---|
| Unix directories and files | Path resolution, inspection, ordinary tools and individual replacements are natural. | Shared directories require links or a separate identity map. Moving a path can change inherited permissions. Updating several files and their permissions atomically needs a journal or versioned snapshots. |
| Relational table for each Python class | Useful for a fixed business schema and SQL analytics. | Dynamic attributes, heterogeneous values and changing classes complicate schema migrations. |
| One JSON document per tree | Simple to load a complete small tree. | Small updates rewrite the document. Shared identities and concurrent changes are awkward. |
| Stable nodes and named edges in SQLite | A row represents an attribute. The same child ID can appear under several parents. Scalar updates touch one entry. Transactions cover relationships, data and grants. | More lookups per deep path. Ordered containers and reclaiming unreachable cycles need explicit designs. SQLite serializes writers. |

The benchmarked v2 prototype stores dictionary and object fields in indexed rows. It keeps references inside JSON values, lists in whole JSON arrays and unlinked nodes indefinitely. The [edge experiment](hierarchy.py) instead splits each field into a scalar or a child ID with foreign keys. It uses the same table for every object type. This is a candidate schema, separate from the service.

For example, a root-to-article path can be represented by the following records. IDs are illustrative.

| Parent | Name | Child | Scalar |
|---|---|---|---|
| root | site | S | |
| S | pages | P | |
| P | article | A | |
| root | featured | A | |
| A | title | | Introduction |

The next API should support explicit full-path reads and batching, as well as ordinary Python access. Python evaluates chained attribute expressions a step at a time. A single prepared SQL query is practical when Webjects.py already knows the entire route. For a loop, hold the resolved object and check access on each request. Avoid caching authorization decisions across requests. Use a short transaction when several reads must see one consistent snapshot.

## Local measurements

Python 3.11.1, SQLite 3.39.4, Apple silicon Mac. These are short synthetic warm-cache runs on temporary data. There were 10,000 integer fields at the root and 100 at the nested article. The parallel runs used eight Python clients, one Unix socket connection per request, JSON framing, bearer authentication and group checks. Mixed traffic did nine reads per single counter increment. Each backend serialized its writers. The filesystem fixture supports only this workload and does not implement a general object database.

| Operation | SQLite v2 | One Unix file per field |
|---|---:|---:|
| Direct root lookup, median | 4.5 µs | 16.6 µs |
| Direct three-link traversal plus field, median | 19.1 µs | 15.6 µs |
| Field lookup after resolving the article, median | 4.3 µs | 14.6 µs |
| Single synced field update, median | 12.77 ms | 9.49 ms |
| Parallel root reads | 4,712/s | 3,924/s |
| Parallel nested reads | 2,344/s | 2,699/s |
| Parallel nested mixed requests | 585/s | 1,181/s |
| Nested mixed latency, 95th percentile | 30.19 ms | 63.25 ms |
| Allocated regular-file space | 640 KiB | 39.5 MiB |

Files handled more mixed requests, with longer delays at the 95th percentile. SQLite improved substantially on flat read throughput when the service began reusing connections. [First run](comparison-first.txt) and [pooled run](comparison.txt) used different fixtures for the nested portion. Neither run measures HTTP, TLS, real page rendering, cold starts or multiple machines. The two durability paths are different. Only SQLite supports a multi-object commit here. Do not extrapolate these numbers to all filesystems or SQL engines.

In a separate [hierarchy test](hierarchy.txt), 2,000 owner-only lookups at each depth compared Python traversal with one prepared SQL statement. For three links plus a scalar, median time fell from 19.9 to 5.3 µs. At eight links it fell from 44.4 to 7.1 µs. That measures a known path with SQL and parameter layout prepared ahead of time. It excludes authorization and transport. A production implementation must check every traversal and destination before returning data.

The [v1 baseline](benchmark-before.txt) took 779 µs to read one field from a 10,000-key dictionary. [Indexed v2](benchmark-after.txt) took 4.9 µs. Stronger sync settings increased the median single update from 2.03 to 12.87 ms. A transaction containing 100 updates took 14.07 ms total. Batch logically related page changes. Keep rendering and network waits outside the write transaction.

## Recovery

SQLite uses DELETE rollback journaling, synchronous EXTRA and fullfsync on this Mac. A successful write response follows commit. Treat a lost response as an unknown outcome. The current service supports [durable request IDs](README.md#retrying-a-write-after-a-lost-reply) for safe retries. The installed SQLite versions 3.39.4 and 3.48.0 are within the upstream [WAL-reset affected range](https://sqlite.org/wal.html#walreset). Check vendor patches or move to a fixed version before testing WAL. See [SQLite sync settings](https://sqlite.org/pragma.html#pragma_synchronous) and [atomic commit assumptions](https://www.sqlite.org/atomiccommit.html).

The crash test committed a marker and a list, began a second transaction, forced dirty pages out of a small cache, then exited without cleanup. On reopen the committed values survived, all incomplete changes disappeared, integrity checks passed and the database accepted a new write. For Unix files the test exited just before and just after replacing one field and observed the correct old or new value. The file fixture syncs a private temporary file, renames it and syncs the directory. A crash before rename can leave an orphan. A crash between two independent replacements can expose a partially changed object.

These are process exits. No physical power loss was induced. Durability still depends on the OS, filesystem, hardware and truthful flush behavior. Before deployment, test hard resets in a disposable environment, disk-full behavior, independent backups and restoration. On suspected failure, stop writers and preserve the database with its journal. Never discard a hot journal. Reopen with the owner process for recovery. Run check_integrity() and verify application invariants before accepting traffic. SQLite structural checks do not check the meaning of JSON references.

## Access control

The historical 6.0 storserv walked up the filesystem for the closest action-specific Permissions list, loaded application roles from files and used a dedicated service account. Unix protected the files, while Python resolved web identities. That distinction remains useful with either backend.

The prototype uses explicit per-object grants for users and groups. Write includes read. Grants combine by union, and missing grants deny access. The service checks every container and the target, including aliases. A readable parent does not confer child access. Write on the parent controls its fields, including replacing or removing a link. Write on the child controls its contents. A creator gets write access to a new child. This simpler policy does not reproduce the old action inheritance. For migration, decide separately whether to support traversal without reading fields, link management, inherited defaults and method execution. Never let a second link bypass the destination policy. See [OWASP authorization guidance](https://cheatsheetseries.owasp.org/cheatsheets/Authorization_Cheat_Sheet.html).

The database owner is trusted. Direct Storage access bypasses application grants. Keep the database, journal and backups under a dedicated OS account in a private directory. Only the local socket should be available to Webjects.py. Tokens are secrets. The service stores SHA-256 digests of generated high-entropy tokens. Group membership comes from the service database. Revocations apply to subsequent batches. There is no expiry, audit trail, credential delivery mechanism or public login yet. Do not expose the service directly to a browser.

## Reproduction

Run from this folder on macOS with Python 3.11 or 3.13. The socket tests require permission to bind local Unix sockets.

```sh
python3 -B -m unittest discover -s tests -v
python3 -B benchmark.py
python3 -B compare.py
python3 -B hierarchy.py
```

[Benchmark code](compare.py) uses only temporary fixtures. The filesystem variant borrows the same socket server and an idle SQLite fixture at startup. Its timed data and permission operations use files only. Direct measurements exclude permission checks. The tests exercise same-owner sockets. A deployment with separate operating-system identities requires an additional permissions test.

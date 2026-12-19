# Backup and restore

Use the SQLite backup API through `pyrsisto.backup` to copy a committed snapshot while Pyrsisto is running. The destination must be a new file in an owner-only directory. The copy includes object data, ownership relationships, access grants, stored methods, credentials and request receipts.

```python
from pyrsisto.backup import backup_database, restore_database

backup_database('live.db', '/private/backup/store.db')
restore_database('/private/backup/store.db', '/private/restored/store.db')
```

`backup_database` opens a separate read-only connection. It copies a consistent snapshot into a temporary file in the destination directory, validates the copy, syncs it, and publishes it under the requested name. An existing destination is never replaced. The temporary file is removed if copying or validation fails. Keep the source and destination on local storage. The source can remain open for normal service requests.

`restore_database` validates a backup and copies it to a **new** database path. Start a new service on that path and provision its external execution grants and trusted access-hook approvals separately. These approvals are not stored in the database. The restored credentials and object permissions are preserved, so protect the restored file and socket directory as carefully as the original. The restored journal mode follows the backup image, and WAL still requires a supported SQLite runtime.

A restore from an older snapshot also restores older receipt history. Writes acknowledged after that snapshot are absent, and their IDs may be accepted again. Before using a restore as the live database, reconcile acknowledged operations against an independent record. Do not retry old jobs solely because their receipt is absent from the restored copy.

[Backup tests](tests/test_backup.py) copy both journal modes, validate a restored hierarchy and receipt, and take snapshots while writes continue. The [restored access checks](tests/test_restore_access.py) cover users, groups, aliases, protected fields and external method approvals. The checks use temporary databases. They do not replace periodic off-machine backups, restore drills or physical power-loss testing. SQLite documents its [online backup API](https://www.sqlite.org/backup.html).

A [larger disposable fixture](benchmark_backup.py) copied and restored 500 records, 50 aliases and 503 access grants in each journal mode. On the test Mac, each snapshot was about 1.1 MB and each copy took about 6–7 ms. These single observations measure a warm local filesystem and are not a capacity estimate.

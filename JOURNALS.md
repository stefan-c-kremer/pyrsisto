# Rollback and write-ahead logging for Pyrsisto

WAL is now opt-in. See the [API and service options](README.md#write-ahead-logging). The initial comparisons below predate the version safeguard. The current benchmark and writer-kill harness use the supported Pyrsisto API and require a patched runtime.

## Local runtime

The test Mac used a local Python launcher linked to SQLite 3.55.0 built from the [official amalgamation](https://sqlite.org/download.html), verified against published SHA3-256 `d1ae05ff834bde94ce8d795034d3727ea12fae09711b96703539ba580b824214`. The launcher and dylib are machine-specific and excluded from this repository. For WAL, use a Python build linked to a supported SQLite version and verify `sqlite3.sqlite_version` before running the tests.

## Patched service tests

Each run used two workers, eight clients, one writer, 1,000-page automatic checkpoints and ten rounds of 4,000 nested calls. Each client ran 500 calls per round with a 90/10 read/write split. An initial 5,000-call round was discarded because its partial ten-call cycles made the expected write count incorrect. The corrected runs each verified all 4,000 extended increments and 560 earlier increments after reopening.

| Run | Extended requests/s | Read p95 range, ms | Write p95 range, ms | Final TRUNCATE, ms |
|---|---:|---:|---:|---:|
| [First](wal-sustained.txt) | 1,964 | 0.597–0.725 | 37.079–75.474 | 16.233 |
| [Repeat](wal-repeat.txt) | 1,941 | 0.601–0.702 | 37.092–49.794 | 10.717 |

Rates are total requests divided by the sum of timed round durations. Ranges are per-round percentiles. The first run overlapped other testing near its end. Both runs sampled five distinct [WAL header salt pairs](https://sqlite.org/fileformat2.html#walreset) at round boundaries, demonstrating at least four resets after completed checkpoints per run before manual truncation. The largest sampled WAL size was 4,120,032 bytes. This is a small, hot dataset with short readers. These samples do not bound size or latency under long-lived read transactions.

[Recovery results](wal-recovery.txt) cover 18 writer kills per mode on SQLite 3.55.0. Pyrsisto reopened each database directly, checked its mode, full integrity, foreign keys and complete transaction state. All acknowledged changes survived. Five WAL transactions committed before their acknowledgment reached the parent. These are process failures only.

## Initial performance comparison

[Benchmark](benchmark_journals.py) and [raw timings](journal-results.txt). Two runs per mode, ordered DELETE, WAL, WAL, DELETE, on macOS arm64 with Python 3.11.1 and SQLite 3.39.4. Ranges show the two observations. Two workers, one writer, eight read-only connections, one authenticated user, a hot counter and nested methods over local sockets. C clients issue the next request as soon as the previous one finishes. The service and load generator share an interpreter. There is no HTTP layer.

| Workload | C | DELETE + EXTRA | WAL + EXTRA |
|---|---:|---:|---:|
| Median increment including commit | 1 | 15.63–16.03 ms | 5.12–5.78 ms |
| Committed increments/s | 8 | 65–67 | 175–222 |
| Reads/s, read-only workload | 8 | 2,468–2,513 | 2,546–2,595 |
| Requests/s, 90% reads and 10% increments | 8 | 518–542 | 1,971–2,014 |
| Read p95, mixed workload | 8 | 7.11–87.44 ms | 0.64–1.06 ms |
| Write p95, mixed workload | 8 | 30.11–46.27 ms | 37.25–37.32 ms |

The largest gain was in mixed traffic. Write p95 in that test did not consistently improve. Each database passed integrity and foreign-key checks after reopening with exactly 560 increments. Both modes retained synchronous EXTRA and fullfsync. The WAL autocheckpoint setting was 1,000 pages. A final explicit TRUNCATE checkpoint cost 8.16–8.24 ms outside timed requests. These short runs do not establish sustained performance through repeated automatic checkpoints or long reader snapshots.

## Abrupt process termination

[Writer kill test](journal_recovery.py) and [results](recovery-results.txt). On SQLite 3.39.4 each mode passed 18 SIGKILL trials, three after an acknowledged commit, three during a 512 KiB dirty transaction with a small page cache, and twelve racing the second commit. WAL autocheckpointing was disabled in this test to leave work in the log. SQLite reopened the database before the Pyrsisto read-only checks. Both balances, the list, payload, field set and integrity checks agreed with one complete version in every trial. Every acknowledged change survived.

Four WAL trials recovered the second transaction without an acknowledgment reaching the parent. Either mode can leave the caller uncertain after a lost reply. Pyrsisto now supports [durable request IDs](README.md#retrying-a-write-after-a-lost-reply). The [retry tests](tests/test_retries.py) kill a disposable server after commit and before it sends the reply, then restart and resubmit the same increment in both journal modes.

Killing a process preserves the OS cache. These measurements cannot establish how an SSD handles sudden loss of power.

## Simulated power loss

[File replay simulator](journal_power.py) and [results](power-results.txt). APSW 3.55.0.0 with SQLite 3.55.0 intercepted SQLite file operations on a clean Pyrsisto database. Three SQL transactions changed two balances, a version marker and a 16 KiB field. The WAL test included a RESTART checkpoint after transaction two and reuse of the log. The simulator checked the visible file against disk at each file sync.

For selected events it replayed all visible bytes, only synced state, and a half-written prefix of the current write with earlier writes visible. Each image was reopened separately without shared-memory state. Checks required consistent fields, a complete permitted version and passing SQLite integrity and foreign-key checks.

| Configuration | Images replayed | Images missing acknowledged changes | Inconsistent images |
|---|---:|---:|---:|
| DELETE + EXTRA | 264 | 0 | 0 |
| WAL + EXTRA | 135 | 0 | 0 |
| WAL + NORMAL control | 129 | 13 | 0 |

Images include repeated states. Counts are coverage examples, not failure probabilities. The model assumes successful syncs persist and models directory deletion using SQLite's sync-directory flag. It omits arbitrary write reordering, device failures, filesystem-specific metadata behavior and dishonest flushes. The simulation exercised the storage format through SQLite directly on a newer engine. No physical power cut was performed.

## Operational decision

SQLite describes [EXTRA, FULL and NORMAL](https://sqlite.org/pragma.html#pragma_synchronous) and the [storage assumptions behind atomic commit](https://sqlite.org/atomiccommit.html). DELETE protects old pages in a rollback journal and EXTRA also syncs the directory after deletion. WAL syncs committed log records with FULL or EXTRA. A checkpoint later transfers pages to the database. NORMAL can lose recent acknowledged writes after power loss.

The two installed Python runtimes use SQLite 3.39.4 and 3.48.0. SQLite documents a [rare WAL reset race](https://sqlite.org/wal.html#the_wal_reset_bug) involving competing writers or checkpoints, fixed in 3.51.3 and later and backported to 3.44.6 and 3.50.7. This service test used one write-capable connection. Require a confirmed fix before deployment. Keep WAL on local storage and use a SQLite-aware backup. A live database may depend on its [WAL file](https://sqlite.org/wal.html#the_wal_file). Never discard sidecars to force recovery.

For hardware validation use an expendable test host and an independent durable acknowledgment log. Cut power at randomized points during writes and checkpoints, reboot, verify all acknowledged request IDs and complete transfers, and check integrity before resuming. Allow complete transactions whose replies were lost. Never perform that test on a working machine.

## Reproduction

Run from storserv. Each script uses temporary databases. The first three commands use the Python standard library linked to patched SQLite. The simulator needs APSW in a separate test environment.

```sh
./.wal-runtime/python3 -B benchmark_journals.py
./.wal-runtime/python3 -B benchmark_journals.py --sustained
./.wal-runtime/python3 -B journal_recovery.py
python3.13 -m venv /tmp/pyrsisto-journal-venv
/tmp/pyrsisto-journal-venv/bin/python -m pip install apsw==3.55.0.0
/tmp/pyrsisto-journal-venv/bin/python -B journal_power.py
```

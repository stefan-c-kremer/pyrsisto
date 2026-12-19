# Pyrsisto request performance

See the [rollback and WAL comparison](JOURNALS.md) for concurrent writes, crash recovery and simulated power loss.

Run `python3 -B benchmark_requests.py` from the storserv directory. See the [initial run](request-results.txt), [expanded repeat](request-results-repeat.txt) and [benchmark source](benchmark_requests.py). The repeat adds concurrent field and ten-read cases and separates read and write latency in mixed traffic. It times the ten-read cases after the write tests, with a nonzero counter.

## What was measured

- Python 3.11.1 and SQLite 3.39.4 on macOS arm64. Each pool size used a new temporary database. The service reported DELETE journaling, synchronous EXTRA and fullfsync enabled. This exercise measured performance only. Power-loss recovery needs separate testing.
- One authenticated user, a small hot counter, ordinary object ACLs and approved methods. The service and client threads share one Python interpreter. Workers run in separate processes. Each socket request opens a new local connection. No HTTP server, network round trip, access hooks or application rendering is included.
- C is the number of concurrent client threads. Each sends its next operation after the previous one finishes. n is the total sample count. Throughput counts completed logical operations per wall-clock second. Latencies include queuing. The first call per pool includes one lazy worker startup and has only one sample. Other rows follow warmup.
- The nested read calls a stored helper that reads one field. The nested write calls a helper that increments and returns the value. The full path case resolves both the counter and its method each time. Other method tests use saved handles. A batch submits ten service operations in one request. The worker loop accesses the same field ten times through its proxy.
- Mixed traffic uses a staggered deterministic 90% reads and 10% increments. A separate synthetic read sleeps for 5 ms to measure overlap when a worker is occupied waiting. Timing the sleep does not model CPU-heavy work.
- The harness checks the final counter and the complete series of returned increment values after each workload. It reopens each database and checks integrity after server shutdown. These short, fixed-order runs give local comparisons. They do not establish production capacity or a latency guarantee.

## Results

Single client, two workers, expanded repeat. The first nested call took 22.1 ms including startup.

| Operation | Median ms | 95th percentile ms |
|---|---:|---:|
| Field via socket | 0.084 | 0.198 |
| Saved method, no field reads | 0.155 | 0.186 |
| Saved method, one read | 0.200 | 0.285 |
| Nested read, saved outer method | 0.301 | 0.344 |
| Nested read, full client path | 0.463 | 0.549 |
| Ten reads through worker | 0.438 | 0.502 |
| Ten reads in a service batch | 0.207 | 0.239 |
| One service increment | 14.880 | 18.574 |
| One worker increment | 15.551 | 17.655 |
| One nested increment | 14.915 | 17.395 |
| Ten increments in one worker method | 16.080 | 17.586 |
| Ten increments in one service batch | 15.633 | 16.932 |

Calling a helper added about 0.10 ms in both runs. Comparing zero and ten reads gives roughly 25–28 microseconds per extra field access, including proxy communication, ACL checks, storage lookup and loop overhead. This difference between medians is an estimate of combined cost. The benchmark does not isolate socket transport alone.

The worker delivered 62 ten-increment transactions per second, or 620 increments per second, versus 64 individually committed increments per second. Each group of ten succeeds or fails together. The similar times across write paths point to a large fixed transaction cost. The benchmark does not separate filesystem sync time from the rest of the commit.

## Concurrency

Eight clients, expanded repeat. Each throughput column represents a separate workload. The last two columns describe only the mixed workload.

| Workers | Nested reads/s | Waiting reads/s | Mixed requests/s | Read p95 ms | Write p95 ms |
|---:|---:|---:|---:|---:|---:|
| 1 | 3,030 | 151 | 575 | 22.2 | 28.9 |
| 2 | 2,540 | 303 | 525 | 41.8 | 30.1 |
| 4 | 1,462 | 624 | 518 | 24.4 | 29.0 |

Both runs show more workers helping waiting methods and slowing tiny nested reads. For ten reads, a service batch was faster with a single client. At four clients the worker loop completed 1,798 requests/s compared with 1,424 for the batch. Benchmark the actual mix before choosing a path.

With two workers, increasing clients from one to eight raised mixed read p95 from 0.83 to 41.78 ms. Under writes alone the median nested increment rose from 14.9 to 128 ms while throughput stayed near 60–66 commits/s. Eight-client write p95 varied from 137 to 228 ms across runs. The service serializes writes. The measurements do not identify which waits dominate slow reads.

## Recommendations

Keep two workers as a starting point. Reuse method handles and group related writes in one short method when they belong in the same transaction. Avoid external waits inside write methods. Keep current durability settings. Before changing storage policy, measure time waiting for the writer, worker checkout, SQLite reads and commit separately. Repeat mixed traffic with separate client processes and realistic object trees to test how much of the slowdown comes from shared interpreter contention.

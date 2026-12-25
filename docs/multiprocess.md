# Multi-Process Pool Access

Status: done and tested. 60 of 60 tests pass.

## What changed

- The old "one process per pool" lock (`pool.lock` with an exclusive
  lock and `PoolLockedError`) is removed. Several engine instances, in
  one process or in several processes, can now open the same pool.
- Every public engine and file-handle call takes a pool-wide
  cross-process lock (`pool.op.lock`, `flock` on Linux). Nested calls in
  one process share the lock with a depth counter. File handles and
  direct store calls use the same lock.
- SQLite now runs in WAL mode with a 5 second busy timeout. Readers and
  crash recovery use it; writes are serialized by the pool-wide lock.
- Startup cleanup (temp files, orphan pieces, `tx_log`) runs under the
  pool-wide lock, so it cannot remove files of another process during a
  write.
- Auto restore removes stale `-wal` and `-shm` files before it copies a
  backup database back.

## Tests

- In-process: two `CPartitionStore` objects share one pool. A file
  written by one is read by the other, and verify passes.
- Two processes: two Python subprocesses write 4 files each, 150 KB
  random data per file, into the same pool at the same time. Both read
  back their own data, and the final pool has 8 files and passes
  `verify_all()`.

## Limits

- The cross-process lock serializes all operations. Two processes do
  not read or write the pool at the same time; one waits for the other.
  This is safe and simple, but throughput of many small calls from
  different processes will be lower than the single-process case.
- Windows uses `msvcrt.locking` in a retry loop. That path is not tested
  here.
- `PoolLockedError` stays in the module for compatibility but the
  engine no longer raises it.
- A process that dies while holding the OS lock releases it
  automatically on Linux. SQLite WAL recovers the database on the next
  open.

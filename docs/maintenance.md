# Maintenance and Recovery Helpers

Status: done and tested. 52 of 52 tests pass.

## MaintenanceWorker

`engine.maintenance.MaintenanceWorker` runs periodic checks for one pool
in a background thread.

```python
from engine import CPartitionStore, MaintenanceWorker

store = CPartitionStore("D:/CPartitionPool", default_copies=2)
worker = MaintenanceWorker(
    store,
    interval=60.0,          # seconds between runs
    auto_repair=True,       # repair missing copies when a location returns
    backup=True,            # write metadata snapshot to each online location
    rebalance=True,         # move copies from fuller to emptier locations
    probe_unmeasured=True,  # measure speed of locations with no value yet
)
worker.start()
# ... use the pool ...
worker.stop()
store.close()
```

- `run_once()` runs one pass and returns a report:
  `{"changes", "repair", "backup", "rebalance", "probed"}`.
- On `start()`, the first pass runs at once, then waits `interval`.
- `stop()` stops the thread. Call `stop()` before `store.close()`.
- One failed pass is saved in `worker.errors` (last 20) and the worker
  keeps running.
- `on_report(report)` is called after each pass.
- No file in the pool is skipped; all calls use the engine thread lock.

## Metadata restore

`CPartitionStore.restore_metadata(pool_dir, backup_path, overwrite=False)`
copies a backup (made by `backup_metadata()`) to
`<pool_dir>/.cpartition/pool.db`.

- The pool must be closed.
- It checks the file is a SQLite pool database with a supported schema
  version and the core tables.
- It refuses to replace an existing database unless `overwrite=True`.
- A restored pool upgrades its schema on the next open if the backup is
  an older version.

## Auto restore on open

`backup_metadata()` also writes `pool_dir/.cpartition/backup_manifest.json`
with the list of backup paths.

When a pool opens:

- If `pool.db` is missing or empty and a manifest lists valid backups,
  the first valid backup is restored. `store.auto_restored_from` shows
  the path used.
- If `pool.db` is damaged (bad SQLite file, failed quick check, missing
  pool tables), it is first moved to `pool.db.corrupt-<id>`, then the
  first valid backup is restored.
- If the database is damaged and no manifest or no valid backup exists,
  open raises `CPartitionError`. It does not create a new empty pool.
- If there is no database and no manifest, open starts a new empty pool
  as before.

Limit: the manifest lives in the pool folder. If the pool folder itself
is lost, pass a known backup path to `restore_metadata()` by hand.

## Orphan cleanup on open

At open, each location vault is checked against the copies recorded for
that location. A piece file with no copy record for that location is
removed. This covers:

- a crash during a write (uncommitted piece file),
- a crash during evacuation or repair (extra copy of a live piece),
- stale temp files.

Recorded copies on other locations are untouched.

## Still outstanding

- An OS service or app that starts MaintenanceWorker. Only tests call
  `start()`/`stop()` now.
- Backup from a lost pool folder: the manifest is gone with the folder.
  The user must find a backup by hand.
- Parity or erasure coding.
- Mount layer (Linux FUSE or Windows WinFsp).

See `docs/outstanding.md`.

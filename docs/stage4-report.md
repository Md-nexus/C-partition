# Stage 4 Report --- Resilience (Copy Mode)

Status: copy-based redundancy works, with failure-domain placement
and recovery discovery. 66 of 66 tests pass.

## What was built

### Protection modes

- **Capacity mode** (`copies = 1`): one copy per piece. Uses capacity
  fully. No fault tolerance.
- **Mirror mode** (`copies = 2`): two copies of every piece on two
  **different** storage locations. Uses twice the capacity.

Set the mode for new files in one of these ways:

```python
store = CPartitionStore(pool_dir, default_copies=2)  # at pool creation
store.set_default_copies(2)                          # later
```

Each file keeps its own mode in the database (`inodes.copies`). New
writes to that file use its mode. Existing files are not changed.

### Behaviour in each state

| State | Read | Write | `verify` | `health` |
| --- | --- | --- | --- | --- |
| Both copies online and valid | ok | allowed | ok | healthy |
| One location offline (mirror) | ok from the other copy | refused for existing files that need the offline copy; new mirrored files need two online locations | lists the missing copy | file listed in `degraded_files` |
| One copy corrupt or missing | ok from the other copy | allowed for new pieces; old piece split needs every copy online | lists the corrupt/missing copy | file listed in `degraded_files` |
| No valid copy | `IntegrityError` or `LocationOfflineError` | refused | lists all copies | file listed |
| Both copies corrupt | error | refused | lists both | file listed |

No read returns bad or partial data. Errors are raised instead.

### Repair

- `repair(path)` and `repair_all()` copy a valid copy over a corrupt or
  missing copy on the same online location.
- If redundancy is still short and another online location has capacity,
  a new copy is placed there.
- If no valid copy exists, the piece is listed in `unrepaired` and
  nothing is overwritten.
- Report shape: `{"repaired": [{"path", "piece_id", "location_id"}],
  "unrepaired": [{"path", "piece_id", "reason"}]}`.

### Schema and migration

- Schema version 2 adds `inodes.copies`, `pieces.copies_expected`, and
  the `piece_copies` table (which location holds which copy).
- A version 1 pool database upgrades on open. Old pieces become single
  copies and stay readable. This is covered by a test.

## Failure domains

- Each location stores a `device_id` failure-domain value.
  `detect_device_id(path)` gets it automatically: the Linux block disk
  name behind the mount point (partitions map to the parent disk), or
  the Windows drive letter. Other cases return `None`.
  `set_location_failure_domain()` can set it by hand.
- Mirror copies prefer a location on a different `device_id` than the
  first copy. If no location on another domain has space, the pool
  falls back to any other location, so mirror still works with folders
  on one disk. Repair, protection change, and evacuation use the same
  preference.
- No warning is shown when the fallback happens. The user can check
  `list_locations()` device ids.

## Recovery when the pool folder is lost

- `CPartitionStore.find_backups(search_roots)` scans folders for
  `<folder>/.cpartition/metadata/pool.db` and returns valid backups,
  newest first.
- `CPartitionStore.recover_pool(pool_dir, search_roots)` restores the
  pool database from the newest valid backup into a new or existing
  pool folder.
- Tests cover a deleted pool folder restored from location backups, and
  skipping an invalid backup file.

## Later Stage 4 additions

- `evacuate_location(location_id)`: moves every copy off one online
  location to other online locations. Reports moved and unmoved pieces
  (for example when other locations are full). After it moves all
  copies, `remove_location` works.
- `poll_locations(auto_repair=True)`: when a location comes back
  online, runs `repair_all()` and stores the report in
  `store.last_repair`.
- `set_protection(path, copies)`: changes an existing file between 1
  and 2 copies. Raising copies needs free space; on failure it raises
  `NotEnoughSpaceError` and leaves the file unchanged. Lowering copies
  keeps one valid copy and removes the others.
- `backup_metadata()`: writes a SQLite snapshot of the pool database to
  `<location>/.cpartition/metadata/pool.db` on each online location.
  Restoring is a manual copy while the pool is closed.

Six tests cover these additions. Total: 37 of 37 tests pass.

## Still outstanding

See `docs/outstanding.md`: parity and erasure coding, physical
failure-domain detection, background monitor and backup schedules,
evacuation crash safety, mount layer, and Stage 5 placement.

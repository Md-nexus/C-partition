# Stage 1 Plan --- Storage Engine Prototype

This plan covers Stage 1 from `C-Partition_Concept.md`.
The goal is a Python engine that stores files across several locations.
It does not mount a virtual drive yet.

## Scope

In scope:

- Register and remove storage locations (folders on existing disks).
- Track assigned capacity and real free space for each location.
- Store file data in pieces across locations.
- Store all file and piece metadata in SQLite.
- Read, write, seek, update, rename, delete, list, and make folders.
- Store one file that is larger than any single location.
- Verify data with SHA-256 checksums.
- Recover from an interrupted write.
- Simulate a location that goes offline and comes back.

Out of scope for Stage 1:

- A virtual drive letter (WinFsp / Dokany).
- Games, Steam, and real applications.
- Redundancy, parity, and erasure coding.
- SSD/HDD performance scoring and migration.
- A graphical interface.

## Layout

New files:

```
engine/
  __init__.py
  models.py      # plain data classes: Location, FileRecord, Piece
  db.py          # SQLite schema and queries
  location.py    # location folder checks, capacity, online/offline
  allocator.py   # picks a location for each new piece
  store.py       # CPartitionStore: public file API
  integrity.py   # checksums and verify/repair helpers
tests/
  test_store.py  # Stage 1 behaviour checks
docs/
  stage1-plan.md # this file
```

The two old scripts stay where they are. They are the file splitter.
The engine does not import them.

## Storage format on disk

Each location is a folder the user picks, for example `D:\CPartitionData`.

```
D:\CPartitionData\
  .cpartition\
    location.json     # location ID, format version
    vault\
      <piece-id>      # raw data pieces
  (other user files in the folder stay untouched)
```

Rules:

- The engine only creates `.cpartition/` inside a chosen folder.
- It never deletes or moves files that it did not create.
- It writes a new piece to a temporary name, then renames it. A crash
  cannot leave a half-written piece with the final name.
- Reserved capacity is a setting. The engine will not write past it, and
  it always keeps a safety margin below the real free space of the host
  disk.

## Metadata database

One SQLite file per pool, for example `.cpartition/pool.db` on the first
location. Tables:

- `locations`: id, path, status, capacity_bytes, used_bytes, created_at.
- `inodes`: id, parent_id, name, kind (file or folder), size, created_at,
  updated_at. A unique index on (parent_id, name) gives normal rename
  and delete rules.
- `pieces`: id (random UUID), inode_id, offset, length, location_id,
  sha256. `offset` is the byte position in the virtual file.
- `tx_log`: operation type, inode_id, state, payload. Written before a
  change and cleared after it commits.

Transactions:

- A write or delete first writes its intent to `tx_log`.
- It applies the change in one SQLite transaction.
- On start, any open `tx_log` row is checked. Pieces that were not
  committed are removed. Committed pieces that are on disk but not in
  `pieces` are added back or removed by the repair step.

## Public API: `CPartitionStore`

Methods work like a normal file system on paths such as `Videos/Film.mkv`:

- `add_location(path, capacity_bytes)`, `remove_location(location_id)`
- `list_locations()`, `set_location_online(location_id, online)`
- `mkdir(path)`, `listdir(path)`, `stat(path)`
- `open(path, mode)`: returns a file object with `read`, `write`,
  `seek`, `tell`, and `close`. Modes: `rb`, `wb`, `r+b`, `ab`.
- `rename(src, dst)`, `delete(path)`
- `verify(path)` and `verify_all()`
- `capacity()`: total, free, used, degraded

A logical file is a sorted list of pieces. Each piece has an offset and a
length. Read and write at any byte position find the pieces that cover
that range. A write that crosses a piece edge splits, replaces, or
shrinks pieces as needed. New data is kept in 8 MB pieces by default
(the piece size is a setting).

## Allocation

Start simple, then improve:

1. Round-robin by remaining assigned capacity. This is the first rule.
2. Prefer the location with the most remaining capacity.
3. Later: prefer faster locations for small random files.

For each new piece, the allocator asks each online location for its
remaining capacity. It picks one that can hold the piece and keeps a
minimum reserve. If no online location can hold the piece, the write
fails with a clear "not enough space" error. It does not write partial
data without reporting it.

## Failure handling (Stage 1 level)

- Each location has a status: online or offline. Tests set it directly.
  A real path check also marks a location offline if its folder is gone.
- A read that needs a piece from an offline location raises
  `LocationOfflineError` with the path and the location. It never
  returns zeros or partial data as if the read succeeded.
- A write that needs to replace a piece on an offline location fails
  before changing anything.
- `capacity()` and `stat` mark files with missing pieces as degraded.
- When the location comes back online, reads work again. No repair is
  needed unless a piece is missing from disk.
- `verify` compares each piece on disk with its stored SHA-256 and
  reports missing or corrupt pieces by file and piece ID.

No redundancy in Stage 1. The plan states this clearly: losing a location
makes its pieces unavailable until the location returns.

## Task list

### 1. Project base
- [x] Add `engine/` package and `tests/` folder.
- [x] Add a short `pyproject.toml` or keep plain Python with `pytest`.
      Pick one in the first commit.
- [x] Write `models.py` and the SQLite schema in `db.py`.
- [x] Test: open a new pool, reopen it, schema version checked.

### 2. Locations and capacity
- [x] `add_location` creates `.cpartition/`, writes `location.json`.
- [x] Reject a path that is not a folder, has no write access, or is
      already registered.
- [x] Track assigned capacity and real free space (`shutil.disk_usage`).
- [x] Test: capacity math, safety margin, remove location with data.

### 3. Piece store and allocator
- [x] Write and read a piece through a location with temp file + rename.
- [x] Round-robin allocator with capacity limit.
- [x] Test: allocator stops at assigned capacity and reports full.

### 4. File operations
- [x] `open`/`read`/`write`/`seek`/`tell`/`close` on the virtual path.
- [x] `mkdir`, `listdir`, `stat`, `rename`, `delete`.
- [x] Write at an offset past the end of a file extends with zero bytes,
      like normal files.
- [x] Write that splits a piece at both edges.
- [x] Test: file larger than either location is stored and read back
      byte-for-byte equal.
- [x] Test: seek and partial read, in-place edit that keeps other bytes.
- [x] Test: rename, overwrite, delete frees capacity.

### 5. Integrity and recovery
- [x] SHA-256 per piece, checked on every read option.
- [x] `verify` and `verify_all` report corrupt and missing pieces.
- [x] Leftover temp files and uncommitted `tx_log` rows are cleaned on
      open.
- [x] Test: corrupt one piece byte, verify catches it.
- [x] Test: kill a write midway (simulate), reopen, old state intact.

### 6. Offline location
- [x] `set_location_online(id, False)` and path-gone check.
- [x] Read through an offline location raises a clear error.
- [x] Capacity reports degraded values.
- [x] Return online restores reads.
- [x] Test: site of missing piece is reported by path, piece ID, and
      location.

### 7. Wrap-up
- [x] Write a short `docs/stage1-report.md`: what works, what failed,
      limits found, and what Stage 2 needs from the engine.
- [x] Add a demo script that splits a large test file across two local
      folders and reads it back.
- [x] Update README with Stage 1 status.

## Decisions to make in the first coding session

- Python version floor (suggest 3.10+).
- Test runner: `pytest` (suggested) or `unittest` from the standard
  library only.
- Pool metadata location: first registered folder (suggested) or a
  separate user data folder.
- Piece size default and minimum reserve per location.

## Acceptance check for Stage 1

1. Two folders on two different drives are registered with a capacity
   cap each.
2. A file larger than either cap is written to one virtual path.
3. The file reads back equal to the source, with random seeks.
4. An edit inside the file changes only the edited bytes.
5. Rename and delete work, and delete frees capacity.
6. Corrupting a piece is caught by `verify`.
7. Marking a location offline makes reads that need it fail with a
   clear error. Marking it online makes them succeed again.
8. Reopening the pool keeps all file and location state.

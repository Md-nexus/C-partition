# Stage 1 Report --- Storage Engine Prototype

Status: working. Tests pass (13 of 13) and the demo runs.

## What works

- Storage locations are folders on existing disks. Each one gets a
  `.cpartition/` folder with `location.json` and a `vault/` folder.
- Locations have an assigned capacity, a used amount, and a remaining
  amount. The engine also checks the real disk free space and keeps
  16 MB untouched. A configured reserve is kept per location.
- Files use virtual paths such as `Videos/Film.mkv`. Folders, rename,
  delete, and directory listing work.
- File handles support `read`, `write`, `seek`, `tell`, and `close`, with
  modes `rb`, `wb`, `r+b`, and `ab`.
- A file larger than any single location is split into pieces, spread
  round-robin across online locations, and read back equal.
- Writes at any position replace only the covered bytes. Writes past the
  end zero-fill the gap.
- A write that does not fit raises `NotEnoughSpaceError` and changes
  nothing. New piece files are removed.
- Every piece has a SHA-256 checksum. Reads check the checksum of the
  piece before returning data. `verify` and `verify_all` report missing
  locations, missing pieces, and corrupt pieces.
- An offline location raises `LocationOfflineError` with its path and
  the piece ID. It also counts as degraded in `capacity()`.
- A missing location folder is treated as offline. When the folder
  returns, reads work again.
- Crash cleanup on open removes `.tmp` files, orphan piece files, and
  clears `tx_log` rows. Interrupted writes keep the old file state.
- Metadata is one SQLite database at `<pool_dir>/.cpartition/pool.db`.

## What failed or was fixed during the work

- The first tests assumed the reserve applied to the pool once. The
  code keeps the reserve per location. The test was corrected to match
  the design.
- The first read path checked item length only, not the checksum, so a
  corrupted byte was returned. Reads now verify the whole piece
  checksum. This is slower but safe. A later version should add a
  verified-piece cache.
- `pytest` and `pip` are not installed in this environment. The tests
  were moved to the standard-library `unittest` runner. Run them with
  `python3 -m unittest discover -s tests -v`.

## Limits found

- No redundancy. If a location goes offline, its pieces are unreadable
  until it returns. This is expected for Stage 1.
- Single process only. There is no lock file to stop two engines from
  opening the same pool.
- Reads hash the full piece even for a small slice. Fine for small
  pieces, slow for large pieces under many small reads.
- The pool database lives in one folder (`pool_dir`). If that folder or
  disk is lost, the mapping is lost even when all piece data remains.
- Removing a location is refused while it holds pieces. A data move or
  evacuation tool is not built yet.
- Allocation is round-robin over remaining capacity. It does not measure
  speed or device type yet.
- Writing many pieces in one call counts pending bytes during allocation,
  but old pieces are freed only after commit. A write that replaces a
  large piece may hit capacity limits earlier than needed.

## What Stage 2 needs from the engine

- A stable call interface for the virtual filesystem layer: open by
  handle, read/write at byte offsets, stat by handle, directory
  enumeration, rename, unlink, and attributes with times.
- File locking and multi-process safety for a single pool.
- A way to report capacity and degraded state to the mount layer.
- A background check that notices a disconnected location without
  waiting for a read.
- Optional cache of verified pieces to keep sequential and random reads
  fast.

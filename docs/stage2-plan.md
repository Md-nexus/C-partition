# Stage 2 Plan --- Virtual Disk Prototype

Goal: mount the Stage 1 pool as a normal drive letter or folder.
Applications must use it like any other storage location.

## Starting point

Stage 1 gives a working Python engine with a path API and a small
inode-based API. This machine has no FUSE development headers, no
Python FUSE bindings, no `pip`, and no mount rights. So a real mount
cannot be built or tested here. Build the layer in two parts:

1. **Engine additions needed by a mount layer** (can be built and
   tested here). Done in this session, see below.
2. **A mount adapter** (needs a machine with FUSE or Windows + WinFsp).

## Engine additions completed

- Pool lock: one engine process per pool. A second open raises
  `PoolLockedError`. The lock is released on `close()`.
- Inode API for a filesystem adapter:
  - `lookup(parent_id, name)` returns an `Inode` or `None`.
  - `stat_id(inode_id)` returns an `Inode` with times.
  - `listdir_id(inode_id)` lists child names.
  - `open_inode(inode_id, mode)` returns a `FileHandle`.
  - `read_inode(inode_id, offset, size)` and
    `write_inode(inode_id, offset, data)` work at byte offsets.
  - `truncate(path, size)` and `truncate_inode(inode_id, size)`.
  - `unlink_inode(inode_id)` removes a file or an empty folder.
- File handle extras: `inode_id`, `stat()`, and `truncate(size)`.
- Optional verified piece cache: `CPartitionStore(..., cache_bytes=N)`.
  A cached piece stays readable when its location goes offline.
- Health helpers: `health()`, `degraded_files()`, and
  `poll_locations()` to report folder changes since the last call.

## Mount adapter options

### Linux (development and tests on this repo's platform)

Use FUSE 3 through a Python binding such as `fusepy` or `llfuse`, or a
small C shim. Map operations to the inode API:

| FUSE call | Engine call |
| --- | --- |
| `getattr` | `stat_id` |
| `readdir` | `listdir_id` |
| `lookup` | `lookup` |
| `create` / `open` | `open_inode` |
| `read` | `read_inode` or handle `read` after `seek` |
| `write` | `write_inode` or handle `write` |
| `truncate` / `ftruncate` | `truncate_inode` |
| `unlink` / `rmdir` | `unlink_inode` |
| `rename` | `rename` |
| `statfs` | `capacity()` |

Notes:
- Do not cache the file size in the kernel longer than needed; set
  attributes from `stat_id` and use direct I/O if stale sizes appear.
- In `readdir`, add `.` and `..` if the binding does not add them.
- Map engine errors: `NotFoundError` to `ENOENT`, `ExistsError` to
  `EEXIST`, `NotEnoughSpaceError` to `ENOSPC`, `LocationOfflineError`
  and `IntegrityError` to `EIO`, not-empty folder to `ENOTEMPTY`.
- If an offline location is hit on read, return `EIO` and show a user
  warning. Do not return zeros.

### Windows (first target in the concept)

WinFsp with a .NET or C adapter over the engine, or a Python WinFsp
binding. Same mapping as above. WinFsp provides mount manager
integration, a drive letter, and `statfs` for total and free space.
Drive letter choice stays with the user.

## Task list

### A. Engine preparation (done in this session)
- [x] Pool lock and `PoolLockedError`.
- [x] Inode-based API for lookup, listdir, open, read, write, truncate,
      unlink.
- [x] Optional verified piece cache.
- [x] Health and location polling helpers.
- [x] Tests for the above.

### B. Linux mount prototype (needs a machine with FUSE and mount rights)
- [ ] Choose the binding (`fusepy`, `llfuse`, or a C shim). Record the
      choice and why.
- [ ] Write `mount/fuse_mount.py` with the table above.
- [ ] Test with `ls`, `cp`, a large copy, `dd seek`, a text editor, and
      `md5sum` compare.
- [ ] Test seek on a large file and concurrent reads from two processes.
- [ ] Test offline location during read: expect `EIO` and a clear
      message.
- [ ] Check `df` shows honest capacity.

### C. Windows mount prototype (needs Windows + WinFsp + the engine port)
- [ ] Run the Stage 1 tests on Windows.
- [ ] Write the WinFsp adapter.
- [ ] Mount a drive letter and repeat the B tests with Explorer, a
      video player, and 7-Zip.
- [ ] Try a Steam library install as a stretch target. Record the extra
      temporary space it needs.

### D. Stage 2 report
- [ ] Write `docs/stage2-report.md`: what worked, what failed, speed
      numbers, and what Stage 3 should test.

## What this machine cannot check

- Mounting a drive or folder.
- Kernel filesystem call behaviour.
- Concurrent access from two processes on one pool (the engine lock
  currently allows only one engine, so a multi-process test needs a
  design for shared access first).

All engine code was checked with the unit tests on this machine.

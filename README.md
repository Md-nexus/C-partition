# C-Partition

C-Partition turns free space on several existing disks into one storage
pool. It keeps each disk's data and layout intact. See
`C-Partition_Concept.md` for the full concept.

Current status: **Stages 1 to 4 engine work done; Stage 3 workload
tests pass; Stage 5 engine part done (speed probe, fastest placement,
rebalance, maintenance worker, metadata restore)**. Several processes
can open one pool; pool-wide calls are serialized. There is no virtual
drive yet. The engine stores and reads files across folders on existing
disks.

## Stage 1: what works

- Add storage folders with an assigned capacity.
- One pool database in SQLite.
- Files and folders with normal paths such as `Videos/Film.mkv`.
- Read, write, seek, edit in place, append, rename, and delete.
- One file can span several locations.
- SHA-256 checksums, `verify`, and cleanup after a crash.
- Offline location detection and clear errors.

- One engine per pool (file lock).
- Inode-based API, `truncate`, optional piece cache, health and
  location polling helpers for a mount layer.
- Protection modes: capacity (1 copy) and mirror (2 copies on different
  locations), with `repair`, `repair_all`, `set_protection`, and
  repair on reconnect through `poll_locations(auto_repair=True)`.
- `evacuate_location` to move data off a location, and
  `backup_metadata` to copy the pool database to each online location.
- Failure-domain ids per location, so mirror copies prefer different
  physical disks. `recover_pool` restores from location backups when
  the pool folder is lost.
- `probe_location` (sequential and random 4 KiB speed),
  `set_allocation_policy("fastest" | "round_robin")`,
  `rebalance(prefer_fast=True)`, `detect_media_type`, and speed-aware
  reads of mirrored copies for measured placement.
- `MaintenanceWorker` for periodic repair, backup, rebalance, and speed
  probe, and `restore_metadata` to restore a backup database. A missing
  or damaged pool database auto-restores from the backup manifest on
  open.

Details: `docs/stage1-plan.md`, `docs/stage1-report.md`,
`docs/stage2-plan.md`, `docs/stage3-report.md`,
`docs/stage4-report.md`, `docs/stage5-report.md`,
`docs/maintenance.md`, and `docs/multiprocess.md`. Open items such as the mount layer, parity
mode, and failure-domain detection are listed in
`docs/outstanding.md`. The mount layer still needs a machine with FUSE
or WinFsp.

## Run the demo

Needs Python 3.10 or newer. No extra packages.

```bash
python3 demo_stage1.py
```

The demo writes a 3 MB file across two 2 MB locations, seeks in it,
reads it back, and verifies it.

## Run the tests

```bash
python3 -m unittest discover -s tests -v
```

## Old file splitter scripts

The repo still contains the first tool versions:

- `C-partition.py`
- `Version-1.0.0-alpha C-partition.py`
- `C-partition Android`

They split one file into chunks at a time. The engine does not use
them.

## License

Custom license. See `LICENSE`.

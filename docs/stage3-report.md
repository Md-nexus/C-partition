# Stage 3 Report --- Engine Workload Tests

Status: 6 of 6 workloads pass on this machine, with 24 of 24 tests green.
These tests call the engine directly. No mount layer exists yet, so
results through a real drive are not measured.

Machine: Linux, one local disk, Python 3.15.2. Both test locations are
folders on the same physical disk, so these numbers do not show the
effect of two separate disks.

## Results from the last run

| Workload | Result | Time |
| --- | --- | --- |
| 16 MiB file, 1 MiB pieces, two 10 MiB locations | equal SHA-256, verify ok | write 0.06 s (267 MiB/s), read 0.06 s (260 MiB/s) |
| 50 random 64 KiB patches on a 4 MiB file | equal SHA-256, verify ok, 72 pieces | 0.14 s |
| 500 random 4 KiB reads from a 16 MiB file, 8 MiB cache | all equal | 0.68 s |
| 300 small files in 10 folders | create, read, list, delete half | create 0.23 s, read 0.05 s, delete 0.03 s |
| 4 writer threads x 5 files + 1 reader thread | no errors, verify ok | 0.06 s |
| Fill 2 x 2 MiB to full, write more, free, write again | clear "not enough space" error, data intact | n/a |

## What changed for these tests

- The engine now uses a re-entrant thread lock around public calls.
- One SQLite connection is shared across threads
  (`check_same_thread=False`).
- The first fill-disk test had a too tight assertion on free space
  (596 KiB free was expected to be under 100 KiB). The test was fixed,
  not the engine.

## What the results do not show

- The speed of one real disk split by chunks. Both folders are on the
  same disk, so pieces hit the same drive head and cache.
- Stale kernel file sizes through a mount.
- Application behaviour (editors, players, Steam).

## Next checks

- Repeat these workloads through the Linux FUSE or Windows WinFsp
  mount when one is built.
- Repeat on two physical disks and compare read and write speeds.
- Measure read speed with the piece cache off, because reads hash the
  full piece each time (the 500-read test used an 8 MiB cache).

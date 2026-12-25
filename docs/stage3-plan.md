# Stage 3 Plan --- Workload Tests Without a Mount

Stage 3 in the concept tests real applications through the virtual
drive. The mount layer is outstanding (see `docs/outstanding.md`), so
this part tests the engine directly with workloads that those
applications will create:

- A large copy in and out of the pool.
- In-place edits, as an editor or a game updater makes.
- Repeated seeks while reading, as a media player makes.
- Many small files, as an archive extraction makes.
- Concurrent threads on separate files, as a mount service will do.
- A fill-to-full run, then a reported full disk error.

Each test checks correctness first, then records time and speed in the
test output. Speed numbers on this machine are not targets for other
machines; they are a baseline for the same test on the same disk.

## Workloads

1. **Large file:** 16 MiB, 1 MiB pieces, two locations. Write, read,
   compare SHA-256. Also report MB/s.
2. **In-place patch:** start with a 4 MiB file, apply 50 random
   64 KiB patches at random offsets, compare the whole file.
3. **Seek storm:** read 500 random 4 KiB blocks from a 16 MiB file and
   compare each block.
4. **Many small files:** create 300 files in 10 folders, list them all,
   read them back, delete half, check free capacity.
5. **Concurrent threads:** four threads write and read their own files
   in a loop, while one more thread reads a shared file. The pool must
   not crash or corrupt data.
6. **Full disk:** fill two 2 MiB locations, expect `NotEnoughSpaceError`
   when writing more, then delete and write again.

## Task list

- [x] Write `tests/test_workloads.py` with the six workloads.
- [x] Make the engine safe to call from several threads
      (`threading.RLock` on public calls, SQLite shared connection).
- [x] Run the workloads and record results in
      `docs/stage3-report.md` (6 of 6 pass).
- [ ] Run the same workloads through a real mount when one exists.
- [ ] Run the workloads on Windows with two physical disks.

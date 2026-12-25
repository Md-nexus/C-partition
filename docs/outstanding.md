# Outstanding Items

Open items that are not done yet. Move an item out of this list when a
check confirms it works.

## Blocked on hardware or OS access

1. **Linux FUSE mount adapter** (Stage 2, part B).
   Needs FUSE 3 development libraries, a Python FUSE binding or C shim,
   and mount rights. This machine has none of these. Plan:
   `docs/stage2-plan.md`.
2. **Windows WinFsp mount adapter and drive letter** (Stage 2, part C).
   Needs Windows and WinFsp. WinFsp is the first target in the concept.
3. **App tests through a real mount**: Explorer, video player, archive
   tool, Steam library install. Needs item 1 or 2 first.
4. **Real two-disk performance numbers.** All tests use folders on one
   local disk.

## Engine work not started

5. **Warning when mirror copies share one failure domain.** Placement
   prefers a different `device_id` when possible, but falls back silently
   when no other domain has space. No user warning or status flag shows
   this state.
6. **Parity and erasure-coded mode** (Stage 4). Only copy mode (1 or 2
   copies) exists. Recovery codes are not built.
7. **Service or app that runs maintenance.** `MaintenanceWorker` exists
   and is tested, but nothing starts it automatically. The mount service
   or app must call `start()` and `stop()`. There is no OS service.
8. **Fuller speed benchmark.** The probe is one small temp file with
   sequential and random 4 KiB tests. It does not test queue depth or
   a busy disk.
9. **SSD/HDD detection outside Linux.** Linux detection reads the
   kernel rotational flag. Windows and other systems report
   `unknown` unless set by hand.
10. **Speed-based read cache sizing.** Mirrored reads now try the
    faster location first. The memory piece cache does not change size
    or placement by speed.
11. **Windows multi-process lock test.** The retry loop with
    `msvcrt.locking` is not tested on Windows.
12. **Device-id detection on special setups.** Network shares, RAID
    layers, containers, and systems without `/sys/class/block` return
    `None` unless set by hand.

## Known limits

- Reads hash the full piece on every read when the cache is off.
- Mirror mode needs at least two online locations and uses twice the
  capacity.
- While one copy location is offline, writes that split an existing
  mirrored piece are refused. New mirrored files also need two online
  locations.
- A write that replaces a large piece can hit capacity limits early,
  because old pieces are freed after commit.
- Space for an interrupted write, or an extra copy from an interrupted
  evacuation, is cleaned only on the next open of the pool.
- The metadata backup is not encrypted or compressed.
- Pool-wide operations are serialized across processes. Two processes
  do not use the pool at the same time.

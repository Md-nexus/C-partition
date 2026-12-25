# Stage 5 --- Measured Placement and Rebalancing

Status: engine part done. 59 of 59 tests pass.

## What was built

- **Location speed probe** `probe_location(location_id, size_bytes=1 MiB)`:
  writes random data to a temp file in the location vault, reads it back,
  deletes the temp file, and stores MiB/s values (`write_mbps`,
  `read_mbps`) in the pool database. Values can also be set directly
  with `set_location_speed()`.
- **Placement policy** `set_allocation_policy("round_robin" | "fastest")`:
  - `round_robin`: the old default. Rotates over eligible locations.
  - `fastest`: picks the eligible location with the highest measured
    write speed. If no eligible location has a measured speed, it falls
    back to round-robin. If the fastest location is full, the next
    fastest is used.
  - Eligible means online, enough remaining assigned capacity, above
    reserve and host margin.
  - The policy is saved in the pool and restored on reopen.
- **Rebalance** `rebalance(max_moves=None)`: moves piece copies from
  fuller online locations to emptier ones. A move happens only when it
  brings the two sides closer (receiver used + piece length must stay
  below donor used - piece length). It checks each copy hash before the
  move, keeps copy counts for mirrored files, and never puts two copies
  of a piece on one location. Returns `{"moved": [...], "count": n}`.
- **Schema version 3**: adds `read_mbps` and `write_mbps` to locations.
  Migrations chain from v1 to v2 to v3. The v1 migration test now ends
  at version 3.

## Additions

- **Media type detection** `detect_media_type(path)` reads the Linux
  kernel rotational flag for the block device behind a folder. It
  returns `ssd`, `hdd`, or `unknown`. `add_location()` stores it
  automatically. `set_location_media_type()` can set it by hand.
  Windows and other systems return `unknown`.
- **Speed-aware rebalance** `rebalance(prefer_fast=True)` first moves
  copies from slower measured locations to the fastest online location
  with free capacity. That pass never moves data from a faster location
  to a slower one. After that it does the normal byte balance pass. If
  the fast location is full, moves stop there.
- **Schema version 4** adds `media_type` to locations. Migrations chain
  from version 1 through 4.
- Four new tests cover detection, stored media type, speed-aware moves,
  and the stop-at-full case.

## More additions

- **Random 4 KiB probe**: `probe_location()` also measures random 4 KiB
  reads and writes inside the temp file (`random_samples`, default 50)
  and stores `random_read_mbps` and `random_write_mbps`.
- **Speed-aware reads**: when a piece has copies on several locations
  (mirror mode), reads try the copy on the location with the highest
  measured read speed first. If that copy is corrupt or offline, the
  read falls back to the next copy. Unmeasured locations go last.
- **Schema version 5** adds the two random speed columns. Migrations
  chain from version 1 through 5, and backup validation accepts all
  five versions.
- Three new tests cover random probe values, copy order with fallback,
  and the new columns.

## Not proven yet

- The probe measures one small file on the same disk as the test. It is
  a rough number, not a full benchmark. It does not test queue depth or
  behaviour when another workload uses the disk.
- SSD and HDD detection works only where the Linux sysfs rotational
  flag is readable. Other systems show `unknown`.
- `fastest` affects new pieces only. Existing pieces move only when
  `rebalance(prefer_fast=True)` is called.
- The memory piece cache does not change size or placement by speed.
  Only the choice between mirrored copies uses read speed.

All of these are recorded in `docs/outstanding.md`.

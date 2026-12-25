# C-Partition --- Distributed Virtual Storage

**Working concept document**\
**Status:** Exploration / concept definition\
**Project:** C-Partition

## 1. The idea

C-Partition is a storage-pooling system that combines unused capacity
from multiple existing disks into a new **virtual disk** that the
operating system and applications can use like an ordinary storage
drive.

The user selects free space on two or more existing disks. C-Partition
creates a virtual storage volume from that capacity without requiring
the user to repartition, reformat, erase, or reorganise the existing
disks or their existing data.

Applications should not need to know that the virtual disk is backed by
several physical locations. They should be able to create, read, edit,
move, rename, and delete files through the virtual disk as they normally
would.

The system's storage engine sits between the operating system's file
requests and the physical storage locations. It decides how and where
data is stored, and how it is retrieved.

**The central promise:** make available free space across separate disks
behave like one usable storage destination, while keeping the original
disks and their existing contents intact.

## 2. The problem

A computer can have enough total free storage across its disks for a
task, but not enough free space on any one disk.

For example:

  Disk             Available free space
  -------------- ----------------------
  Disk A                          80 GB
  Disk B                          50 GB
  **Combined**               **130 GB**

Suppose a game requires 120 GB. Neither disk can accommodate it
independently, even though the computer has 130 GB free in total.

The goal is to let the user install the game onto a C-Partition virtual
disk. The game installer and operating system see one destination with
sufficient capacity. C-Partition distributes the underlying data across
the available physical locations and presents it as one coherent storage
volume.

The same principle should apply to large video files, archives, project
folders, and other data.

## 3. Core operating model

The proposed system has four main parts:

1.  **Physical storage locations** --- existing disks, partitions, or
    folders selected by the user as storage locations.
2.  **Storage engine** --- tracks capacity, performance, health,
    allocation, file metadata, and the physical locations of stored
    data.
3.  **Virtual disk** --- a logical drive presented to the operating
    system as a normal storage destination.
4.  **Applications** --- games, media players, editors, installers, and
    other software that use the virtual disk without needing special
    integration.

Conceptually:

``` text
                 Applications
        Steam | Media Player | Explorer
                       |
                       v
              C-Partition Virtual Disk
                  (e.g. P:\)
                       |
                       v
                C-Partition Engine
          /            |             \
         /             |              \
  Allocation       Metadata        Recovery /
  and placement    and mapping     protection
       |               |               |
       v               v               v
  Physical Disk A  Physical Disk B  Physical Disk C
  selected space   selected space   selected space
```

The virtual disk should expose ordinary filesystem behaviour.
C-Partition handles the translation from those logical file operations
to the actual storage locations.

## 4. Non-destructive use of existing disks

This is a foundational requirement, not an optional convenience.

C-Partition should use selected free space within existing volumes
without taking ownership of the entire physical disk or requiring the
user to rebuild their partition layout.

The intended behaviour is:

-   Existing files and folders remain untouched.
-   Existing partitions and partition tables remain untouched.
-   Existing filesystems remain in place.
-   The user chooses which folders or storage areas C-Partition may use.
-   C-Partition creates and manages its own clearly identified data area
    within those locations.
-   The user can continue using the rest of each disk normally.
-   Removing a location from the pool should be a managed operation, not
    a destructive formatting process.

The system must never treat a selected disk as entirely available just
because the user selected a folder on it. It must track the capacity
explicitly assigned to C-Partition and respect the host filesystem's
actual free space.

A practical first implementation may use dedicated C-Partition-managed
directories on existing NTFS volumes. The virtual disk would be backed
by data stored inside those directories. This is a design direction to
investigate, not a final implementation decision.

## 5. Intelligent storage allocation

C-Partition should not blindly alternate chunks between disks. It should
maintain a live understanding of its storage locations and make
allocation decisions based on available information.

Potential allocation inputs include:

-   Available capacity and reserved capacity.
-   File size and expected growth.
-   Read and write performance.
-   Whether a location is an SSD or HDD.
-   Current disk activity and workload.
-   Connection type and reliability.
-   User-defined preferences or priorities.
-   Whether a file needs high-throughput sequential access or frequent
    random access.

For example, a large file might be distributed across several locations
if no single location has enough capacity. Frequently accessed data
might be placed or cached on faster storage, while less frequently
accessed data could use slower or larger disks.

Allocation should be policy-driven and measurable. C-Partition should
not assume that an SSD is always faster in every situation or that a
disk's reported free space is all safely available.

## 6. Files must behave like normal files

The virtual disk is not merely a place to store split-file archives. It
should behave like a real storage destination.

Applications should be able to:

-   Create and save files.
-   Read files from beginning to end or seek to arbitrary positions.
-   Modify existing files.
-   Rename and move files and folders.
-   Delete files and reclaim their allocated space.
-   Create large folders containing many files.
-   Read and write concurrently where the filesystem permits it.

A file may be physically distributed across multiple locations while
still appearing as one file at one path.

For example, a video might appear as:

``` text
P:\Videos\Film.mkv
```

Internally, its data could be distributed across Disk A, Disk B, and
Disk C. A media player should still open and seek through the file
normally. It should not need to know where each portion is stored.

The same requirement applies to a game installed on the virtual disk.
Steam and the game should see an ordinary installation directory and
ordinary files, not a collection of C-Partition chunk files.

## 7. Performance and seamless playback

Distribution must not make ordinary use noticeably unreliable or
unnecessarily slow.

For large sequential reads, such as video playback, C-Partition should
retrieve data in the order and at the rate the application needs it. It
may use read-ahead and caching to reduce delays when data is spread
across multiple locations.

For games and applications, it must also handle random reads, small
files, concurrent access, and file updates. Simply joining chunks
together when an application opens a file is not sufficient:
applications may seek to different positions, read only part of a file,
or access many files at once.

Performance goals should be tested rather than assumed. Using several
disks does not automatically make a workload faster; the slowest
location, connection, allocation pattern, or software overhead may
become the bottleneck.

Important performance considerations:

-   Sequential and random read/write behaviour.
-   Read-ahead and caching.
-   Parallel access to independent physical locations.
-   Fragmentation and allocation strategy.
-   Latency when a file spans slower devices.
-   Background balancing and migration.
-   Avoiding heavy background work during active workloads.

The system should preserve correct file behaviour first. Performance
optimisation comes after correctness and recovery are dependable.

## 8. Failure handling and data protection

A virtual disk backed by several physical locations introduces a major
risk: a physical disk can disconnect, fail, or become temporarily
unavailable.

C-Partition must detect this and respond safely. It must not silently
return incomplete data, overwrite good data, or mark a partially
accessible file as healthy.

However, there is an important distinction:

**Detecting a disconnected disk is not the same as being able to recover
the data that was on it.**

If a file has unique pieces on a disk that becomes unavailable, those
pieces cannot be read until that disk returns unless C-Partition has
stored additional recoverable information elsewhere.

Therefore, failure protection must be an explicit storage policy.
Possible modes to investigate:

### A. Capacity-first mode

-   Uses available capacity efficiently.
-   Does not promise that data remains accessible if a backing disk
    disappears.
-   Detects missing locations and protects against unsafe writes.
-   Marks affected files or areas as degraded until the location
    returns.

This mode maximises usable capacity but has limited fault tolerance.

### B. Redundant mode

-   Stores additional copies of selected data on different physical
    locations.
-   Can keep data available after a supported number of disk failures or
    disconnections.
-   Uses additional capacity for protection.
-   Must avoid placing all copies on the same physical failure domain.

This mode trades usable capacity for availability and resilience.

### C. Recovery-coded mode

-   Investigates parity or erasure coding so data can be reconstructed
    when a supported amount of stored information is missing.
-   May use capacity more efficiently than full duplication for some
    configurations.
-   Is more complex to implement and can add CPU, write, and recovery
    overhead.

This should be treated as a later research direction, not an assumed
early feature.

### Required safety behaviour

Regardless of the selected protection mode, C-Partition should:

-   Detect unavailable storage locations.
-   Preserve metadata describing where data belongs.
-   Avoid destructive automatic repair when the correct source data is
    unavailable.
-   Clearly show whether the virtual disk is healthy, degraded,
    read-only, or unavailable.
-   Prevent unsafe writes when they could make recovery harder.
-   Resume normal operation safely when a disconnected location returns.
-   Verify stored data using checksums or equivalent integrity checks.
-   Support recovery procedures and clear user warnings.

C-Partition must state honestly what each protection mode can and cannot
survive. It must not promise that a file will remain usable after any
disk disconnects unless the required redundancy exists.

## 9. Metadata and integrity

The storage engine needs reliable metadata to map each virtual file and
logical data range to its physical storage location.

Metadata may need to record:

-   Virtual file and directory identities.
-   File sizes and logical ranges.
-   Physical location and stored-data identifiers.
-   Allocation and protection policy.
-   Checksums or integrity information.
-   Version or transaction state for interrupted operations.
-   Health and availability of each backing location.

Metadata is critical. If the data remains on disk but its mapping
information is lost or corrupted, C-Partition may be unable to
reconstruct the virtual filesystem correctly.

The design should therefore include durable metadata storage,
transactional updates, backups, and a recovery strategy. Metadata should
not exist only in volatile memory or in a single fragile registry file.

## 10. User experience

The intended experience should be simple:

1.  The user opens C-Partition.
2.  They select existing disks or folders and specify how much free
    space C-Partition may use from each.
3.  C-Partition checks capacity, filesystem compatibility, permissions,
    and storage health.
4.  The user chooses an allocation and protection policy.
5.  C-Partition creates and mounts a virtual disk, such as `P:`.
6.  The user uses `P:` like an ordinary drive.
7.  C-Partition manages physical placement, monitoring, and recovery
    behind the scenes.

The interface should make the distinction between total capacity,
currently available capacity, protected capacity, and degraded capacity
clear.

The user should be able to see which physical locations back the virtual
disk, how much space is used on each, and whether any location needs
attention.

## 11. Technical direction to investigate

The first target is Windows.

A likely route is to build the storage engine separately from the
virtual filesystem layer, then investigate an existing user-mode
filesystem framework such as **WinFsp** or **Dokany** to expose the
virtual drive.

The project should avoid starting with a custom kernel filesystem
driver. A user-mode framework may provide a more manageable way to
prototype the required filesystem operations.

The storage engine and virtual filesystem will need a carefully defined
interface. The virtual filesystem receives logical operations; the
storage engine handles mapping, allocation, reads, writes, integrity,
and recovery.

This is a technical direction to validate through prototypes, not a
final architecture commitment.

## 12. Suggested development stages

### Stage 1 --- Storage engine prototype

Build and test the core storage logic without presenting a virtual drive
yet.

-   Register multiple user-selected storage locations.
-   Track assigned capacity and real free space.
-   Allocate data based on capacity and simple policies.
-   Store metadata in a proper database.
-   Support files larger than any one backing location through
    distributed storage.
-   Read, write, seek, update, rename, and delete data correctly.
-   Add checksums and interrupted-operation recovery.
-   Simulate a location becoming unavailable.

### Stage 2 --- Virtual disk prototype

-   Connect the engine to a Windows user-mode filesystem framework.
-   Mount a virtual drive with a normal drive letter.
-   Implement the required filesystem operations.
-   Test with ordinary files, folders, editors, media players, and file
    managers.
-   Ensure applications do not need C-Partition-specific integration.

### Stage 3 --- Compatibility and workload testing

Test real applications and demanding workloads:

-   Copying large files to and from the virtual disk.
-   Editing files in place.
-   Playing large videos and seeking repeatedly.
-   Extracting large archives.
-   Installing and launching games through Steam.
-   Updating and verifying installed game files.
-   Handling concurrent reads and writes.
-   Disconnecting and reconnecting a backing disk during controlled
    tests.

The Steam example is a useful target, but an installation that
advertises a 120 GB size may require extra temporary space for
downloads, unpacking, updates, or staging. C-Partition must correctly
report usable capacity and handle these real-world space requirements.

### Stage 4 --- Resilience

-   Add explicit protection modes.
-   Implement safe degraded operation.
-   Add data verification and repair workflows.
-   Test disk disconnection, reconnection, and permanent failure.
-   Document exactly what each protection mode can recover from.

### Stage 5 --- Intelligent optimisation

-   Improve allocation using measured device performance.
-   Add SSD/HDD-aware placement and caching.
-   Add balancing and migration.
-   Add user-configurable policies.
-   Monitor performance and health without disrupting active workloads.

## 13. Design principles

The following principles should guide future decisions:

1.  **Non-destructive by default.** Existing disks, partitions,
    filesystems, and user data must remain intact.
2.  **Transparent to applications.** The virtual disk should behave like
    a normal drive.
3.  **Correctness before speed.** File integrity and predictable
    filesystem behaviour take priority over performance tricks.
4.  **Explicit resilience.** The system must communicate the protection
    it actually provides.
5.  **No silent data loss.** Missing or damaged data must be detected
    and reported.
6.  **Capacity must be honest.** Advertised usable space must account
    for protection overhead, metadata, reservations, and filesystem
    constraints.
7.  **Storage locations remain independently understandable.** Where
    practical, C-Partition-managed data should be identifiable and
    recoverable without requiring the entire original setup to be
    reformatted.
8.  **Incremental development.** Prove the storage engine before
    attempting the full virtual disk and advanced resilience features.

## 14. What C-Partition is --- and is not

C-Partition is intended to become a **non-destructive, intelligent
virtual storage pool** backed by free space on existing disks.

It is more than a file splitter because the user should not have to
manually split, reconstruct, or launch files through special scripts.

It is not simply a conventional RAID setup. The central idea is to use
selected free space inside existing storage locations while preserving
their current contents and normal use.

It is not automatically fault-tolerant merely because data is spread
across several disks. Resilience requires deliberate redundancy or
another recovery mechanism.

It is not intended to make every workload faster by combining disks. Its
primary goal is to make fragmented free capacity usable as one logical
storage destination, then optimise placement and performance where
possible.

## 15. Open questions

These questions should remain open until prototypes and research provide
evidence:

-   Should the first version support only Windows, or should
    cross-platform support influence the architecture from the
    beginning?
-   Which backing locations should be supported first: folders on NTFS
    volumes, whole volumes, removable drives, network locations, or some
    combination?
-   What should happen when a backing disk is disconnected: pause,
    continue in degraded mode, switch to read-only, or apply different
    behaviour depending on the protection policy?
-   Which resilience model should be implemented first: duplication,
    parity, or another approach?
-   How should the system handle a file that is larger than the
    remaining unprotected capacity?
-   How should C-Partition behave when an application requests more
    space than is actually available?
-   Should users be able to prioritise specific files or folders for
    faster storage or stronger protection?
-   How much performance overhead is acceptable for the convenience of a
    virtual disk?

## 16. Initial definition of success

A convincing early demonstration would be:

-   Two existing disks contain unrelated user data and are not
    reformatted or repartitioned.
-   The user assigns selected free space from both disks to C-Partition.
-   C-Partition mounts a virtual drive.
-   The combined available capacity is visible as one logical
    destination.
-   A file larger than the free space on either individual backing
    location can be written to the virtual drive.
-   The file can be read, sought through, modified, and verified as one
    normal file.
-   A controlled disconnection is detected and handled according to the
    selected protection policy.
-   Reconnecting the location allows safe recovery or return to normal
    operation.

The longer-term demonstration is installing and running a large game, or
smoothly playing a large video, from the virtual disk without the
application needing to know that the underlying data is distributed.

------------------------------------------------------------------------

**Working summary:** C-Partition aims to turn unused capacity scattered
across existing disks into a single, application-compatible virtual
drive. It should preserve the user's existing disk layouts and data,
intelligently distribute and retrieve files, and provide clearly defined
protection against storage-location failures.

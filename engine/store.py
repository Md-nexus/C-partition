import functools
import json
import os
import shutil
import sqlite3
import threading
import time
import uuid
from collections import OrderedDict

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

try:
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None

from . import db, integrity, media
from .allocator import choose_location
from .models import (
    CPartitionError,
    ExistsError,
    Inode,
    IntegrityError,
    Location,
    LocationOfflineError,
    MissingPieceError,
    NotEnoughSpaceError,
    NotFoundError,
    PoolLockedError,
)

DEFAULT_PIECE_SIZE = 8 * 1024 * 1024
MIN_FREE_BYTES = 16 * 1024 * 1024  # keep this much host free space untouched
FORMAT_VERSION = 1
VALID_MODES = {"rb", "wb", "r+b", "ab"}


def _locked(method):
    """Serialize public engine and handle calls on one pool."""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        store = getattr(self, "_store", self)
        with store._lock:
            store._enter_process_lock()
            try:
                return method(self, *args, **kwargs)
            finally:
                store._leave_process_lock()

    return wrapper


class CPartitionStore:
    """Storage engine for one C-Partition pool.

    pool_dir is a dedicated folder that holds pool metadata in
    pool_dir/.cpartition/pool.db.
    """

    def __init__(
        self,
        pool_dir,
        piece_size=DEFAULT_PIECE_SIZE,
        reserve_bytes=0,
        cache_bytes=0,
        default_copies=1,
    ):
        if default_copies not in (1, 2):
            raise CPartitionError("default_copies must be 1 (capacity mode) or 2 (mirror mode)")
        self._default_copies_arg = int(default_copies)
        self.pool_dir = os.path.abspath(pool_dir)
        self.meta_dir = os.path.join(self.pool_dir, ".cpartition")
        os.makedirs(self.meta_dir, exist_ok=True)
        self.db_path = os.path.join(self.meta_dir, "pool.db")
        self.auto_restored_from = None
        state, reason = self._db_file_state(self.db_path)
        if state != "ok":
            self._recover_or_fail(state, reason)
        self._lock = threading.RLock()
        self._op_handle = open(os.path.join(self.meta_dir, "pool.op.lock"), "a+")
        self._op_depth = 0
        self._closed = False
        self._enter_process_lock()
        self.conn = db.connect(self.db_path)
        db.init_schema(self.conn)
        self.cache_bytes = int(cache_bytes)
        self._cache = OrderedDict()
        self._cache_size = 0

        row = self.conn.execute("SELECT value FROM meta WHERE key = 'piece_size'").fetchone()
        if row is None:
            self.piece_size = int(piece_size)
            self.reserve_bytes = int(reserve_bytes)
            self.default_copies = self._default_copies_arg
            with db.transaction(self.conn):
                self.conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('piece_size', ?)",
                    (str(self.piece_size),),
                )
                self.conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('reserve_bytes', ?)",
                    (str(self.reserve_bytes),),
                )
                self.conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('default_copies', ?)",
                    (str(self.default_copies),),
                )
                self.conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('allocation_policy', 'round_robin')"
                )
            self.allocation_policy = "round_robin"
        else:
            self.piece_size = int(row["value"])
            r = self.conn.execute(
                "SELECT value FROM meta WHERE key = 'reserve_bytes'"
            ).fetchone()
            self.reserve_bytes = int(r["value"]) if r else 0
            r = self.conn.execute(
                "SELECT value FROM meta WHERE key = 'default_copies'"
            ).fetchone()
            self.default_copies = int(r["value"]) if r else 1
            r = self.conn.execute(
                "SELECT value FROM meta WHERE key = 'allocation_policy'"
            ).fetchone()
            self.allocation_policy = r["value"] if r else "round_robin"

        self._rr_index = 0
        self.last_repair = None
        self._cleanup_on_open()
        self._known_online = {
            r["id"]: self._location_is_online(r)
            for r in self.conn.execute("SELECT * FROM locations ORDER BY id").fetchall()
        }
        self._leave_process_lock()

    def _enter_process_lock(self):
        """Take the pool-wide cross-process lock once per outer call."""
        if self._op_depth == 0 and not self._closed and self._op_handle is not None:
            try:
                if fcntl is not None:
                    fcntl.flock(self._op_handle.fileno(), fcntl.LOCK_EX)
                elif msvcrt is not None:
                    while True:
                        try:
                            self._op_handle.seek(0)
                            msvcrt.locking(self._op_handle.fileno(), msvcrt.LK_NBLCK, 1)
                            break
                        except OSError:
                            time.sleep(0.01)
            except OSError:
                pass  # Keep the in-process lock if OS file locking fails.
        self._op_depth += 1

    def _leave_process_lock(self):
        self._op_depth = max(0, self._op_depth - 1)
        if self._op_depth == 0 and self._op_handle is not None:
            try:
                if fcntl is not None:
                    fcntl.flock(self._op_handle.fileno(), fcntl.LOCK_UN)
                elif msvcrt is not None:
                    self._op_handle.seek(0)
                    msvcrt.locking(self._op_handle.fileno(), msvcrt.LK_UNLCK, 1)
            except (OSError, ValueError):
                pass
            if self._closed:
                try:
                    self._op_handle.close()
                except OSError:
                    pass
                self._op_handle = None

    @_locked
    def close(self):
        if self._closed:
            return
        self._closed = True
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ---------------------------------------------------------------
    # Helpers
    # ---------------------------------------------------------------

    @staticmethod
    def _split(path):
        if not isinstance(path, (str, os.PathLike)):
            raise CPartitionError(f"Path must be a string: {path!r}")
        p = os.fspath(path).replace("\\", "/").strip("/")
        if p == "":
            return []
        parts = p.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise CPartitionError(f"Invalid virtual path: {path!r}")
        return parts

    def _child(self, parent_id, name):
        return self.conn.execute(
            "SELECT * FROM inodes WHERE parent_id = ? AND name = ?", (parent_id, name)
        ).fetchone()

    def _resolve(self, path):
        parts = self._split(path)
        cur = self.conn.execute("SELECT * FROM inodes WHERE id = 1").fetchone()
        for part in parts:
            nxt = self._child(cur["id"], part)
            if nxt is None:
                return None
            cur = nxt
        return cur

    def _require(self, path):
        row = self._resolve(path)
        if row is None:
            raise NotFoundError(f"No such path: {path!r}")
        return row

    def _require_dir(self, path):
        row = self._require(path)
        if row["kind"] != "dir":
            raise CPartitionError(f"Not a directory: {path!r}")
        return row

    def _parent_and_name(self, path, leaf_must_be=None):
        parts = self._split(path)
        if not parts:
            raise CPartitionError("The pool root cannot be used as a file target")
        parent_path = "/".join(parts[:-1])
        parent = self.conn.execute("SELECT * FROM inodes WHERE id = 1").fetchone()
        if parent_path:
            parent = self._require_dir(parent_path)
        return parent, parts[-1]

    @staticmethod
    def _to_inode(row):
        return Inode(
            id=row["id"],
            parent_id=row["parent_id"],
            name=row["name"],
            kind=row["kind"],
            size=row["size"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            copies=row["copies"] if "copies" in row.keys() else 1,
        )

    def _piece_copy_ids(self, piece_id):
        return [
            r["location_id"]
            for r in self.conn.execute(
                "SELECT location_id FROM piece_copies WHERE piece_id = ? ORDER BY location_id",
                (piece_id,),
            ).fetchall()
        ]

    def _copy_paths(self, piece_id):
        paths = []
        for loc_id in self._piece_copy_ids(piece_id):
            loc = self._get_location(loc_id)
            if loc is not None:
                paths.append(self._piece_path(loc, piece_id))
        return paths

    def _get_location(self, location_id):
        return self.conn.execute(
            "SELECT * FROM locations WHERE id = ?", (location_id,)
        ).fetchone()

    @staticmethod
    def _location_is_online(loc):
        if loc["status"] != "online":
            return False
        return os.path.isdir(loc["path"])

    @staticmethod
    def _vault_path(loc):
        return os.path.join(loc["path"], ".cpartition", "vault")

    def _piece_path(self, loc, piece_id):
        return os.path.join(self._vault_path(loc), piece_id)

    def _require_location_online(self, loc, piece_id=None):
        if not self._location_is_online(loc):
            reason = "marked offline" if loc["status"] != "online" else "folder is missing"
            raise LocationOfflineError(loc["id"], loc["path"], piece_id, reason)

    def _write_piece_file(self, loc, piece_id, data):
        vault = self._vault_path(loc)
        os.makedirs(vault, exist_ok=True)
        final = os.path.join(vault, piece_id)
        tmp = os.path.join(vault, f"{piece_id}.tmp")
        try:
            with open(tmp, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, final)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        return final

    def _cache_get(self, piece_id):
        if self.cache_bytes <= 0:
            return None
        data = self._cache.get(piece_id)
        if data is not None:
            self._cache.move_to_end(piece_id)
        return data

    def _cache_put(self, piece_id, data):
        if self.cache_bytes <= 0 or len(data) > self.cache_bytes:
            return
        if piece_id in self._cache:
            return
        while self._cache_size + len(data) > self.cache_bytes and self._cache:
            _, old = self._cache.popitem(last=False)
            self._cache_size -= len(old)
        self._cache[piece_id] = data
        self._cache_size += len(data)

    def _ordered_copy_ids(self, piece_id):
        """Copy locations for a piece, fastest measured read first.

        Ties keep the stable location order.
        """
        copy_ids = self._piece_copy_ids(piece_id)

        def rank(loc_id):
            loc = self._get_location(loc_id)
            if loc is None or loc["read_mbps"] is None:
                return -1.0
            return float(loc["read_mbps"])

        return sorted(copy_ids, key=rank, reverse=True)

    def _read_piece_bytes(self, piece, check_hash=True):
        cached = self._cache_get(piece["id"])
        if cached is not None:
            return cached
        errors = []
        for loc_id in self._ordered_copy_ids(piece["id"]):
            loc = self._get_location(loc_id)
            if loc is None:
                continue
            try:
                self._require_location_online(loc, piece["id"])
                path = self._piece_path(loc, piece["id"])
                try:
                    with open(path, "rb") as f:
                        data = f.read()
                except FileNotFoundError:
                    raise MissingPieceError(
                        f"Piece {piece['id']} is missing from location {loc['path']!r}"
                    )
                if len(data) != piece["length"]:
                    raise IntegrityError(
                        f"Piece {piece['id']} has length {len(data)}, expected {piece['length']}"
                    )
                if check_hash and integrity.sha256_bytes(data) != piece["sha256"]:
                    raise IntegrityError(f"Piece {piece['id']} checksum does not match")
            except (LocationOfflineError, MissingPieceError, IntegrityError) as exc:
                errors.append(exc)
                continue
            self._cache_put(piece["id"], data)
            return data
        if errors:
            raise errors[0]
        raise MissingPieceError(f"Piece {piece['id']} has no readable copy")

    def _make_piece(self, data, offset, copies, pending, written_paths):
        """Write a new logical piece and all its copies. Returns a row tuple.

        For extra copies, locations on a different physical device are
        preferred when device ids are known. If none is free, the pool
        falls back to any other location.
        """
        pid = uuid.uuid4().hex
        sha = integrity.sha256_bytes(data)
        loc_ids = []
        chosen_locs = []
        for i in range(copies):
            avoid = (
                {l["device_id"] for l in chosen_locs if l["device_id"]}
                if i > 0
                else None
            )
            loc = self._allocate(
                len(data), pending, exclude=set(loc_ids), avoid_domains=avoid
            )
            written_paths.append(self._write_piece_file(loc, pid, data))
            loc_ids.append(loc["id"])
            chosen_locs.append(loc)
        return (pid, offset, len(data), loc_ids, sha, copies)

    def _derive_piece(self, old_piece, data, offset, written_paths):
        """Keep a head or tail of an existing piece on its copy locations."""
        pid = uuid.uuid4().hex
        sha = integrity.sha256_bytes(data)
        loc_ids = self._piece_copy_ids(old_piece["id"])
        if not loc_ids:
            raise CPartitionError(f"Piece {old_piece['id']} has no copy records")
        for loc_id in loc_ids:
            loc = self._get_location(loc_id)
            if loc is None:
                raise CPartitionError(f"Unknown location for piece {old_piece['id']}")
            self._require_location_online(loc, old_piece["id"])
            written_paths.append(self._write_piece_file(loc, pid, data))
        return (pid, offset, len(data), loc_ids, sha, old_piece["copies_expected"])

    def _candidates(self):
        rows = self.conn.execute("SELECT * FROM locations ORDER BY id").fetchall()
        used = {
            r["location_id"]: r["used"]
            for r in self.conn.execute(
                "SELECT pc.location_id, COALESCE(SUM(p.length), 0) AS used "
                "FROM piece_copies pc JOIN pieces p ON p.id = pc.piece_id "
                "GROUP BY pc.location_id"
            ).fetchall()
        }
        out = []
        for loc in rows:
            online = self._location_is_online(loc)
            if online:
                cap_left = loc["capacity_bytes"] - used.get(loc["id"], 0) - self.reserve_bytes
                try:
                    disk_free = shutil.disk_usage(loc["path"]).free
                except OSError:
                    online = False
                    disk_free = 0
                disk_left = disk_free - MIN_FREE_BYTES - self.reserve_bytes
                remaining = max(0, min(cap_left, disk_left))
            else:
                remaining = 0
            out.append(
                {
                    "id": loc["id"],
                    "path": loc["path"],
                    "online": online,
                    "capacity_bytes": loc["capacity_bytes"],
                    "used_bytes": used.get(loc["id"], 0),
                    "remaining_bytes": remaining,
                    "read_mbps": loc["read_mbps"],
                    "write_mbps": loc["write_mbps"],
                    "random_read_mbps": loc["random_read_mbps"],
                    "random_write_mbps": loc["random_write_mbps"],
                    "media_type": loc["media_type"],
                    "device_id": loc["device_id"],
                }
            )
        return out

    def _allocate(self, length, pending, exclude=None, avoid_domains=None):
        cands = self._candidates()
        base = []
        for c in cands:
            c = dict(c)
            if exclude and c["id"] in exclude:
                c["online"] = False
            c["remaining_bytes"] = max(0, c["remaining_bytes"] - pending.get(c["id"], 0))
            base.append(c)
        index_by_id = {c["id"]: i for i, c in enumerate(base)}

        def pick(pool):
            _, loc_id = choose_location(
                pool, self._rr_index, length, policy=self.allocation_policy
            )
            self._rr_index = (index_by_id[loc_id] + 1) % len(base)
            return loc_id

        loc_id = None
        if avoid_domains:
            preferred = [
                dict(
                    c,
                    online=(c["online"] and c.get("device_id") not in avoid_domains),
                )
                for c in base
            ]
            try:
                loc_id = pick(preferred)
            except NotEnoughSpaceError:
                loc_id = None
        if loc_id is None:
            loc_id = pick(base)
        pending[loc_id] = pending.get(loc_id, 0) + length
        return self._get_location(loc_id)

    # ---------------------------------------------------------------
    # Locations and capacity
    # ---------------------------------------------------------------

    @_locked
    def add_location(self, path, capacity_bytes):
        if not isinstance(capacity_bytes, int) or capacity_bytes <= 0:
            raise CPartitionError("capacity_bytes must be a positive integer")
        abs_path = os.path.abspath(os.path.expanduser(os.fspath(path)))
        if not os.path.isdir(abs_path):
            raise CPartitionError(f"Location path is not an existing folder: {abs_path!r}")
        real = os.path.realpath(abs_path)
        for row in self.conn.execute("SELECT path FROM locations").fetchall():
            if os.path.realpath(row["path"]) == real:
                raise ExistsError(f"Location is already registered: {abs_path!r}")
        if not os.access(abs_path, os.W_OK):
            raise CPartitionError(f"Location folder is not writable: {abs_path!r}")

        meta_dir = os.path.join(abs_path, ".cpartition")
        vault = os.path.join(meta_dir, "vault")
        os.makedirs(vault, exist_ok=True)

        loc_id = uuid.uuid4().hex
        with open(os.path.join(meta_dir, "location.json"), "w", encoding="utf-8") as f:
            json.dump(
                {"format_version": FORMAT_VERSION, "location_id": loc_id, "kind": "vault"},
                f,
                indent=2,
            )
        ts = db.now()
        detected = media.detect_media_type(abs_path)
        device_id = media.detect_device_id(abs_path)
        with db.transaction(self.conn):
            self.conn.execute(
                "INSERT INTO locations "
                "(id, path, status, capacity_bytes, media_type, device_id, created_at) "
                "VALUES (?, ?, 'online', ?, ?, ?, ?)",
                (loc_id, abs_path, capacity_bytes, detected, device_id, ts),
            )
        self._known_online[loc_id] = True
        return Location(
            id=loc_id,
            path=abs_path,
            status="online",
            capacity_bytes=capacity_bytes,
            created_at=ts,
            media_type=detected,
            device_id=device_id,
        )

    @_locked
    def list_locations(self):
        # Reuse speed columns in the public dicts below.
        used = {
            r["location_id"]: r["used"]
            for r in self.conn.execute(
                "SELECT pc.location_id, COALESCE(SUM(p.length), 0) AS used "
                "FROM piece_copies pc JOIN pieces p ON p.id = pc.piece_id "
                "GROUP BY pc.location_id"
            ).fetchall()
        }
        out = []
        for c in self._candidates():
            out.append(
                {
                    "id": c["id"],
                    "path": c["path"],
                    "status": "online" if c["online"] else "offline",
                    "capacity_bytes": c["capacity_bytes"],
                    "used_bytes": used.get(c["id"], 0),
                    "remaining_bytes": c["remaining_bytes"],
                    "read_mbps": c["read_mbps"],
                    "write_mbps": c["write_mbps"],
                    "random_read_mbps": c["random_read_mbps"],
                    "random_write_mbps": c["random_write_mbps"],
                    "media_type": c["media_type"],
                    "device_id": c["device_id"],
                }
            )
        return out

    @_locked
    def set_location_failure_domain(self, location_id, device_id):
        """Set the physical failure-domain id for a location, or None."""
        loc = self._get_location(location_id)
        if loc is None:
            raise NotFoundError(f"Unknown location: {location_id!r}")
        if device_id is not None and not isinstance(device_id, str):
            raise CPartitionError("device_id must be a string or None")
        with db.transaction(self.conn):
            self.conn.execute(
                "UPDATE locations SET device_id = ? WHERE id = ?",
                (device_id, location_id),
            )

    @_locked
    def set_location_media_type(self, location_id, media_type):
        """Set the media type for a location: ssd, hdd, or unknown."""
        if media_type not in ("ssd", "hdd", "unknown", None):
            raise CPartitionError("media_type must be 'ssd', 'hdd', 'unknown', or None")
        loc = self._get_location(location_id)
        if loc is None:
            raise NotFoundError(f"Unknown location: {location_id!r}")
        with db.transaction(self.conn):
            self.conn.execute(
                "UPDATE locations SET media_type = ? WHERE id = ?",
                (media_type, location_id),
            )

    @_locked
    def remove_location(self, location_id):
        loc = self._get_location(location_id)
        if loc is None:
            raise NotFoundError(f"Unknown location: {location_id!r}")
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM piece_copies WHERE location_id = ?", (location_id,)
        ).fetchone()["n"]
        if count:
            raise CPartitionError(
                f"Location {loc['path']!r} still holds {count} stored pieces; "
                "delete their files first"
            )
        with db.transaction(self.conn):
            self.conn.execute("DELETE FROM locations WHERE id = ?", (location_id,))
        self._known_online.pop(location_id, None)
        # Files are left on disk on purpose. Removal is not a format.

    @_locked
    def set_location_online(self, location_id, online):
        loc = self._get_location(location_id)
        if loc is None:
            raise NotFoundError(f"Unknown location: {location_id!r}")
        if online and not os.path.isdir(loc["path"]):
            raise CPartitionError(f"Location folder is missing: {loc['path']!r}")
        with db.transaction(self.conn):
            self.conn.execute(
                "UPDATE locations SET status = ? WHERE id = ?",
                ("online" if online else "offline", location_id),
            )
        return self.list_locations()

    @_locked
    def set_allocation_policy(self, policy):
        """Set the placement policy for new pieces: round_robin or fastest."""
        if policy not in ("round_robin", "fastest"):
            raise CPartitionError("policy must be 'round_robin' or 'fastest'")
        with db.transaction(self.conn):
            self.conn.execute(
                "UPDATE meta SET value = ? WHERE key = 'allocation_policy'", (policy,)
            )
        self.allocation_policy = policy

    @_locked
    def set_location_speed(
        self,
        location_id,
        read_mbps=None,
        write_mbps=None,
        random_read_mbps=None,
        random_write_mbps=None,
    ):
        """Store measured speed for a location in MiB per second."""
        loc = self._get_location(location_id)
        if loc is None:
            raise NotFoundError(f"Unknown location: {location_id!r}")
        for value in (read_mbps, write_mbps, random_read_mbps, random_write_mbps):
            if value is not None and (not isinstance(value, (int, float)) or value < 0):
                raise CPartitionError("speed values must be non-negative numbers")
        with db.transaction(self.conn):
            self.conn.execute(
                "UPDATE locations SET read_mbps = COALESCE(?, read_mbps), "
                "write_mbps = COALESCE(?, write_mbps), "
                "random_read_mbps = COALESCE(?, random_read_mbps), "
                "random_write_mbps = COALESCE(?, random_write_mbps) WHERE id = ?",
                (read_mbps, write_mbps, random_read_mbps, random_write_mbps, location_id),
            )

    @_locked
    def probe_location(self, location_id, size_bytes=1024 * 1024, random_samples=50):
        """Measure sequential and random 4 KiB speed with a temp file.

        Writes random data to a hidden temp file in the vault, reads it
        back, then runs random_samples random 4 KiB reads and writes
        inside it. The temp file is deleted at the end. Results are
        stored with set_location_speed(). Returns write_mbps, read_mbps,
        random_read_mbps, and random_write_mbps.
        """
        if not isinstance(size_bytes, int) or size_bytes < 4096:
            raise CPartitionError("size_bytes must be at least 4096")
        loc = self._get_location(location_id)
        if loc is None:
            raise NotFoundError(f"Unknown location: {location_id!r}")
        self._require_location_online(loc)
        vault = self._vault_path(loc)
        os.makedirs(vault, exist_ok=True)
        tmp = os.path.join(vault, f".probe-{uuid.uuid4().hex}.tmp")
        block = os.urandom(min(size_bytes, 256 * 1024))
        start = time.perf_counter()
        try:
            with open(tmp, "wb") as f:
                written = 0
                while written < size_bytes:
                    n = min(len(block), size_bytes - written)
                    f.write(block[:n])
                    written += n
                f.flush()
                os.fsync(f.fileno())
            write_time = time.perf_counter() - start
            start = time.perf_counter()
            with open(tmp, "rb") as f:
                while f.read(1024 * 1024):
                    pass
            read_time = time.perf_counter() - start
            random_read_mbps, random_write_mbps = 0.0, 0.0
            if random_samples and random_samples > 0:
                max_off = (size_bytes // 4096) * 4096
                if max_off >= 4096:
                    import random as _random
                    rng = _random.Random(1234)
                    offsets = [rng.randrange(0, max_off, 4096) for _ in range(random_samples)]
                    rblock = os.urandom(4096)
                    start = time.perf_counter()
                    with open(tmp, "rb") as f:
                        for off in offsets:
                            f.seek(off)
                            f.read(4096)
                    t_rnd_read = time.perf_counter() - start
                    start = time.perf_counter()
                    with open(tmp, "r+b") as f:
                        for off in offsets:
                            f.seek(off)
                            f.write(rblock)
                        f.flush()
                        os.fsync(f.fileno())
                    t_rnd_write = time.perf_counter() - start
                    total_mib = (random_samples * 4096) / (1024 * 1024)
                    random_read_mbps = round(total_mib / max(t_rnd_read, 1e-9), 3)
                    random_write_mbps = round(total_mib / max(t_rnd_write, 1e-9), 3)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
        mib = size_bytes / (1024 * 1024)
        write_mbps = round(mib / max(write_time, 1e-9), 3)
        read_mbps = round(mib / max(read_time, 1e-9), 3)
        self.set_location_speed(
            location_id,
            read_mbps=read_mbps,
            write_mbps=write_mbps,
            random_read_mbps=random_read_mbps,
            random_write_mbps=random_write_mbps,
        )
        return {
            "write_mbps": write_mbps,
            "read_mbps": read_mbps,
            "random_read_mbps": random_read_mbps,
            "random_write_mbps": random_write_mbps,
        }

    @_locked
    def set_default_copies(self, copies):
        """Set the copy count for new files: 1 = capacity mode, 2 = mirror mode."""
        if copies not in (1, 2):
            raise CPartitionError("copies must be 1 (capacity mode) or 2 (mirror mode)")
        with db.transaction(self.conn):
            self.conn.execute(
                "UPDATE meta SET value = ? WHERE key = 'default_copies'", (str(copies),)
            )
        self.default_copies = copies

    @_locked
    def capacity(self):
        locs = self.list_locations()
        assigned = sum(l["capacity_bytes"] for l in locs)
        used = sum(l["used_bytes"] for l in locs)
        available = sum(l["remaining_bytes"] for l in locs)
        return {
            "assigned_bytes": assigned,
            "used_bytes": used,
            "available_bytes": available,
            "degraded": any(l["status"] != "online" for l in locs),
            "locations": locs,
        }

    # ---------------------------------------------------------------
    # Directory operations
    # ---------------------------------------------------------------

    @_locked
    def mkdir(self, path):
        parent, name = self._parent_and_name(path)
        if parent["kind"] != "dir":
            raise CPartitionError(f"Parent is not a directory: {path!r}")
        if self._child(parent["id"], name) is not None:
            raise ExistsError(f"Path already exists: {path!r}")
        ts = db.now()
        with db.transaction(self.conn):
            cur = self.conn.execute(
                "INSERT INTO inodes (parent_id, name, kind, size, created_at, updated_at) "
                "VALUES (?, ?, 'dir', 0, ?, ?)",
                (parent["id"], name, ts, ts),
            )
            new_id = cur.lastrowid
        return self.stat_id(new_id)

    @_locked
    def listdir(self, path):
        row = self._require_dir(path)
        rows = self.conn.execute(
            "SELECT name FROM inodes WHERE parent_id = ? ORDER BY name", (row["id"],)
        ).fetchall()
        return [r["name"] for r in rows]

    @_locked
    def stat_id(self, inode_id):
        row = self.conn.execute("SELECT * FROM inodes WHERE id = ?", (inode_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"Unknown inode: {inode_id}")
        return self._to_inode(row)

    @_locked
    def stat(self, path):
        return self._to_inode(self._require(path))

    # ---------------------------------------------------------------
    # File operations
    # ---------------------------------------------------------------

    @_locked
    def open(self, path, mode="rb"):
        if mode not in VALID_MODES:
            raise CPartitionError(f"Unsupported mode {mode!r}; use one of {sorted(VALID_MODES)}")
        parts = self._split(path)
        if not parts:
            raise CPartitionError("Cannot open the pool root as a file")
        parent, name = self._parent_and_name(path)
        if parent["kind"] != "dir":
            raise CPartitionError(f"Parent is not a directory: {path!r}")
        existing = self._child(parent["id"], name)

        if mode in ("rb", "r+b", "ab"):
            if existing is None:
                raise NotFoundError(f"No such file: {path!r}")
            if existing["kind"] != "file":
                raise CPartitionError(f"Not a file: {path!r}")
            inode_id = existing["id"]
        else:  # wb: create or truncate
            if existing is not None:
                if existing["kind"] != "file":
                    raise CPartitionError(f"Not a file: {path!r}")
                inode_id = existing["id"]
                self._truncate(inode_id)
            else:
                ts = db.now()
                with db.transaction(self.conn):
                    cur = self.conn.execute(
                        "INSERT INTO inodes (parent_id, name, kind, size, copies, created_at, updated_at) "
                        "VALUES (?, ?, 'file', 0, ?, ?, ?)",
                        (parent["id"], name, self.default_copies, ts, ts),
                    )
                    inode_id = cur.lastrowid
        return FileHandle(self, inode_id, path, mode)

    def _truncate(self, inode_id):
        pieces = self.conn.execute(
            "SELECT * FROM pieces WHERE inode_id = ?", (inode_id,)
        ).fetchall()
        with db.transaction(self.conn):
            self.conn.execute("DELETE FROM pieces WHERE inode_id = ?", (inode_id,))
            self.conn.execute(
                "UPDATE inodes SET size = 0, updated_at = ? WHERE id = ?",
                (db.now(), inode_id),
            )
        for p in pieces:
            for path in self._copy_paths(p["id"]):
                try:
                    os.remove(path)
                except OSError:
                    pass

    def _file_size(self, inode_id):
        row = self.conn.execute(
            "SELECT size FROM inodes WHERE id = ?", (inode_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"Unknown inode: {inode_id}")
        return row["size"]

    def _read_range(self, inode_id, start, count=None):
        size = self._file_size(inode_id)
        if start >= size:
            return b""
        end = size if count is None else min(size, start + count)
        if end <= start:
            return b""
        pieces = self.conn.execute(
            "SELECT * FROM pieces WHERE inode_id = ? AND offset < ? AND offset + length > ? "
            "ORDER BY offset",
            (inode_id, end, start),
        ).fetchall()
        out = bytearray()
        cur = start
        for p in pieces:
            if p["offset"] > cur:
                raise IntegrityError(
                    f"Data gap in inode {inode_id} between bytes {cur} and {p['offset']}"
                )
            seg_start = max(cur, p["offset"])
            seg_end = min(end, p["offset"] + p["length"])
            if seg_end <= seg_start:
                continue
            # Read the whole piece and check its checksum, so corrupt
            # data is never returned as if it were valid.
            data = self._read_piece_bytes(p)
            out.extend(data[seg_start - p["offset"] : seg_end - p["offset"]])
            cur = seg_end
            if cur >= end:
                break
        if cur < end:
            raise IntegrityError(
                f"Data gap in inode {inode_id} between bytes {cur} and {end}"
            )
        return bytes(out)

    def _write_range(self, inode_id, pos, data):
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("write() needs bytes")
        data = bytes(data)
        if not data:
            return 0
        ico = self.conn.execute(
            "SELECT * FROM inodes WHERE id = ?", (inode_id,)
        ).fetchone()
        if ico is None:
            raise NotFoundError(f"Unknown inode: {inode_id}")
        if ico["kind"] != "file":
            raise CPartitionError(f"Not a file: inode {inode_id}")
        size = ico["size"]
        copies = ico["copies"] if "copies" in ico.keys() else 1
        end = pos + len(data)

        old_pieces = self.conn.execute(
            "SELECT * FROM pieces WHERE inode_id = ? AND offset < ? AND offset + length > ? "
            "ORDER BY offset",
            (inode_id, end, pos),
        ).fetchall()
        removed_ids = [p["id"] for p in old_pieces]
        old_paths = []
        for p in old_pieces:
            old_paths.extend(self._copy_paths(p["id"]))

        pending = {}
        new_rows = []  # (id, offset, length, location_ids, sha256, copies)
        written_paths = []
        tx_id = None

        try:
            # Zero-fill a gap when writing past the old end.
            if pos > size:
                off = size
                while off < pos:
                    n = min(self.piece_size, pos - off)
                    chunk = bytes(n)
                    new_rows.append(self._make_piece(chunk, off, copies, pending, written_paths))
                    off += n

            # Keep the left and right parts of pieces the write overlaps.
            # Mirrored pieces keep the same copy locations.
            for p in old_pieces:
                old_data = self._read_piece_bytes(p)
                p_start = p["offset"]
                p_end = p_start + p["length"]
                if p_start < pos:
                    prefix = old_data[: pos - p_start]
                    new_rows.append(self._derive_piece(p, prefix, p_start, written_paths))
                if p_end > end:
                    suffix = old_data[end - p_start :]
                    new_rows.append(self._derive_piece(p, suffix, end, written_paths))

            # Store the new data in pieces, allocated across locations.
            off = pos
            for i in range(0, len(data), self.piece_size):
                chunk = data[i : i + self.piece_size]
                new_rows.append(self._make_piece(chunk, off, copies, pending, written_paths))
                off += len(chunk)

            tx_id = self._tx_begin(
                "write",
                inode_id,
                {"new_piece_ids": [r[0] for r in new_rows], "old_piece_ids": removed_ids},
            )
            with db.transaction(self.conn):
                if removed_ids:
                    self.conn.execute(
                        "DELETE FROM pieces WHERE id IN (%s)"
                        % ",".join("?" for _ in removed_ids),
                        removed_ids,
                    )
                self.conn.executemany(
                    "INSERT INTO pieces (id, inode_id, offset, length, copies_expected, sha256) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    [(r[0], inode_id, r[1], r[2], r[5], r[4]) for r in new_rows],
                )
                self.conn.executemany(
                    "INSERT INTO piece_copies (piece_id, location_id) VALUES (?, ?)",
                    [(r[0], loc_id) for r in new_rows for loc_id in r[3]],
                )
                self.conn.execute(
                    "UPDATE inodes SET size = ?, updated_at = ? WHERE id = ?",
                    (max(size, end), db.now(), inode_id),
                )
        except BaseException:
            for path in written_paths:
                try:
                    os.remove(path)
                except OSError:
                    pass
            if tx_id is not None:
                self._tx_clear(tx_id)
            raise

        # Commit succeeded. Remove replaced piece files and close the log row.
        for path in old_paths:
            try:
                os.remove(path)
            except OSError:
                pass
        self._tx_clear(tx_id)

    # ---------------------------------------------------------------
    # Rename, delete
    # ---------------------------------------------------------------

    @_locked
    def delete(self, path):
        parts = self._split(path)
        if not parts:
            raise CPartitionError("Cannot delete the pool root")
        row = self._require(path)
        if row["id"] == 1:
            raise CPartitionError("Cannot delete the pool root")
        if row["kind"] == "dir":
            child = self.conn.execute(
                "SELECT COUNT(*) AS n FROM inodes WHERE parent_id = ?", (row["id"],)
            ).fetchone()["n"]
            if child:
                raise CPartitionError(f"Directory is not empty: {path!r}")
            with db.transaction(self.conn):
                self.conn.execute("DELETE FROM inodes WHERE id = ?", (row["id"],))
            return

        pieces = self.conn.execute(
            "SELECT * FROM pieces WHERE inode_id = ?", (row["id"],)
        ).fetchall()
        with db.transaction(self.conn):
            self.conn.execute("DELETE FROM inodes WHERE id = ?", (row["id"],))
        for p in pieces:
            for path in self._copy_paths(p["id"]):
                try:
                    os.remove(path)
                except OSError:
                    pass

    def _is_ancestor(self, ancestor_id, node_id):
        cur = node_id
        while cur is not None:
            if cur == ancestor_id:
                return True
            row = self.conn.execute(
                "SELECT parent_id FROM inodes WHERE id = ?", (cur,)
            ).fetchone()
            cur = row["parent_id"] if row else None
        return False

    @_locked
    def rename(self, src, dst):
        src_parts = self._split(src)
        if not src_parts:
            raise CPartitionError("Cannot rename the pool root")
        s = self._require(src)
        if s["id"] == 1:
            raise CPartitionError("Cannot rename the pool root")
        parent, name = self._parent_and_name(dst)
        if parent["kind"] != "dir":
            raise CPartitionError(f"Parent is not a directory: {dst!r}")
        target = self._child(parent["id"], name)
        if target is not None:
            if target["id"] == s["id"]:
                return
            if s["kind"] == "dir" or target["kind"] == "dir":
                raise ExistsError(f"Path already exists: {dst!r}")
        if s["kind"] == "dir" and self._is_ancestor(s["id"], parent["id"]):
            raise CPartitionError(f"Cannot move a folder into itself: {dst!r}")

        removed_paths = []
        if target is not None:
            tpieces = self.conn.execute(
                "SELECT * FROM pieces WHERE inode_id = ?", (target["id"],)
            ).fetchall()
            for p in tpieces:
                removed_paths.extend(self._copy_paths(p["id"]))

        with db.transaction(self.conn):
            if target is not None:
                self.conn.execute("DELETE FROM inodes WHERE id = ?", (target["id"],))
            self.conn.execute(
                "UPDATE inodes SET parent_id = ?, name = ?, updated_at = ? WHERE id = ?",
                (parent["id"], name, db.now(), s["id"]),
            )
        for path in removed_paths:
            try:
                os.remove(path)
            except OSError:
                pass

    @_locked
    def truncate(self, path, size):
        row = self._require(path)
        if row["kind"] != "file":
            raise CPartitionError(f"Not a file: {path!r}")
        return self.truncate_inode(row["id"], size)

    @_locked
    def truncate_inode(self, inode_id, size):
        if not isinstance(size, int) or size < 0:
            raise CPartitionError("size must be a non-negative integer")
        ico = self.conn.execute(
            "SELECT * FROM inodes WHERE id = ?", (inode_id,)
        ).fetchone()
        if ico is None:
            raise NotFoundError(f"Unknown inode: {inode_id}")
        if ico["kind"] != "file":
            raise CPartitionError(f"Not a file: inode {inode_id}")
        cur = ico["size"]
        if size == cur:
            return self._to_inode(ico)
        if size > cur:
            off = cur
            while off < size:
                n = min(self.piece_size, size - off)
                self._write_range(inode_id, off, bytes(n))
                off += n
            return self.stat_id(inode_id)

        # Shrink: drop or trim pieces past the new end.
        pieces = self.conn.execute(
            "SELECT * FROM pieces WHERE inode_id = ? AND offset + length > ? ORDER BY offset",
            (inode_id, size),
        ).fetchall()
        new_rows = []
        old_paths = []
        written_paths = []
        try:
            for p in pieces:
                old_paths.extend(self._copy_paths(p["id"]))
                if p["offset"] < size:
                    data = self._read_piece_bytes(p)[: size - p["offset"]]
                    new_rows.append(self._derive_piece(p, data, p["offset"], written_paths))
            old_ids = [p["id"] for p in pieces]
            with db.transaction(self.conn):
                self.conn.execute(
                    "DELETE FROM pieces WHERE id IN (%s)" % ",".join("?" for _ in old_ids),
                    old_ids,
                )
                if new_rows:
                    self.conn.executemany(
                        "INSERT INTO pieces (id, inode_id, offset, length, copies_expected, sha256) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        [(r[0], inode_id, r[1], r[2], r[5], r[4]) for r in new_rows],
                    )
                    self.conn.executemany(
                        "INSERT INTO piece_copies (piece_id, location_id) VALUES (?, ?)",
                        [(r[0], loc_id) for r in new_rows for loc_id in r[3]],
                    )
                self.conn.execute(
                    "UPDATE inodes SET size = ?, updated_at = ? WHERE id = ?",
                    (size, db.now(), inode_id),
                )
        except BaseException:
            for path in written_paths:
                try:
                    os.remove(path)
                except OSError:
                    pass
            raise
        for path in old_paths:
            try:
                os.remove(path)
            except OSError:
                pass
        return self.stat_id(inode_id)

    # ---------------------------------------------------------------
    # Inode-based access for the virtual filesystem layer
    # ---------------------------------------------------------------

    def _path_of_inode(self, inode_id):
        parts = []
        cur = inode_id
        while cur is not None and cur != 1:
            row = self.conn.execute(
                "SELECT parent_id, name FROM inodes WHERE id = ?", (cur,)
            ).fetchone()
            if row is None:
                break
            parts.append(row["name"])
            cur = row["parent_id"]
        return "/".join(reversed(parts))

    @_locked
    def lookup(self, parent_id, name):
        if (
            not isinstance(name, str)
            or name in ("", ".", "..")
            or "/" in name
            or "\\" in name
        ):
            raise CPartitionError(f"Invalid name: {name!r}")
        row = self._child(parent_id, name)
        return None if row is None else self._to_inode(row)

    @_locked
    def listdir_id(self, inode_id):
        row = self.conn.execute(
            "SELECT * FROM inodes WHERE id = ?", (inode_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"Unknown inode: {inode_id}")
        if row["kind"] != "dir":
            raise CPartitionError(f"Not a directory: inode {inode_id}")
        rows = self.conn.execute(
            "SELECT name FROM inodes WHERE parent_id = ? ORDER BY name", (inode_id,)
        ).fetchall()
        return [r["name"] for r in rows]

    @_locked
    def open_inode(self, inode_id, mode="rb"):
        if mode not in VALID_MODES:
            raise CPartitionError(
                f"Unsupported mode {mode!r}; use one of {sorted(VALID_MODES)}"
            )
        row = self.conn.execute(
            "SELECT * FROM inodes WHERE id = ?", (inode_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"Unknown inode: {inode_id}")
        if row["kind"] != "file":
            raise CPartitionError(f"Not a file: inode {inode_id}")
        if mode == "wb":
            self._truncate(inode_id)
        return FileHandle(self, inode_id, self._path_of_inode(inode_id), mode)

    @_locked
    def read_inode(self, inode_id, offset, size=None):
        return self._read_range(inode_id, offset, size)

    @_locked
    def write_inode(self, inode_id, offset, data):
        self._write_range(inode_id, offset, data)
        return len(data)

    @_locked
    def unlink_inode(self, inode_id):
        row = self.conn.execute(
            "SELECT * FROM inodes WHERE id = ?", (inode_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"Unknown inode: {inode_id}")
        if row["id"] == 1:
            raise CPartitionError("Cannot delete the pool root")
        path = self._path_of_inode(row["id"])
        if row["kind"] == "dir":
            child = self.conn.execute(
                "SELECT COUNT(*) AS n FROM inodes WHERE parent_id = ?", (row["id"],)
            ).fetchone()["n"]
            if child:
                raise CPartitionError(f"Directory is not empty: {path!r}")
            with db.transaction(self.conn):
                self.conn.execute("DELETE FROM inodes WHERE id = ?", (row["id"],))
            return
        pieces = self.conn.execute(
            "SELECT * FROM pieces WHERE inode_id = ?", (row["id"],)
        ).fetchall()
        with db.transaction(self.conn):
            self.conn.execute("DELETE FROM inodes WHERE id = ?", (row["id"],))
        for p in pieces:
            for path in self._copy_paths(p["id"]):
                try:
                    os.remove(path)
                except OSError:
                    pass

    # ---------------------------------------------------------------
    # Health and location monitoring
    # ---------------------------------------------------------------

    def _available_copies(self, piece):
        """Number of copies on online locations whose file exists."""
        count = 0
        for loc_id in self._piece_copy_ids(piece["id"]):
            loc = self._get_location(loc_id)
            if loc is None or not self._location_is_online(loc):
                continue
            if os.path.isfile(self._piece_path(loc, piece["id"])):
                count += 1
        return count

    @_locked
    def degraded_files(self):
        degraded = []
        files = self.conn.execute(
            "SELECT id FROM inodes WHERE kind = 'file' ORDER BY id"
        ).fetchall()
        for f in files:
            pieces = self.conn.execute(
                "SELECT * FROM pieces WHERE inode_id = ?", (f["id"],)
            ).fetchall()
            for p in pieces:
                if self._available_copies(p) < p["copies_expected"]:
                    degraded.append(self._path_of_inode(f["id"]))
                    break
        return sorted(degraded)

    @_locked
    def health(self):
        locs = self.list_locations()
        offline = [
            {"location_id": l["id"], "path": l["path"]}
            for l in locs
            if l["status"] != "online"
        ]
        return {
            "degraded": bool(offline),
            "offline_locations": offline,
            "degraded_files": self.degraded_files(),
        }

    @_locked
    def repair(self, path):
        """Restore missing or corrupt copies for one file from a good copy."""
        row = self._require(path)
        if row["kind"] != "file":
            raise CPartitionError(f"Not a file: {path!r}")
        return self._repair_inodes([row["id"]])

    @_locked
    def repair_all(self):
        rows = self.conn.execute(
            "SELECT id FROM inodes WHERE kind = 'file' ORDER BY id"
        ).fetchall()
        return self._repair_inodes([r["id"] for r in rows])

    def _repair_inodes(self, inode_ids):
        report = {"repaired": [], "unrepaired": []}
        pending = {}
        for inode_id in inode_ids:
            path = self._path_of_inode(inode_id)
            pieces = self.conn.execute(
                "SELECT * FROM pieces WHERE inode_id = ? ORDER BY offset", (inode_id,)
            ).fetchall()
            for p in pieces:
                expected = p["copies_expected"]
                copy_ids = self._piece_copy_ids(p["id"])
                good_data = None
                online_invalid = []
                valid_locations = set()
                for loc_id in copy_ids:
                    loc = self._get_location(loc_id)
                    if loc is None:
                        continue
                    if not self._location_is_online(loc):
                        continue
                    fpath = self._piece_path(loc, p["id"])
                    ok = False
                    # Check this exact copy, not another copy of the piece.
                    if os.path.isfile(fpath) and os.path.getsize(fpath) == p["length"]:
                        try:
                            with open(fpath, "rb") as f:
                                data = f.read()
                            ok = integrity.sha256_bytes(data) == p["sha256"]
                            if ok:
                                good_data = data
                                valid_locations.add(loc_id)
                        except OSError:
                            ok = False
                    if not ok:
                        online_invalid.append(loc_id)
                if len(valid_locations) >= expected:
                    continue
                if good_data is None:
                    report["unrepaired"].append(
                        {"path": path, "piece_id": p["id"],
                         "reason": "no valid copy available"}
                    )
                    continue
                # Rewrite invalid copies on locations that are online.
                for loc_id in online_invalid:
                    loc = self._get_location(loc_id)
                    self._write_piece_file(loc, p["id"], good_data)
                    valid_locations.add(loc_id)
                    report["repaired"].append(
                        {"path": path, "piece_id": p["id"], "location_id": loc_id}
                    )
                # Add copies on new locations when redundancy is still short.
                copy_domains = set()
                for lid in copy_ids:
                    old_loc = self._get_location(lid)
                    if old_loc is not None and old_loc["device_id"]:
                        copy_domains.add(old_loc["device_id"])
                while len(valid_locations) < expected:
                    try:
                        loc = self._allocate(
                            p["length"],
                            pending,
                            exclude=set(valid_locations),
                            avoid_domains=copy_domains or None,
                        )
                    except NotEnoughSpaceError:
                        report["unrepaired"].append(
                            {"path": path, "piece_id": p["id"],
                             "reason": "not enough online locations or space"}
                        )
                        break
                    self._write_piece_file(loc, p["id"], good_data)
                    with db.transaction(self.conn):
                        self.conn.execute(
                            "INSERT OR IGNORE INTO piece_copies (piece_id, location_id) "
                            "VALUES (?, ?)",
                            (p["id"], loc["id"]),
                        )
                    valid_locations.add(loc["id"])
                    pending[loc["id"]] = pending.get(loc["id"], 0) + p["length"]
                    report["repaired"].append(
                        {"path": path, "piece_id": p["id"], "location_id": loc["id"]}
                    )
        return report

    @_locked
    def poll_locations(self, auto_repair=False):
        """Check every location folder and report status changes.

        Call this from a timer or background job. The first call sets the
        baseline. Later calls return a list of changes:
        {"location_id", "path", "online"}.

        If auto_repair is true and any location came back online, run
        repair_all(). The report is saved in store.last_repair.
        """
        changed = []
        new_state = {}
        for loc in self.conn.execute("SELECT * FROM locations ORDER BY id").fetchall():
            online = self._location_is_online(loc)
            new_state[loc["id"]] = online
            prev = self._known_online.get(loc["id"])
            if prev is not None and prev != online:
                changed.append(
                    {"location_id": loc["id"], "path": loc["path"], "online": online}
                )
        self._known_online = new_state
        if auto_repair and any(c["online"] for c in changed):
            self.last_repair = self.repair_all()
        return changed

    @_locked
    def evacuate_location(self, location_id):
        """Move every stored copy off one location to online locations.

        Use this before remove_location(). The location must be online.
        Returns {"moved": [...], "unmoved": [...]}. Each moved entry has
        piece_id, from_location, to_location. Unmoved entries give a
        reason (for example not enough space elsewhere).
        """
        loc = self._get_location(location_id)
        if loc is None:
            raise NotFoundError(f"Unknown location: {location_id!r}")
        self._require_location_online(loc)
        rows = self.conn.execute(
            "SELECT pc.piece_id, p.length, p.sha256 FROM piece_copies pc "
            "JOIN pieces p ON p.id = pc.piece_id WHERE pc.location_id = ? "
            "ORDER BY p.inode_id, p.offset",
            (location_id,),
        ).fetchall()
        report = {"moved": [], "unmoved": []}
        pending = {}
        for row in rows:
            pid = row["piece_id"]
            fpath = self._piece_path(loc, pid)
            try:
                with open(fpath, "rb") as f:
                    data = f.read()
            except FileNotFoundError:
                report["unmoved"].append(
                    {"piece_id": pid, "reason": "copy file missing on this location"}
                )
                continue
            if len(data) != row["length"] or integrity.sha256_bytes(data) != row["sha256"]:
                report["unmoved"].append(
                    {"piece_id": pid, "reason": "copy is corrupt on this location"}
                )
                continue
            existing = self._piece_copy_ids(pid)
            existing_domains = set()
            for lid in existing:
                old_loc = self._get_location(lid)
                if old_loc is not None and old_loc["device_id"]:
                    existing_domains.add(old_loc["device_id"])
            try:
                target = self._allocate(
                    row["length"],
                    pending,
                    exclude=set(existing),
                    avoid_domains=existing_domains or None,
                )
            except NotEnoughSpaceError:
                report["unmoved"].append(
                    {"piece_id": pid, "reason": "not enough space on other locations"}
                )
                continue
            self._write_piece_file(target, pid, data)
            with db.transaction(self.conn):
                self.conn.execute(
                    "DELETE FROM piece_copies WHERE piece_id = ? AND location_id = ?",
                    (pid, location_id),
                )
                self.conn.execute(
                    "INSERT INTO piece_copies (piece_id, location_id) VALUES (?, ?)",
                    (pid, target["id"]),
                )
            pending[target["id"]] = pending.get(target["id"], 0) + row["length"]
            report["moved"].append(
                {"piece_id": pid, "from_location": location_id, "to_location": target["id"]}
            )
        for m in report["moved"]:
            try:
                os.remove(self._piece_path(loc, m["piece_id"]))
            except OSError:
                pass
        return report

    @_locked
    def set_protection(self, path, copies):
        """Change a file's copy count: 1 (capacity mode) or 2 (mirror).

        Raising to 2 adds a second copy on a new location. Lowering to 1
        keeps one copy and removes the others. Returns a report with
        repaired, removed, and unrepaired lists.
        """
        if copies not in (1, 2):
            raise CPartitionError("copies must be 1 (capacity mode) or 2 (mirror mode)")
        row = self._require(path)
        if row["kind"] != "file":
            raise CPartitionError(f"Not a file: {path!r}")
        ico_id = row["id"]
        report = {"path": path, "copies": copies, "repaired": [], "removed": []}
        if row["copies"] == copies:
            return report

        pieces = self.conn.execute(
            "SELECT * FROM pieces WHERE inode_id = ? ORDER BY offset", (ico_id,)
        ).fetchall()

        if copies == 2:
            # Add a second copy for every piece first, then commit.
            pending = {}
            written_paths = []
            added = []  # (piece_id, location_id)
            try:
                for p in pieces:
                    existing = self._piece_copy_ids(p["id"])
                    if len(existing) >= 2:
                        continue
                    data = self._read_piece_bytes(p)
                    existing_domains = set()
                    for lid in existing:
                        old_loc = self._get_location(lid)
                        if old_loc is not None and old_loc["device_id"]:
                            existing_domains.add(old_loc["device_id"])
                    target = self._allocate(
                        p["length"],
                        pending,
                        exclude=set(existing),
                        avoid_domains=existing_domains or None,
                    )
                    written_paths.append(
                        self._write_piece_file(target, p["id"], data)
                    )
                    pending[target["id"]] = pending.get(target["id"], 0) + p["length"]
                    added.append((p["id"], target["id"]))
                with db.transaction(self.conn):
                    self.conn.execute(
                        "UPDATE inodes SET copies = 2, updated_at = ? WHERE id = ?",
                        (db.now(), ico_id),
                    )
                    self.conn.execute(
                        "UPDATE pieces SET copies_expected = 2 WHERE inode_id = ?",
                        (ico_id,),
                    )
                    self.conn.executemany(
                        "INSERT OR IGNORE INTO piece_copies (piece_id, location_id) VALUES (?, ?)",
                        added,
                    )
            except BaseException:
                for path_w in written_paths:
                    try:
                        os.remove(path_w)
                    except OSError:
                        pass
                raise
            for pid, loc_id in added:
                report["repaired"].append(
                    {"path": path, "piece_id": pid, "location_id": loc_id}
                )
            return report

        # Lower 2 -> 1: keep one valid copy recorded per piece.
        keep = {}
        drop = []
        for p in pieces:
            copy_ids = self._piece_copy_ids(p["id"])
            chosen = None
            fallback = None
            for loc_id in copy_ids:
                loc = self._get_location(loc_id)
                if loc is None:
                    continue
                online = self._location_is_online(loc)
                if fallback is None:
                    fallback = loc_id
                if online and os.path.isfile(self._piece_path(loc, p["id"])):
                    chosen = loc_id
                    break
            if chosen is None:
                chosen = fallback if fallback is not None else (copy_ids[0] if copy_ids else None)
            if chosen is None:
                continue
            keep[p["id"]] = chosen
            for loc_id in copy_ids:
                if loc_id != chosen:
                    drop.append((p["id"], loc_id))
        with db.transaction(self.conn):
            self.conn.execute(
                "UPDATE inodes SET copies = 1, updated_at = ? WHERE id = ?",
                (db.now(), ico_id),
            )
            self.conn.execute(
                "UPDATE pieces SET copies_expected = 1 WHERE inode_id = ?",
                (ico_id,),
            )
            self.conn.executemany(
                "DELETE FROM piece_copies WHERE piece_id = ? AND location_id = ?",
                drop,
            )
        for pid, loc_id in drop:
            loc = self._get_location(loc_id)
            if loc is not None:
                try:
                    os.remove(self._piece_path(loc, pid))
                except OSError:
                    pass
            report["removed"].append(
                {"path": path, "piece_id": pid, "location_id": loc_id}
            )
        return report

    def _move_copy(self, piece_id, from_loc_id, to_loc_id):
        """Move one stored copy of a piece to another online location."""
        src = self._get_location(from_loc_id)
        dst = self._get_location(to_loc_id)
        if src is None or dst is None:
            raise NotFoundError("Unknown location for copy move")
        self._require_location_online(src, piece_id)
        self._require_location_online(dst, piece_id)
        if from_loc_id == to_loc_id:
            raise CPartitionError("Source and target locations are the same")
        p = self.conn.execute("SELECT * FROM pieces WHERE id = ?", (piece_id,)).fetchone()
        if p is None:
            raise NotFoundError(f"Unknown piece: {piece_id}")
        fpath = self._piece_path(src, piece_id)
        try:
            with open(fpath, "rb") as f:
                data = f.read()
        except FileNotFoundError:
            raise MissingPieceError(
                f"Piece {piece_id} is missing from location {src['path']!r}"
            )
        if len(data) != p["length"] or integrity.sha256_bytes(data) != p["sha256"]:
            raise IntegrityError(f"Piece {piece_id} checksum does not match")
        self._write_piece_file(dst, piece_id, data)
        try:
            with db.transaction(self.conn):
                self.conn.execute(
                    "DELETE FROM piece_copies WHERE piece_id = ? AND location_id = ?",
                    (piece_id, from_loc_id),
                )
                self.conn.execute(
                    "INSERT INTO piece_copies (piece_id, location_id) VALUES (?, ?)",
                    (piece_id, to_loc_id),
                )
        except BaseException:
            try:
                os.remove(self._piece_path(dst, piece_id))
            except OSError:
                pass
            raise
        try:
            os.remove(fpath)
        except OSError:
            pass

    @_locked
    def rebalance(self, max_moves=None, prefer_fast=False):
        """Move piece copies from fuller locations to emptier ones.

        A move happens only when it brings the two locations closer
        together: receiver used + piece length must stay below donor used
        minus piece length. Works for both copy modes and keeps copy
        counts and distinct locations.

        With prefer_fast=True, a first pass moves copies from slower
        measured locations to the fastest online location with space.
        That pass does not move copies from a faster location to a slower
        one. Returns {"moved": [...], "count": n}.
        """
        moves = []
        limit = int(max_moves) if max_moves is not None else 10000

        if prefer_fast:
            while len(moves) < limit:
                online = [c for c in self._candidates() if c["online"]]
                measured = [c for c in online if c["write_mbps"] is not None]
                if len(measured) < 2:
                    break
                measured.sort(
                    key=lambda c: (c["write_mbps"], c["used_bytes"]), reverse=True
                )
                target = measured[0]
                slow = [
                    c
                    for c in online
                    if c["id"] != target["id"]
                    and (c["write_mbps"] or 0) < target["write_mbps"]
                    and c["used_bytes"] > 0
                ]
                if not slow:
                    break
                slow.sort(key=lambda c: c["used_bytes"], reverse=True)
                moved = False
                for donor in slow:
                    pieces = self.conn.execute(
                        "SELECT p.id, p.length FROM piece_copies pc "
                        "JOIN pieces p ON p.id = pc.piece_id "
                        "WHERE pc.location_id = ? ORDER BY p.length ASC, p.offset ASC",
                        (donor["id"],),
                    ).fetchall()
                    for p in pieces:
                        length = p["length"]
                        if target["remaining_bytes"] < length:
                            continue
                        if target["id"] in self._piece_copy_ids(p["id"]):
                            continue
                        try:
                            self._move_copy(p["id"], donor["id"], target["id"])
                        except (LocationOfflineError, MissingPieceError, IntegrityError):
                            continue
                        moves.append(
                            {
                                "piece_id": p["id"],
                                "from_location": donor["id"],
                                "to_location": target["id"],
                                "reason": "speed",
                            }
                        )
                        target["used_bytes"] += length
                        target["remaining_bytes"] -= length
                        donor["used_bytes"] -= length
                        moved = True
                        break
                    if moved:
                        break
                if not moved:
                    break

        for _ in range(max(0, limit - len(moves))):
            online = [c for c in self._candidates() if c["online"]]
            if len(online) < 2:
                break
            online.sort(key=lambda c: c["used_bytes"])
            receiver = online[0]
            donor = online[-1]
            if receiver["used_bytes"] >= donor["used_bytes"]:
                break
            if prefer_fast and (donor["write_mbps"] or 0) > (receiver["write_mbps"] or 0):
                # Do not move copies from a faster location to a slower one.
                faster_receivers = [
                    c
                    for c in online
                    if c["id"] != donor["id"]
                    and (c["write_mbps"] or 0) >= (donor["write_mbps"] or 0)
                    and c["used_bytes"] < donor["used_bytes"]
                    and c["remaining_bytes"] > 0
                ]
                if not faster_receivers:
                    break
                faster_receivers.sort(key=lambda c: c["used_bytes"])
                receiver = faster_receivers[0]
            pieces = self.conn.execute(
                "SELECT p.id, p.length FROM piece_copies pc "
                "JOIN pieces p ON p.id = pc.piece_id "
                "WHERE pc.location_id = ? ORDER BY p.length ASC, p.offset ASC",
                (donor["id"],),
            ).fetchall()
            moved = False
            for p in pieces:
                length = p["length"]
                if receiver["remaining_bytes"] < length:
                    continue
                if receiver["used_bytes"] + length > donor["used_bytes"] - length:
                    continue
                if receiver["id"] in self._piece_copy_ids(p["id"]):
                    continue
                try:
                    self._move_copy(p["id"], donor["id"], receiver["id"])
                except (LocationOfflineError, MissingPieceError, IntegrityError):
                    continue
                moves.append(
                    {
                        "piece_id": p["id"],
                        "from_location": donor["id"],
                        "to_location": receiver["id"],
                    }
                )
                moved = True
                break
            if not moved:
                break
        return {"moved": moves, "count": len(moves)}

    def _backup_manifest_path(self):
        return os.path.join(self.meta_dir, "backup_manifest.json")

    @staticmethod
    def _db_file_state(path):
        """Return ("ok" | "missing" | "corrupt", reason)."""
        if not os.path.isfile(path) or os.path.getsize(path) == 0:
            return "missing", "database file does not exist"
        try:
            conn = sqlite3.connect(path)
            try:
                row = conn.execute("PRAGMA quick_check").fetchone()
                if row is None or row[0] != "ok":
                    return "corrupt", f"quick_check: {row[0] if row else 'no result'}"
                tables = {
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    ).fetchall()
                }
                if not {"meta", "inodes", "locations", "pieces"}.issubset(tables):
                    return "corrupt", "pool tables are missing"
                v = conn.execute(
                    "SELECT value FROM meta WHERE key = 'schema_version'"
                ).fetchone()
                if v is None:
                    return "corrupt", "schema_version is missing"
                return "ok", ""
            finally:
                conn.close()
        except sqlite3.DatabaseError as exc:
            return "corrupt", str(exc)

    def _recover_or_fail(self, state, reason):
        manifest = self._backup_manifest_path()
        backups = []
        if os.path.isfile(manifest):
            try:
                with open(manifest, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and isinstance(data.get("backups"), list):
                    backups = data["backups"]
            except (OSError, ValueError):
                backups = []
        if not backups:
            if state == "corrupt":
                raise CPartitionError(
                    f"Pool database is damaged ({reason}): {self.db_path!r}. "
                    "Restore a backup with CPartitionStore.restore_metadata()."
                )
            return  # New pool with no database and no backup manifest.
        # Validate backups before touching a damaged database.
        valid = None
        tried = []
        for backup in backups:
            if not isinstance(backup, str):
                continue
            tried.append(backup)
            try:
                CPartitionStore._validate_backup(backup)
            except (CPartitionError, NotFoundError):
                continue
            valid = backup
            break
        if valid is None:
            raise CPartitionError(
                f"Pool database is {state} ({reason}) and no metadata backup "
                f"could be restored. Tried: {tried}"
            )
        for suffix in ("-wal", "-shm"):
            try:
                os.remove(self.db_path + suffix)
            except OSError:
                pass
        if state == "corrupt":
            aside = self.db_path + ".corrupt." + uuid.uuid4().hex[:8]
            try:
                os.replace(self.db_path, aside)
            except OSError:
                pass
        CPartitionStore.restore_metadata(self.pool_dir, valid, overwrite=True)
        self.auto_restored_from = valid

    @staticmethod
    def _validate_backup(backup_path):
        if not os.path.isfile(backup_path):
            raise NotFoundError(f"Backup file not found: {backup_path!r}")
        if os.path.getsize(backup_path) == 0:
            raise CPartitionError("Backup file is empty")
        src = sqlite3.connect(backup_path)
        try:
            try:
                row = src.execute(
                    "SELECT value FROM meta WHERE key = 'schema_version'"
                ).fetchone()
                tables = {
                    r[0]
                    for r in src.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    ).fetchall()
                }
            except sqlite3.DatabaseError as exc:
                raise CPartitionError(f"Backup is not a valid pool database: {exc}") from exc
            if row is None or row[0] not in ("1", "2", "3", "4", "5", "6"):
                raise CPartitionError("Backup has no supported schema version")
            if not {"locations", "inodes", "pieces"}.issubset(tables):
                raise CPartitionError("Backup is missing required pool tables")
        finally:
            src.close()

    @staticmethod
    def restore_metadata(pool_dir, backup_path, overwrite=False):
        """Copy a metadata backup into a pool folder. The pool must be closed.

        Checks that the backup is a SQLite file with a supported schema
        version and the core pool tables. Refuses to replace an existing
        pool database unless overwrite is True. Returns the restored path.
        """
        meta_dir = os.path.join(os.path.abspath(pool_dir), ".cpartition")
        target = os.path.join(meta_dir, "pool.db")
        CPartitionStore._validate_backup(backup_path)
        if os.path.exists(target) and not overwrite:
            raise ExistsError(
                f"Pool database already exists: {target!r}; pass overwrite=True to replace it"
            )
        os.makedirs(meta_dir, exist_ok=True)
        tmp = target + f".restore.{uuid.uuid4().hex}.tmp"
        try:
            shutil.copy2(backup_path, tmp)
            os.replace(tmp, target)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        return target

    @staticmethod
    def find_backups(search_roots, max_depth=4):
        """Find valid metadata backups under one or more folders.

        Searches each root for <folder>/.cpartition/metadata/pool.db.
        Returns valid paths, newest file first.
        """
        found = []
        seen = set()
        for root in search_roots:
            root = os.path.abspath(os.fspath(root))
            if not os.path.isdir(root):
                continue
            base_depth = root.rstrip(os.sep).count(os.sep)
            for dirpath, dirnames, _ in os.walk(root):
                depth = dirpath.rstrip(os.sep).count(os.sep) - base_depth
                dirnames[:] = [
                    d for d in dirnames if d not in (".git", "__pycache__", ".cpartition")
                ]
                candidate = os.path.join(dirpath, ".cpartition", "metadata", "pool.db")
                if os.path.isfile(candidate) and candidate not in seen:
                    seen.add(candidate)
                    try:
                        CPartitionStore._validate_backup(candidate)
                    except (CPartitionError, NotFoundError):
                        continue
                    found.append((os.path.getmtime(candidate), candidate))
                if depth >= max_depth:
                    dirnames[:] = []
        found.sort(key=lambda item: item[0], reverse=True)
        return [path for _, path in found]

    @staticmethod
    def recover_pool(pool_dir, search_roots, overwrite=False):
        """Restore a pool database from the newest valid backup found.

        Use this when the pool folder was lost or deleted and no backup
        manifest is left. Pass folders to scan, such as the registered
        location folders or their parent drive. Returns the restored
        database path.
        """
        backups = CPartitionStore.find_backups(search_roots)
        if not backups:
            raise CPartitionError(
                f"No valid metadata backup found under {list(search_roots)!r}"
            )
        return CPartitionStore.restore_metadata(pool_dir, backups[0], overwrite=overwrite)

    @_locked
    def backup_metadata(self):
        """Copy the pool database into each online location.

        Backups go to <location>/.cpartition/metadata/pool.db. Returns
        the list of written paths. Restoring is a manual copy of one
        backup over <pool_dir>/.cpartition/pool.db while the pool is
        closed.
        """
        tmp_path = os.path.join(self.meta_dir, f"pool.db.snapshot.{uuid.uuid4().hex}.tmp")
        written = []
        try:
            dest = sqlite3.connect(tmp_path)
            try:
                self.conn.backup(dest)
            finally:
                dest.close()
            for loc in self.conn.execute("SELECT * FROM locations ORDER BY id").fetchall():
                if not self._location_is_online(loc):
                    continue
                bdir = os.path.join(loc["path"], ".cpartition", "metadata")
                os.makedirs(bdir, exist_ok=True)
                final = os.path.join(bdir, "pool.db")
                tmp_final = final + ".tmp"
                shutil.copy2(tmp_path, tmp_final)
                os.replace(tmp_final, final)
                written.append(final)
        finally:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        if written:
            manifest = self._backup_manifest_path()
            tmp_manifest = manifest + f".{uuid.uuid4().hex}.tmp"
            try:
                with open(tmp_manifest, "w", encoding="utf-8") as f:
                    json.dump(
                        {"updated_at": db.now(), "backups": written}, f, indent=2
                    )
                os.replace(tmp_manifest, manifest)
            except OSError:
                try:
                    os.remove(tmp_manifest)
                except OSError:
                    pass
                raise
        return written

    # ---------------------------------------------------------------
    # Integrity and verification
    # ---------------------------------------------------------------

    @_locked
    def verify(self, path):
        row = self._require(path)
        if row["kind"] != "file":
            return {"ok": True, "missing_locations": [], "missing_pieces": [], "corrupt_pieces": []}
        return self._verify_inodes([row["id"]])

    @_locked
    def verify_all(self):
        rows = self.conn.execute("SELECT id FROM inodes WHERE kind = 'file'").fetchall()
        return self._verify_inodes([r["id"] for r in rows])

    def _verify_inodes(self, inode_ids):
        missing_locations = []
        missing_pieces = []
        corrupt_pieces = []
        for inode_id in inode_ids:
            pieces = self.conn.execute(
                "SELECT * FROM pieces WHERE inode_id = ? ORDER BY offset", (inode_id,)
            ).fetchall()
            expected = 0
            for p in pieces:
                if p["offset"] != expected:
                    corrupt_pieces.append(
                        {"piece_id": None, "inode_id": inode_id,
                         "reason": f"gap at byte {expected}"}
                    )
                expected = p["offset"] + p["length"]
                copy_ids = self._piece_copy_ids(p["id"])
                for loc_id in copy_ids:
                    loc = self._get_location(loc_id)
                    if loc is None:
                        missing_locations.append({"location_id": loc_id, "path": None})
                        missing_pieces.append(
                            {"piece_id": p["id"], "inode_id": inode_id,
                             "reason": "location unregistered"}
                        )
                        continue
                    if not self._location_is_online(loc):
                        missing_locations.append({"location_id": loc["id"], "path": loc["path"]})
                        missing_pieces.append(
                            {"piece_id": p["id"], "inode_id": inode_id,
                             "reason": "location offline"}
                        )
                        continue
                    fpath = self._piece_path(loc, p["id"])
                    if not os.path.isfile(fpath):
                        missing_pieces.append(
                            {"piece_id": p["id"], "inode_id": inode_id,
                             "reason": "file missing"}
                        )
                        continue
                    if os.path.getsize(fpath) != p["length"] or integrity.sha256_file(fpath) != p["sha256"]:
                        corrupt_pieces.append(
                            {"piece_id": p["id"], "inode_id": inode_id,
                             "reason": "checksum mismatch"}
                        )
                if not copy_ids:
                    missing_pieces.append(
                        {"piece_id": p["id"], "inode_id": inode_id,
                         "reason": "no copy records"}
                    )
        return {
            "ok": not (missing_locations or missing_pieces or corrupt_pieces),
            "missing_locations": missing_locations,
            "missing_pieces": missing_pieces,
            "corrupt_pieces": corrupt_pieces,
        }

    # ---------------------------------------------------------------
    # Transaction log and recovery
    # ---------------------------------------------------------------

    def _tx_begin(self, op, inode_id, payload):
        with db.transaction(self.conn):
            cur = self.conn.execute(
                "INSERT INTO tx_log (op, inode_id, state, payload, created_at) "
                "VALUES (?, ?, 'open', ?, ?)",
                (op, inode_id, json.dumps(payload), db.now()),
            )
            return cur.lastrowid

    def _tx_clear(self, tx_id):
        if tx_id is None:
            return
        with db.transaction(self.conn):
            self.conn.execute("DELETE FROM tx_log WHERE id = ?", (tx_id,))

    def _all_vaults(self):
        vaults = []
        for loc in self.conn.execute("SELECT * FROM locations").fetchall():
            vault = self._vault_path(loc)
            if os.path.isdir(vault):
                vaults.append(vault)
        return vaults

    def _remove_unreferenced(self, piece_id):
        ref = self.conn.execute(
            "SELECT 1 FROM pieces WHERE id = ?", (piece_id,)
        ).fetchone()
        if ref is not None:
            return
        for vault in self._all_vaults():
            path = os.path.join(vault, piece_id)
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            except OSError:
                pass

    def _cleanup_on_open(self):
        # 1. Remove temp files from interrupted piece writes.
        for vault in self._all_vaults():
            try:
                names = os.listdir(vault)
            except OSError:
                continue
            for name in names:
                if name.endswith(".tmp"):
                    try:
                        os.remove(os.path.join(vault, name))
                    except OSError:
                        pass

        # 2. Finish or discard interrupted operations recorded in tx_log.
        rows = self.conn.execute("SELECT * FROM tx_log ORDER BY id").fetchall()
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except (TypeError, ValueError):
                payload = {}
            for key in ("new_piece_ids", "old_piece_ids"):
                for pid in payload.get(key, []):
                    self._remove_unreferenced(pid)
            with db.transaction(self.conn):
                self.conn.execute("DELETE FROM tx_log WHERE id = ?", (row["id"],))

        # 3. Remove orphan piece files per location. A piece file is valid
        #    in a location vault only if this location holds a recorded
        #    copy. This also removes extra duplicates left by an
        #    interrupted evacuation, repair, or protection change.
        for loc in self.conn.execute("SELECT * FROM locations").fetchall():
            vault = self._vault_path(loc)
            if not os.path.isdir(vault):
                continue
            known_here = {
                r["piece_id"]
                for r in self.conn.execute(
                    "SELECT piece_id FROM piece_copies WHERE location_id = ?",
                    (loc["id"],),
                ).fetchall()
            }
            try:
                names = os.listdir(vault)
            except OSError:
                continue
            for name in names:
                if name not in known_here:
                    try:
                        os.remove(os.path.join(vault, name))
                    except OSError:
                        pass


class FileHandle:
    """File object on a C-Partition virtual path."""

    def __init__(self, store, inode_id, path, mode):
        self._store = store
        self._inode_id = inode_id
        self.path = path
        self.mode = mode
        self._pos = 0
        if "a" in mode:
            self._pos = store._file_size(inode_id)
        self.closed = False

    @property
    def inode_id(self):
        return self._inode_id

    @_locked
    def stat(self):
        """Return the current Inode record for this open file."""
        self._check_open()
        return self._store.stat_id(self._inode_id)

    @_locked
    def truncate(self, size):
        """Change the file size to size bytes."""
        self._check_open()
        if not self.writable:
            raise CPartitionError("File is not open for writing")
        return self._store.truncate_inode(self._inode_id, size)

    def _check_open(self):
        if self.closed:
            raise ValueError("I/O operation on closed file")

    @property
    def readable(self):
        return "r" in self.mode or "+" in self.mode

    @property
    def writable(self):
        return "w" in self.mode or "a" in self.mode or "+" in self.mode

    @_locked
    def read(self, n=-1):
        self._check_open()
        if not self.readable:
            raise CPartitionError("File is not open for reading")
        if n is None or n < 0:
            count = None
        else:
            count = n
        data = self._store._read_range(self._inode_id, self._pos, count)
        self._pos += len(data)
        return data

    @_locked
    def write(self, data):
        self._check_open()
        if not self.writable:
            raise CPartitionError("File is not open for writing")
        if isinstance(data, memoryview):
            data = data.tobytes()
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError("write() needs bytes")
        if "a" in self.mode:
            self._pos = self._store._file_size(self._inode_id)
        self._store._write_range(self._inode_id, self._pos, data)
        self._pos += len(data)
        return len(data)

    @_locked
    def seek(self, offset, whence=os.SEEK_SET):
        self._check_open()
        if whence == os.SEEK_SET:
            new = offset
        elif whence == os.SEEK_CUR:
            new = self._pos + offset
        elif whence == os.SEEK_END:
            new = self._store._file_size(self._inode_id) + offset
        else:
            raise ValueError(f"Invalid whence: {whence}")
        if new < 0:
            raise ValueError(f"Negative seek position: {new}")
        self._pos = new
        return self._pos

    @_locked
    def tell(self):
        self._check_open()
        return self._pos

    def flush(self):
        self._check_open()

    @_locked
    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

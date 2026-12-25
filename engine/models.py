from dataclasses import dataclass


class CPartitionError(Exception):
    """Base error for the C-Partition engine."""


class NotFoundError(CPartitionError):
    """A path or record does not exist."""


class ExistsError(CPartitionError):
    """The target path already exists."""


class PoolLockedError(CPartitionError):
    """Another engine already has this pool open."""


class LocationOfflineError(CPartitionError):
    """A storage location is offline and is needed for this operation."""

    def __init__(self, location_id, location_path, piece_id=None, reason=""):
        self.location_id = location_id
        self.location_path = location_path
        self.piece_id = piece_id
        msg = f"Location {location_path!r} ({location_id}) is offline"
        if piece_id:
            msg += f"; piece {piece_id} is not readable"
        if reason:
            msg += f" ({reason})"
        super().__init__(msg)


class NotEnoughSpaceError(CPartitionError):
    """No online location can hold the requested data."""


class MissingPieceError(CPartitionError):
    """A piece file is missing from a location."""


class IntegrityError(CPartitionError):
    """Stored data does not match its checksum or expected length."""


@dataclass
class Location:
    id: str
    path: str
    status: str  # "online" or "offline"
    capacity_bytes: int
    created_at: str
    read_mbps: float | None = None
    write_mbps: float | None = None
    random_read_mbps: float | None = None
    random_write_mbps: float | None = None
    media_type: str | None = None
    device_id: str | None = None


@dataclass
class Inode:
    id: int
    parent_id: int | None
    name: str
    kind: str  # "file" or "dir"
    size: int
    created_at: str
    updated_at: str
    copies: int = 1


@dataclass
class Piece:
    id: str
    inode_id: int
    offset: int
    length: int
    location_id: str
    sha256: str

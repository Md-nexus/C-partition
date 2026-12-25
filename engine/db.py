import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

SCHEMA_VERSION = "6"

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS locations (
    id TEXT PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'online',
    capacity_bytes INTEGER NOT NULL,
    read_mbps REAL,
    write_mbps REAL,
    random_read_mbps REAL,
    random_write_mbps REAL,
    media_type TEXT,
    device_id TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_id INTEGER,
    name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('file', 'dir')),
    size INTEGER NOT NULL DEFAULT 0,
    copies INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (parent_id, name)
);
CREATE TABLE IF NOT EXISTS pieces (
    id TEXT PRIMARY KEY,
    inode_id INTEGER NOT NULL REFERENCES inodes(id) ON DELETE CASCADE,
    offset INTEGER NOT NULL,
    length INTEGER NOT NULL,
    copies_expected INTEGER NOT NULL DEFAULT 1,
    sha256 TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pieces_inode_offset ON pieces (inode_id, offset);
CREATE TABLE IF NOT EXISTS piece_copies (
    piece_id TEXT NOT NULL REFERENCES pieces(id) ON DELETE CASCADE,
    location_id TEXT NOT NULL REFERENCES locations(id),
    PRIMARY KEY (piece_id, location_id)
);
CREATE TABLE IF NOT EXISTS tx_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    op TEXT NOT NULL,
    inode_id INTEGER,
    state TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def connect(path):
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def _columns(conn, table):
    return [r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def _migrate_v1_to_v2(conn):
    if "copies" not in _columns(conn, "inodes"):
        conn.execute("ALTER TABLE inodes ADD COLUMN copies INTEGER NOT NULL DEFAULT 1")
    if "copies_expected" not in _columns(conn, "pieces"):
        conn.execute(
            "ALTER TABLE pieces ADD COLUMN copies_expected INTEGER NOT NULL DEFAULT 1"
        )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS piece_copies ("
        "piece_id TEXT NOT NULL REFERENCES pieces(id) ON DELETE CASCADE, "
        "location_id TEXT NOT NULL REFERENCES locations(id), "
        "PRIMARY KEY (piece_id, location_id))"
    )
    if "location_id" in _columns(conn, "pieces"):
        conn.execute(
            "INSERT OR IGNORE INTO piece_copies (piece_id, location_id) "
            "SELECT id, location_id FROM pieces WHERE location_id IS NOT NULL"
        )


def _migrate_v2_to_v3(conn):
    loc_cols = _columns(conn, "locations")
    if "read_mbps" not in loc_cols:
        conn.execute("ALTER TABLE locations ADD COLUMN read_mbps REAL")
    if "write_mbps" not in loc_cols:
        conn.execute("ALTER TABLE locations ADD COLUMN write_mbps REAL")


def _migrate_v3_to_v4(conn):
    if "media_type" not in _columns(conn, "locations"):
        conn.execute("ALTER TABLE locations ADD COLUMN media_type TEXT")


def _migrate_v4_to_v5(conn):
    loc_cols = _columns(conn, "locations")
    if "random_read_mbps" not in loc_cols:
        conn.execute("ALTER TABLE locations ADD COLUMN random_read_mbps REAL")
    if "random_write_mbps" not in loc_cols:
        conn.execute("ALTER TABLE locations ADD COLUMN random_write_mbps REAL")


def _migrate_v5_to_v6(conn):
    if "device_id" not in _columns(conn, "locations"):
        conn.execute("ALTER TABLE locations ADD COLUMN device_id TEXT")


MIGRATIONS = {
    "1": _migrate_v1_to_v2,
    "2": _migrate_v2_to_v3,
    "3": _migrate_v3_to_v4,
    "4": _migrate_v4_to_v5,
    "5": _migrate_v5_to_v6,
}


def init_schema(conn):
    # WAL lets a second process read safely and recovers after a crash.
    try:
        conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.DatabaseError:
        pass
    conn.executescript(SCHEMA)
    row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    if row is None:
        ts = now()
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('schema_version', ?)", (SCHEMA_VERSION,)
        )
        # Root directory. ID 1 always exists.
        conn.execute(
            "INSERT INTO inodes (id, parent_id, name, kind, size, created_at, updated_at) "
            "VALUES (1, NULL, '', 'dir', 0, ?, ?)",
            (ts, ts),
        )
        return
    while row["value"] != SCHEMA_VERSION:
        version = row["value"]
        migrate = MIGRATIONS.get(version)
        if migrate is None:
            raise RuntimeError(
                f"Unsupported pool schema version {version!r}; expected {SCHEMA_VERSION!r}"
            )
        conn.execute("BEGIN IMMEDIATE")
        try:
            migrate(conn)
            next_version = str(int(version) + 1)
            conn.execute(
                "UPDATE meta SET value = ? WHERE key = 'schema_version'", (next_version,)
            )
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")
        row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()


@contextmanager
def transaction(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")

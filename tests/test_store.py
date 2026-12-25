import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from engine import (
    CPartitionError,
    CPartitionStore,
    MaintenanceWorker,
    ExistsError,
    IntegrityError,
    LocationOfflineError,
    MissingPieceError,
    NotEnoughSpaceError,
    NotFoundError,
    PoolLockedError,
)

MiB = 1024 * 1024


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cpartition_test_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def make_store(self, piece_size=64 * 1024, reserve=0):
        store = CPartitionStore(
            str(self.tmp / "pool"), piece_size=piece_size, reserve_bytes=reserve
        )
        self.addCleanup(store.close)
        loc_a = self.tmp / "loc_a"
        loc_b = self.tmp / "loc_b"
        loc_a.mkdir()
        loc_b.mkdir()
        return store, loc_a, loc_b

    @staticmethod
    def read_all(store, path):
        with store.open(path, "rb") as f:
            return f.read()


class TestStage1(StoreTestCase):
    def test_open_reopen_keeps_schema(self):
        store, loc_a, _ = self.make_store()
        store.add_location(str(loc_a), 10 * MiB)
        store.close()
        again = CPartitionStore(str(self.tmp / "pool"))
        self.addCleanup(again.close)
        self.assertEqual(again.stat("/").kind, "dir")
        self.assertEqual(len(again.list_locations()), 1)

    def test_locations_and_capacity(self):
        store, loc_a, loc_b = self.make_store()
        a = store.add_location(str(loc_a), 10 * MiB)
        b = store.add_location(str(loc_b), 20 * MiB)
        self.assertTrue(os.path.isfile(loc_a / ".cpartition" / "location.json"))
        self.assertTrue(os.path.isdir(loc_a / ".cpartition" / "vault"))

        cap = store.capacity()
        self.assertEqual(cap["assigned_bytes"], 30 * MiB)
        self.assertEqual(cap["used_bytes"], 0)
        self.assertFalse(cap["degraded"])
        self.assertEqual(len(cap["locations"]), 2)

        with self.assertRaises(ExistsError):
            store.add_location(str(loc_a), MiB)
        with self.assertRaises(CPartitionError):
            store.add_location(str(loc_a / "missing"), MiB)

        # Reserve is kept per location: (10 - 5) + (20 - 5) = 20 MiB.
        store.reserve_bytes = 5 * MiB
        cap = store.capacity()
        self.assertEqual(cap["assigned_bytes"], 30 * MiB)
        self.assertEqual(cap["available_bytes"], 20 * MiB)
        store.reserve_bytes = 0

        with store.open("x.bin", "wb") as f:
            f.write(b"hello")
        used_location = next(l for l in store.list_locations() if l["used_bytes"] > 0)
        with self.assertRaises(CPartitionError):
            store.remove_location(used_location["id"])
        store.delete("x.bin")
        store.remove_location(a.id)
        store.remove_location(b.id)
        self.assertEqual(store.list_locations(), [])
        # Removal does not delete the folder.
        self.assertTrue(os.path.isdir(loc_a))

    def test_split_and_reassemble_large_file(self):
        store, loc_a, loc_b = self.make_store(piece_size=256 * 1024)
        store.add_location(str(loc_a), 1 * MiB)
        store.add_location(str(loc_b), 1 * MiB)

        data = os.urandom(1500 * 1024)  # larger than one location cap
        store.mkdir("Videos")
        with store.open("Videos/Film.mkv", "wb") as f:
            f.write(data)

        self.assertEqual(store.stat("Videos/Film.mkv").size, len(data))
        self.assertEqual(self.read_all(store, "Videos/Film.mkv"), data)

        locs = store.list_locations()
        self.assertTrue(all(l["used_bytes"] > 0 for l in locs))
        self.assertGreaterEqual(sum(l["used_bytes"] for l in locs), len(data))
        for l in locs:
            self.assertLessEqual(l["used_bytes"], l["capacity_bytes"])

        self.assertTrue(store.verify("Videos/Film.mkv")["ok"])

    def test_seek_and_partial_read(self):
        store, loc_a, loc_b = self.make_store(piece_size=1024)
        store.add_location(str(loc_a), 1 * MiB)
        store.add_location(str(loc_b), 1 * MiB)
        data = os.urandom(10_000)
        with store.open("a.bin", "wb") as f:
            f.write(data)

        with store.open("a.bin", "rb") as f:
            f.seek(4000)
            self.assertEqual(f.tell(), 4000)
            self.assertEqual(f.read(300), data[4000:4300])
            f.seek(-200, os.SEEK_END)
            self.assertEqual(f.read(), data[-200:])
            f.seek(5)
            self.assertEqual(f.read(0), b"")
            f.seek(999_999)
            self.assertEqual(f.read(), b"")

    def test_write_in_place_keeps_other_bytes(self):
        store, loc_a, loc_b = self.make_store(piece_size=1024)
        store.add_location(str(loc_a), 1 * MiB)
        store.add_location(str(loc_b), 1 * MiB)
        data = bytes(range(256)) * 40  # 10240 bytes
        with store.open("a.bin", "wb") as f:
            f.write(data)

        patch = b"X" * 1500
        with store.open("a.bin", "r+b") as f:
            f.seek(900)
            f.write(patch)

        expected = data[:900] + patch + data[900 + len(patch):]
        self.assertEqual(self.read_all(store, "a.bin"), expected)
        self.assertTrue(store.verify("a.bin")["ok"])
        pieces = store.conn.execute(
            "SELECT offset, length FROM pieces p JOIN inodes i ON i.id = p.inode_id "
            "WHERE i.name = 'a.bin' ORDER BY offset"
        ).fetchall()
        cur = 0
        for p in pieces:
            self.assertEqual(p["offset"], cur)
            cur += p["length"]
        self.assertEqual(cur, len(expected))

    def test_write_past_eof_zero_fills(self):
        store, loc_a, loc_b = self.make_store(piece_size=512)
        store.add_location(str(loc_a), 1 * MiB)
        store.add_location(str(loc_b), 1 * MiB)
        with store.open("sparse.bin", "wb") as f:
            f.write(b"abc")
        with store.open("sparse.bin", "r+b") as f:
            f.seek(1000)
            f.write(b"Z")
        got = self.read_all(store, "sparse.bin")
        self.assertEqual(len(got), 1001)
        self.assertEqual(got[:3], b"abc")
        self.assertEqual(got[3:1000], bytes(997))
        self.assertEqual(got[1000:], b"Z")

    def test_append_and_truncate(self):
        store, loc_a, loc_b = self.make_store(piece_size=256)
        store.add_location(str(loc_a), 1 * MiB)
        store.add_location(str(loc_b), 1 * MiB)
        with store.open("log.txt", "wb") as f:
            f.write(b"one")
        with store.open("log.txt", "ab") as f:
            f.write(b"two")
        self.assertEqual(self.read_all(store, "log.txt"), b"onetwo")
        with store.open("log.txt", "wb") as f:
            f.write(b"new")
        self.assertEqual(self.read_all(store, "log.txt"), b"new")
        self.assertEqual(store.stat("log.txt").size, 3)

    def test_rename_delete_and_mkdir(self):
        store, loc_a, loc_b = self.make_store(piece_size=512)
        store.add_location(str(loc_a), 1 * MiB)
        store.add_location(str(loc_b), 1 * MiB)
        store.mkdir("docs")
        store.mkdir("archive")
        with store.open("docs/a.txt", "wb") as f:
            f.write(b"hello world")
        self.assertEqual(store.listdir("docs"), ["a.txt"])
        with self.assertRaises(ExistsError):
            store.mkdir("docs")

        store.rename("docs/a.txt", "docs/b.txt")
        self.assertEqual(store.listdir("docs"), ["b.txt"])
        self.assertEqual(self.read_all(store, "docs/b.txt"), b"hello world")

        with store.open("docs/c.txt", "wb") as f:
            f.write(b"old")
        store.rename("docs/b.txt", "docs/c.txt")
        self.assertEqual(self.read_all(store, "docs/c.txt"), b"hello world")
        self.assertEqual(store.listdir("docs"), ["c.txt"])

        with self.assertRaises(CPartitionError):
            store.delete("docs")  # not empty
        with store.open("big.bin", "wb") as f:
            f.write(b"q" * 4096)
        used_before = sum(l["used_bytes"] for l in store.list_locations())
        store.delete("big.bin")
        used_after = sum(l["used_bytes"] for l in store.list_locations())
        self.assertLess(used_after, used_before)
        with self.assertRaises(NotFoundError):
            store.stat("big.bin")

    def test_not_enough_space(self):
        store, loc_a, loc_b = self.make_store(piece_size=64 * 1024)
        store.add_location(str(loc_a), 200 * 1024)
        store.add_location(str(loc_b), 200 * 1024)
        with self.assertRaises(NotEnoughSpaceError):
            with store.open("big.bin", "wb") as f:
                f.write(b"a" * (500 * 1024))
        self.assertEqual(store.stat("big.bin").size, 0)
        self.assertEqual(store.listdir("/"), ["big.bin"])
        self.assertEqual(sum(l["used_bytes"] for l in store.list_locations()), 0)
        for loc in store.list_locations():
            vault = os.path.join(loc["path"], ".cpartition", "vault")
            self.assertEqual(os.listdir(vault), [])

    def test_verify_detects_corrupt_and_missing_piece(self):
        store, loc_a, loc_b = self.make_store(piece_size=1024)
        store.add_location(str(loc_a), 1 * MiB)
        store.add_location(str(loc_b), 1 * MiB)
        with store.open("v.bin", "wb") as f:
            f.write(os.urandom(5000))
        self.assertTrue(store.verify("v.bin")["ok"])

        pieces = store.conn.execute(
            "SELECT * FROM pieces p JOIN inodes i ON i.id = p.inode_id "
            "WHERE i.name = 'v.bin' ORDER BY offset"
        ).fetchall()
        target = pieces[1]
        copy_row = store.conn.execute(
            "SELECT location_id FROM piece_copies WHERE piece_id = ?", (target["id"],)
        ).fetchone()
        loc = next(l for l in store.list_locations() if l["id"] == copy_row["location_id"])
        piece_path = os.path.join(loc["path"], ".cpartition", "vault", target["id"])
        with open(piece_path, "rb") as f:
            data = bytearray(f.read())
        data[10] ^= 0xFF
        with open(piece_path, "wb") as f:
            f.write(data)
        report = store.verify("v.bin")
        self.assertFalse(report["ok"])
        self.assertTrue(any(c["piece_id"] == target["id"] for c in report["corrupt_pieces"]))
        with self.assertRaises(IntegrityError):
            self.read_all(store, "v.bin")

        os.remove(piece_path)
        report = store.verify("v.bin")
        self.assertTrue(any(m["piece_id"] == target["id"] for m in report["missing_pieces"]))
        with self.assertRaises(MissingPieceError):
            self.read_all(store, "v.bin")

    def test_offline_location_blocks_reads_and_recovers(self):
        store, loc_a, loc_b = self.make_store(piece_size=1024)
        a = store.add_location(str(loc_a), 1 * MiB)
        store.add_location(str(loc_b), 1 * MiB)
        data = os.urandom(6000)
        with store.open("m.bin", "wb") as f:
            f.write(data)

        store.set_location_online(a.id, False)
        self.assertTrue(store.capacity()["degraded"])
        with self.assertRaises(LocationOfflineError) as ctx:
            self.read_all(store, "m.bin")
        self.assertIn(loc_a.as_posix(), str(ctx.exception))

        # Writes cannot replace a piece on an offline location.
        with self.assertRaises(LocationOfflineError):
            with store.open("m.bin", "r+b") as f:
                f.write(b"y" * 6000)

        store.set_location_online(a.id, True)
        self.assertFalse(store.capacity()["degraded"])
        self.assertEqual(self.read_all(store, "m.bin"), data)

    def test_missing_folder_marks_location_offline(self):
        store, loc_a, loc_b = self.make_store(piece_size=1024)
        a = store.add_location(str(loc_a), 1 * MiB)
        store.add_location(str(loc_b), 1 * MiB)
        with store.open("m.bin", "wb") as f:
            f.write(b"x" * 3000)
        moved = self.tmp / "loc_a_moved"
        os.rename(loc_a, moved)
        self.assertTrue(any(l["status"] == "offline" for l in store.list_locations()))
        with self.assertRaises(LocationOfflineError):
            self.read_all(store, "m.bin")
        with self.assertRaises(CPartitionError):
            store.set_location_online(a.id, True)
        os.rename(moved, loc_a)
        self.assertEqual(self.read_all(store, "m.bin"), b"x" * 3000)

    def test_recovery_from_leftover_tx_and_temp(self):
        from engine import db as engine_db

        store, loc_a, loc_b = self.make_store(piece_size=1024)
        store.add_location(str(loc_a), 1 * MiB)
        store.add_location(str(loc_b), 1 * MiB)
        with store.open("keep.bin", "wb") as f:
            f.write(b"important")
        loc = store.list_locations()[0]
        vault = os.path.join(loc["path"], ".cpartition", "vault")

        with open(os.path.join(vault, "orphan-piece"), "wb") as f:
            f.write(b"partial")
        with open(os.path.join(vault, "half.tmp"), "wb") as f:
            f.write(b"partial")
        with engine_db.transaction(store.conn):
            store.conn.execute(
                "INSERT INTO tx_log (op, inode_id, state, payload, created_at) "
                "VALUES ('write', 2, 'open', ?, 'now')",
                ('{"new_piece_ids": ["orphan-piece"], "old_piece_ids": []}',),
            )
        store.close()

        reopened = CPartitionStore(str(self.tmp / "pool"))
        self.addCleanup(reopened.close)
        self.assertFalse(os.path.exists(os.path.join(vault, "orphan-piece")))
        self.assertFalse(os.path.exists(os.path.join(vault, "half.tmp")))
        self.assertEqual(
            reopened.conn.execute("SELECT COUNT(*) AS n FROM tx_log").fetchone()["n"], 0
        )
        self.assertEqual(self.read_all(reopened, "keep.bin"), b"important")
        self.assertTrue(reopened.verify("keep.bin")["ok"])


class TestStage2Engine(StoreTestCase):
    def _store_with_two_locations(self, piece_size=1024):
        store, loc_a, loc_b = self.make_store(piece_size=piece_size)
        a = store.add_location(str(loc_a), 1 * MiB)
        b = store.add_location(str(loc_b), 1 * MiB)
        return store, a, b, loc_a, loc_b

    def test_two_engine_instances_share_one_pool(self):
        store, loc_a, _ = self.make_store()
        store.add_location(str(loc_a), 1 * MiB)
        with store.open("a.bin", "wb") as f:
            f.write(b"one")
        second = CPartitionStore(str(self.tmp / "pool"))
        self.addCleanup(second.close)
        self.assertEqual(self.read_all(second, "a.bin"), b"one")
        self.assertEqual(len(second.list_locations()), 1)
        with second.open("b.bin", "wb") as f:
            f.write(b"two")
        self.assertEqual(self.read_all(store, "b.bin"), b"two")
        self.assertTrue(second.verify_all()["ok"])

    def test_two_processes_write_same_pool(self):
        store, loc_a, loc_b = self.make_store(piece_size=4096)
        store.add_location(str(loc_a), 4 * MiB)
        store.add_location(str(loc_b), 4 * MiB)
        store.close()
        repo_root = str(Path(__file__).resolve().parents[1])
        script = (
            "import os, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from engine import CPartitionStore\n"
            "store = CPartitionStore(sys.argv[2], piece_size=4096)\n"
            "name = sys.argv[3]\n"
            "data = os.urandom(150000)\n"
            "for i in range(4):\n"
            "    path = name + '_' + str(i)\n"
            "    with store.open(path, 'wb') as f:\n"
            "        f.write(data)\n"
            "    with store.open(path, 'rb') as f:\n"
            "        assert f.read() == data, 'read mismatch'\n"
            "store.close()\n"
        )
        procs = [
            subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    script,
                    repo_root,
                    str(self.tmp / "pool"),
                    f"p{n}",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            for n in range(2)
        ]
        for proc in procs:
            out, err = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, err.decode(errors="replace"))
        store = CPartitionStore(str(self.tmp / "pool"))
        self.addCleanup(store.close)
        self.assertEqual(len(store.listdir("/")), 8)
        self.assertTrue(store.verify_all()["ok"])

    def test_truncate_shrink_and_grow(self):
        store, a, b, loc_a, loc_b = self._store_with_two_locations()
        data = os.urandom(5000)
        with store.open("t.bin", "wb") as f:
            f.write(data)

        self.assertEqual(store.truncate("t.bin", 2500).size, 2500)
        self.assertEqual(self.read_all(store, "t.bin"), data[:2500])
        self.assertTrue(store.verify("t.bin")["ok"])

        self.assertEqual(store.truncate("t.bin", 4000).size, 4000)
        got = self.read_all(store, "t.bin")
        self.assertEqual(got[:2500], data[:2500])
        self.assertEqual(got[2500:], bytes(1500))
        self.assertTrue(store.verify("t.bin")["ok"])

        with store.open("t.bin", "r+b") as f:
            f.truncate(10)
            self.assertEqual(f.stat().size, 10)
        self.assertEqual(self.read_all(store, "t.bin"), data[:10])
        self.assertEqual(store.truncate("t.bin", 0).size, 0)
        self.assertEqual(self.read_all(store, "t.bin"), b"")

    def test_inode_api_lifecycle(self):
        store, a, b, loc_a, loc_b = self._store_with_two_locations()
        store.mkdir("dir")
        d = store.lookup(1, "dir")
        self.assertIsNotNone(d)
        self.assertEqual(d.kind, "dir")
        self.assertIsNone(store.lookup(1, "nope"))

        with store.open("dir/file.bin", "wb") as f:
            f.write(b"abcdef")
            inode_id = f.inode_id
            self.assertEqual(f.stat().size, 6)

        self.assertEqual(store.listdir_id(d.id), ["file.bin"])
        found = store.lookup(d.id, "file.bin")
        self.assertEqual(found.id, inode_id)

        self.assertEqual(store.read_inode(inode_id, 1, 3), b"bcd")
        self.assertEqual(store.read_inode(inode_id, 100, 10), b"")
        self.assertEqual(store.write_inode(inode_id, 2, b"ZZ"), 2)
        self.assertEqual(store.read_inode(inode_id, 0), b"abZZef")

        handle = store.open_inode(inode_id, "r+b")
        handle.seek(6)
        handle.write(b"!") 
        handle.close()
        self.assertEqual(store.read_inode(inode_id, 0), b"abZZef!")
        self.assertEqual(store.truncate_inode(inode_id, 4).size, 4)
        self.assertEqual(store.read_inode(inode_id, 0), b"abZZ")

        with self.assertRaises(CPartitionError):
            store.unlink_inode(d.id)  # not empty
        store.unlink_inode(inode_id)
        self.assertEqual(store.listdir_id(d.id), [])
        with self.assertRaises(NotFoundError):
            store.read_inode(inode_id, 0)
        store.unlink_inode(d.id)
        self.assertIsNone(store.lookup(1, "dir"))

    def test_piece_cache_serves_reads_when_location_is_offline(self):
        store, a, b, loc_a, loc_b = self._store_with_two_locations()
        store.cache_bytes = 1 * MiB
        data = os.urandom(4000)
        with store.open("c.bin", "wb") as f:
            f.write(data)
        self.assertEqual(self.read_all(store, "c.bin"), data)
        self.assertEqual(store._cache_size, 4000)

        store.set_location_online(a.id, False)
        self.assertTrue(store.capacity()["degraded"])
        self.assertEqual(self.read_all(store, "c.bin"), data)

        # Without the cache, the same read fails.
        store.cache_bytes = 0
        store._cache.clear()
        store._cache_size = 0
        with self.assertRaises(LocationOfflineError):
            self.read_all(store, "c.bin")

    def test_health_and_poll_locations(self):
        store, a, b, loc_a, loc_b = self._store_with_two_locations()
        with store.open("one.bin", "wb") as f:
            f.write(b"1" * 1500)
        self.assertEqual(store.poll_locations(), [])
        self.assertEqual(store.health()["degraded"], False)
        self.assertEqual(store.health()["degraded_files"], [])

        moved = self.tmp / "loc_a_moved"
        os.rename(loc_a, moved)
        changed = store.poll_locations()
        self.assertEqual(len(changed), 1)
        self.assertEqual(changed[0]["location_id"], a.id)
        self.assertFalse(changed[0]["online"])

        health = store.health()
        self.assertTrue(health["degraded"])
        self.assertEqual(len(health["offline_locations"]), 1)
        self.assertEqual(health["degraded_files"], ["one.bin"])

        os.rename(moved, loc_a)
        changed = store.poll_locations()
        self.assertEqual(changed, [{"location_id": a.id, "path": str(loc_a), "online": True}])
        self.assertFalse(store.health()["degraded"])


class TestStage4Resilience(StoreTestCase):
    def _mirror_pool(self, piece_size=1024):
        store, loc_a, loc_b = self.make_store(piece_size=piece_size)
        store.set_default_copies(2)
        a = store.add_location(str(loc_a), 2 * MiB)
        b = store.add_location(str(loc_b), 2 * MiB)
        return store, a, b, loc_a, loc_b

    def _copy_rows(self, store, inode_id):
        return store.conn.execute(
            "SELECT p.id AS piece_id, pc.location_id, l.path "
            "FROM pieces p JOIN piece_copies pc ON pc.piece_id = p.id "
            "JOIN locations l ON l.id = pc.location_id "
            "WHERE p.inode_id = ? ORDER BY p.offset, pc.location_id",
            (inode_id,),
        ).fetchall()

    def test_mirror_writes_two_copies_on_distinct_locations(self):
        store, a, b, loc_a, loc_b = self._mirror_pool()
        data = os.urandom(5000)
        with store.open("mir.bin", "wb") as f:
            f.write(data)
        ico = store.stat("mir.bin")
        self.assertEqual(ico.copies, 2)
        self.assertEqual(self.read_all(store, "mir.bin"), data)
        self.assertTrue(store.verify("mir.bin")["ok"])

        rows = self._copy_rows(store, ico.id)
        self.assertEqual(len(rows), 2 * 5)  # 5 pieces x 2 copies
        for piece in rows:
            same = [r for r in rows if r["piece_id"] == piece["piece_id"]]
            self.assertEqual(len({r["location_id"] for r in same}), 2)

        # Used capacity counts both copies.
        locs = store.list_locations()
        self.assertEqual(sum(l["used_bytes"] for l in locs), 2 * len(data))

    def test_mirror_degrades_but_reads_when_one_location_offline(self):
        store, a, b, loc_a, loc_b = self._mirror_pool()
        data = os.urandom(3000)
        with store.open("mir.bin", "wb") as f:
            f.write(data)
        store.set_location_online(a.id, False)

        self.assertEqual(self.read_all(store, "mir.bin"), data)
        self.assertTrue(store.capacity()["degraded"])
        self.assertEqual(store.health()["degraded_files"], ["mir.bin"])
        self.assertFalse(store.verify("mir.bin")["ok"])

        # Unsafe writes are refused while a copy location is offline.
        with self.assertRaises(LocationOfflineError):
            with store.open("mir.bin", "r+b") as f:
                f.write(b"X" * 100)
        self.assertEqual(self.read_all(store, "mir.bin"), data)

        # A new mirrored file needs two online locations.
        with self.assertRaises(NotEnoughSpaceError):
            with store.open("new.bin", "wb") as f:
                f.write(b"abc")

        store.set_location_online(a.id, True)
        self.assertEqual(store.health()["degraded_files"], [])
        self.assertTrue(store.verify("mir.bin")["ok"])

    def test_repair_restores_corrupt_and_missing_copies(self):
        store, a, b, loc_a, loc_b = self._mirror_pool()
        data = os.urandom(2500)
        with store.open("mir.bin", "wb") as f:
            f.write(data)
        ico = store.stat("mir.bin")
        rows = self._copy_rows(store, ico.id)
        target = rows[0]
        fpath = os.path.join(target["path"], ".cpartition", "vault", target["piece_id"])

        # Corrupt the first copy. Reads still work from the other copy.
        with open(fpath, "rb") as f:
            buf = bytearray(f.read())
        buf[5] ^= 0xFF
        with open(fpath, "wb") as f:
            f.write(buf)
        self.assertFalse(store.verify("mir.bin")["ok"])
        self.assertEqual(self.read_all(store, "mir.bin"), data)

        report = store.repair("mir.bin")
        self.assertTrue(any(r["piece_id"] == target["piece_id"] for r in report["repaired"]))
        self.assertEqual(report["unrepaired"], [])
        self.assertTrue(store.verify("mir.bin")["ok"])
        self.assertEqual(store.read_inode(ico.id, 0), data)

        # Delete one copy file entirely, then repair again.
        os.remove(fpath)
        report = store.repair("mir.bin")
        self.assertTrue(any(r["piece_id"] == target["piece_id"] for r in report["repaired"]))
        self.assertTrue(store.verify("mir.bin")["ok"])

    def test_repair_reports_when_no_valid_copy_exists(self):
        store, a, b, loc_a, loc_b = self._mirror_pool()
        data = os.urandom(1500)
        with store.open("mir.bin", "wb") as f:
            f.write(data)
        ico = store.stat("mir.bin")
        rows = self._copy_rows(store, ico.id)
        for r in rows[:2]:  # two copies of the first piece
            fpath = os.path.join(r["path"], ".cpartition", "vault", r["piece_id"])
            with open(fpath, "wb") as f:
                f.write(b"bad" * 10)
        report = store.repair("mir.bin")
        self.assertTrue(any(
            u["piece_id"] == rows[0]["piece_id"] for u in report["unrepaired"]
        ))
        with self.assertRaises(IntegrityError):
            self.read_all(store, "mir.bin")

    def test_capacity_mode_files_stay_single_copy(self):
        store, loc_a, loc_b = self.make_store(piece_size=1024)
        store.add_location(str(loc_a), 1 * MiB)
        store.add_location(str(loc_b), 1 * MiB)
        with store.open("one.bin", "wb") as f:
            f.write(b"a" * 3000)
        store.set_default_copies(2)
        with store.open("two.bin", "wb") as f:
            f.write(b"b" * 3000)
        self.assertEqual(store.stat("one.bin").copies, 1)
        self.assertEqual(store.stat("two.bin").copies, 2)
        used_one = sum(
            1 for r in self._copy_rows(store, store.stat("one.bin").id)
        )
        used_two = sum(
            1 for r in self._copy_rows(store, store.stat("two.bin").id)
        )
        self.assertEqual(used_one, 3)
        self.assertEqual(used_two, 6)

    def test_v1_pool_database_migrates_to_v2(self):
        import sqlite3

        pool = self.tmp / "pool"
        meta = pool / ".cpartition"
        meta.mkdir(parents=True)
        loc = self.tmp / "loc"
        (loc / ".cpartition" / "vault").mkdir(parents=True)
        conn = sqlite3.connect(meta / "pool.db")
        conn.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE locations (
                id TEXT PRIMARY KEY, path TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL DEFAULT 'online',
                capacity_bytes INTEGER NOT NULL, created_at TEXT NOT NULL);
            CREATE TABLE inodes (
                id INTEGER PRIMARY KEY AUTOINCREMENT, parent_id INTEGER,
                name TEXT NOT NULL, kind TEXT NOT NULL, size INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                UNIQUE (parent_id, name));
            CREATE TABLE pieces (
                id TEXT PRIMARY KEY,
                inode_id INTEGER NOT NULL REFERENCES inodes(id) ON DELETE CASCADE,
                offset INTEGER NOT NULL, length INTEGER NOT NULL,
                location_id TEXT NOT NULL REFERENCES locations(id),
                sha256 TEXT NOT NULL);
            CREATE TABLE tx_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT, op TEXT NOT NULL,
                inode_id INTEGER, state TEXT NOT NULL, payload TEXT NOT NULL,
                created_at TEXT NOT NULL);
            INSERT INTO meta VALUES ('schema_version', '1');
            INSERT INTO meta VALUES ('piece_size', '1048576');
            """
        )
        ts = "2026-01-01T00:00:00Z"
        conn.execute(
            "INSERT INTO inodes (id, parent_id, name, kind, size, created_at, updated_at) "
            "VALUES (1, NULL, '', 'dir', 0, ?, ?)", (ts, ts)
        )
        conn.execute(
            "INSERT INTO locations (id, path, status, capacity_bytes, created_at) "
            "VALUES ('loc1', ?, 'online', 1048576, ?)", (str(loc), ts)
        )
        data = b"old pool data"
        import hashlib
        pid = "piece1"
        (loc / ".cpartition" / "vault" / pid).write_bytes(data)
        conn.execute(
            "INSERT INTO inodes (id, parent_id, name, kind, size, created_at, updated_at) "
            "VALUES (2, 1, 'old.bin', 'file', ?, ?, ?)", (len(data), ts, ts)
        )
        conn.execute(
            "INSERT INTO pieces (id, inode_id, offset, length, location_id, sha256) "
            "VALUES (?, 2, 0, ?, 'loc1', ?)",
            (pid, len(data), hashlib.sha256(data).hexdigest()),
        )
        conn.commit()
        conn.close()

        store = CPartitionStore(str(pool))
        self.addCleanup(store.close)
        self.assertEqual(self.read_all(store, "old.bin"), data)
        self.assertEqual(store.stat("old.bin").copies, 1)
        self.assertTrue(store.verify("old.bin")["ok"])
        self.assertEqual(
            store.conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"],
            "6",
        )


class TestStage4b(StoreTestCase):
    def _pool(self, piece_size=1024, copies=1, cap_a=2 * MiB, cap_b=2 * MiB):
        store, loc_a, loc_b = self.make_store(piece_size=piece_size)
        store.set_default_copies(copies)
        a = store.add_location(str(loc_a), cap_a)
        b = store.add_location(str(loc_b), cap_b)
        return store, a, b, loc_a, loc_b

    def _copy_count(self, store, path):
        ico = store.stat(path)
        return store.conn.execute(
            "SELECT COUNT(*) AS n FROM piece_copies pc JOIN pieces p ON p.id = pc.piece_id "
            "WHERE p.inode_id = ?",
            (ico.id,),
        ).fetchone()["n"]

    def test_evacuate_capacity_file_then_remove_location(self):
        store, a, b, loc_a, loc_b = self._pool(cap_a=1 * MiB, cap_b=1 * MiB)
        data = os.urandom(5000)
        with store.open("f.bin", "wb") as f:
            f.write(data)
        report = store.evacuate_location(a.id)
        self.assertGreater(len(report["moved"]), 0)
        self.assertEqual(report["unmoved"], [])
        self.assertEqual(self.read_all(store, "f.bin"), data)
        self.assertTrue(store.verify("f.bin")["ok"])
        used_a = next(l for l in store.list_locations() if l["id"] == a.id)["used_bytes"]
        self.assertEqual(used_a, 0)
        store.remove_location(a.id)
        self.assertEqual(len(store.list_locations()), 1)
        self.assertEqual(self.read_all(store, "f.bin"), data)

    def test_evacuate_reports_no_space(self):
        store, a, b, loc_a, loc_b = self._pool(cap_a=1 * MiB, cap_b=1 * MiB)
        data = os.urandom(1536 * 1024)  # 1.5 MiB split over both locations
        with store.open("big.bin", "wb") as f:
            f.write(data)
        # Location B alone cannot hold everything from A and its own data.
        report = store.evacuate_location(a.id)
        self.assertGreater(len(report["unmoved"]), 0)
        self.assertEqual(self.read_all(store, "big.bin"), data)
        self.assertTrue(store.verify("big.bin")["ok"])
        # A still holds pieces, so removal is refused.
        with self.assertRaises(CPartitionError):
            store.remove_location(a.id)

    def test_evacuate_mirror_keeps_two_copies(self):
        store, a, b, loc_a, loc_b = self._pool(copies=2)
        # Add a third location for evacuation targets.
        loc_c = self.tmp / "loc_c"
        loc_c.mkdir()
        c = store.add_location(str(loc_c), 2 * MiB)
        data = os.urandom(4000)
        with store.open("m.bin", "wb") as f:
            f.write(data)
        report = store.evacuate_location(a.id)
        self.assertEqual(report["unmoved"], [])
        self.assertGreater(len(report["moved"]), 0)
        self.assertEqual(self.read_all(store, "m.bin"), data)
        self.assertTrue(store.verify("m.bin")["ok"])
        used_a = next(l for l in store.list_locations() if l["id"] == a.id)["used_bytes"]
        self.assertEqual(used_a, 0)
        self.assertEqual(self._copy_count(store, "m.bin"), 2 * 4)

    def test_poll_auto_repair_on_reconnect(self):
        store, a, b, loc_a, loc_b = self._pool(copies=2)
        data = os.urandom(2500)
        with store.open("m.bin", "wb") as f:
            f.write(data)
        ico = store.stat("m.bin")
        target = store.conn.execute(
            "SELECT pc.piece_id, l.path FROM piece_copies pc "
            "JOIN locations l ON l.id = pc.location_id "
            "JOIN pieces p ON p.id = pc.piece_id "
            "WHERE p.inode_id = ? AND pc.location_id = ? LIMIT 1",
            (ico.id, a.id),
        ).fetchone()
        moved = self.tmp / "loc_a_moved"
        os.rename(loc_a, moved)
        corrupt_path = os.path.join(moved, ".cpartition", "vault", target["piece_id"])
        with open(corrupt_path, "wb") as f:
            f.write(b"bad" * 10)
        self.assertEqual(store.poll_locations(), [{"location_id": a.id, "path": str(loc_a), "online": False}])

        os.rename(moved, loc_a)
        changed = store.poll_locations(auto_repair=True)
        self.assertEqual(changed, [{"location_id": a.id, "path": str(loc_a), "online": True}])
        self.assertIsNotNone(store.last_repair)
        self.assertTrue(store.verify("m.bin")["ok"])
        self.assertEqual(self.read_all(store, "m.bin"), data)

    def test_set_protection_up_and_down(self):
        store, a, b, loc_a, loc_b = self._pool(copies=1)
        data = os.urandom(5000)
        with store.open("p.bin", "wb") as f:
            f.write(data)
        self.assertEqual(store.stat("p.bin").copies, 1)

        report = store.set_protection("p.bin", 2)
        self.assertEqual(report["copies"], 2)
        self.assertGreater(len(report["repaired"]), 0)
        self.assertEqual(store.stat("p.bin").copies, 2)
        self.assertEqual(self._copy_count(store, "p.bin"), 2 * 5)
        self.assertTrue(store.verify("p.bin")["ok"])
        self.assertEqual(self.read_all(store, "p.bin"), data)

        # New writes use the new policy.
        with store.open("p.bin", "r+b") as f:
            f.seek(0)
            f.write(b"HEAD")
        expected = b"HEAD" + data[4:]
        self.assertEqual(self.read_all(store, "p.bin"), expected)
        self.assertTrue(store.verify("p.bin")["ok"])
        rows = store.conn.execute(
            "SELECT COUNT(DISTINCT pc.location_id) AS n FROM piece_copies pc "
            "JOIN pieces p ON p.id = pc.piece_id "
            "WHERE p.inode_id = ?",
            (store.stat("p.bin").id,),
        ).fetchone()["n"]
        self.assertEqual(rows, 2)

        report = store.set_protection("p.bin", 1)
        self.assertGreater(len(report["removed"]), 0)
        self.assertEqual(store.stat("p.bin").copies, 1)
        self.assertEqual(self.read_all(store, "p.bin"), expected)
        pieces = store.conn.execute(
            "SELECT COUNT(*) AS n FROM pieces p WHERE p.inode_id = ?",
            (store.stat("p.bin").id,),
        ).fetchone()["n"]
        self.assertEqual(
            store.conn.execute(
                "SELECT COUNT(*) AS n FROM piece_copies pc JOIN pieces p ON p.id = pc.piece_id "
                "WHERE p.inode_id = ?", (store.stat("p.bin").id,)
            ).fetchone()["n"],
            pieces,
        )

    def test_set_protection_up_fails_without_space(self):
        store, a, b, loc_a, loc_b = self._pool(copies=1, cap_a=1 * MiB, cap_b=1 * MiB)
        data = os.urandom(1400 * 1024)  # about 700 KiB on each side
        with store.open("p.bin", "wb") as f:
            f.write(data)
        with self.assertRaises(NotEnoughSpaceError):
            store.set_protection("p.bin", 2)
        self.assertEqual(store.stat("p.bin").copies, 1)
        self.assertEqual(self.read_all(store, "p.bin"), data)
        self.assertTrue(store.verify("p.bin")["ok"])

    def test_backup_metadata_writes_copies_to_online_locations(self):
        store, a, b, loc_a, loc_b = self._pool()
        with store.open("b.bin", "wb") as f:
            f.write(b"data")
        store.set_location_online(b.id, False)
        written = store.backup_metadata()
        self.assertEqual(len(written), 1)
        dst = loc_a / ".cpartition" / "metadata" / "pool.db"
        self.assertTrue(dst.is_file())
        self.assertEqual(written[0], str(dst))
        # The backup is a valid SQLite database with the pool rows.
        import sqlite3
        conn = sqlite3.connect(str(dst))
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM locations").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT name FROM inodes WHERE kind='file'").fetchone()[0], "b.bin")
        finally:
            conn.close()
        self.assertFalse(any(p.parent.name == "metadata" for p in loc_b.rglob("pool.db")))


class TestStage5(StoreTestCase):
    def _pool(self, piece_size=1024, copies=1, cap_a=2 * MiB, cap_b=2 * MiB):
        store, loc_a, loc_b = self.make_store(piece_size=piece_size)
        store.set_default_copies(copies)
        a = store.add_location(str(loc_a), cap_a)
        b = store.add_location(str(loc_b), cap_b)
        return store, a, b, loc_a, loc_b

    def test_probe_location_records_speed_and_cleans_temp(self):
        store, a, b, loc_a, loc_b = self._pool()
        result = store.probe_location(a.id, size_bytes=256 * 1024)
        self.assertGreater(result["write_mbps"], 0)
        self.assertGreater(result["read_mbps"], 0)
        loc = next(l for l in store.list_locations() if l["id"] == a.id)
        self.assertEqual(loc["write_mbps"], result["write_mbps"])
        self.assertEqual(loc["read_mbps"], result["read_mbps"])
        self.assertEqual(os.listdir(loc_a / ".cpartition" / "vault"), [])
        # Other location stays unmeasured.
        other = next(l for l in store.list_locations() if l["id"] == b.id)
        self.assertIsNone(other["write_mbps"])

    def test_fastest_policy_prefers_measured_speed(self):
        store, a, b, loc_a, loc_b = self._pool(cap_a=2 * MiB, cap_b=2 * MiB)
        store.set_location_speed(a.id, read_mbps=50, write_mbps=40)
        store.set_location_speed(b.id, read_mbps=500, write_mbps=400)
        store.set_allocation_policy("fastest")
        store.close()
        store = CPartitionStore(str(self.tmp / "pool"))
        self.addCleanup(store.close)
        self.assertEqual(store.allocation_policy, "fastest")

        data = os.urandom(5000)
        with store.open("fast.bin", "wb") as f:
            f.write(data)
        ico = store.stat("fast.bin")
        rows = store.conn.execute(
            "SELECT DISTINCT pc.location_id FROM piece_copies pc "
            "JOIN pieces p ON p.id = pc.piece_id WHERE p.inode_id = ?", (ico.id,)
        ).fetchall()
        self.assertEqual([r["location_id"] for r in rows], [b.id])
        self.assertEqual(self.read_all(store, "fast.bin"), data)
        self.assertTrue(store.verify("fast.bin")["ok"])

    def test_fastest_policy_falls_back_when_unmeasured(self):
        store, a, b, loc_a, loc_b = self._pool()
        store.set_allocation_policy("fastest")
        data = os.urandom(4096)
        with store.open("f.bin", "wb") as f:
            f.write(data)
        rows = store.conn.execute(
            "SELECT DISTINCT pc.location_id FROM piece_copies pc "
            "JOIN pieces p ON p.id = pc.piece_id JOIN inodes i ON i.id = p.inode_id "
            "WHERE i.name = 'f.bin'",
        ).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(self.read_all(store, "f.bin"), data)

    def test_rebalance_moves_copies_to_empty_location(self):
        store, loc_a, loc_b = self.make_store(piece_size=64 * 1024)
        a = store.add_location(str(loc_a), 2 * MiB)
        data = os.urandom(800 * 1024)
        with store.open("data.bin", "wb") as f:
            f.write(data)
        b = store.add_location(str(loc_b), 2 * MiB)
        used_before = {l["id"]: l["used_bytes"] for l in store.list_locations()}
        self.assertEqual(used_before[b.id], 0)

        report = store.rebalance()
        self.assertGreater(report["count"], 0)
        used_after = {l["id"]: l["used_bytes"] for l in store.list_locations()}
        self.assertGreater(used_after[b.id], 0)
        self.assertLess(used_after[a.id], used_before[a.id])
        self.assertEqual(sum(used_after.values()), len(data))
        self.assertEqual(self.read_all(store, "data.bin"), data)
        self.assertTrue(store.verify("data.bin")["ok"])

        # Running again changes nothing once the two sides are close.
        again = store.rebalance()
        self.assertEqual(again["count"], 0)

    def test_rebalance_keeps_mirror_copies_distinct(self):
        store, loc_a, loc_b = self.make_store(piece_size=64 * 1024)
        loc_c = self.tmp / "loc_c"
        loc_c.mkdir()
        store.set_default_copies(2)
        a = store.add_location(str(loc_a), 1 * MiB)
        b = store.add_location(str(loc_b), 1 * MiB)
        data = os.urandom(400 * 1024)
        with store.open("mir.bin", "wb") as f:
            f.write(data)
        store.add_location(str(loc_c), 2 * MiB)
        report = store.rebalance()
        self.assertGreater(report["count"], 0)
        self.assertEqual(self.read_all(store, "mir.bin"), data)
        self.assertTrue(store.verify("mir.bin")["ok"])
        ico = store.stat("mir.bin")
        rows = store.conn.execute(
            "SELECT pc.piece_id, COUNT(*) AS n, COUNT(DISTINCT pc.location_id) AS d "
            "FROM piece_copies pc JOIN pieces p ON p.id = pc.piece_id "
            "WHERE p.inode_id = ? GROUP BY pc.piece_id",
            (ico.id,),
        ).fetchall()
        for r in rows:
            self.assertEqual(r["d"], 2)
            self.assertLessEqual(r["n"], 2)


class TestStage5b(StoreTestCase):
    def _mirror_pool(self):
        store, loc_a, loc_b = self.make_store(piece_size=1024)
        store.set_default_copies(2)
        a = store.add_location(str(loc_a), 2 * MiB)
        b = store.add_location(str(loc_b), 2 * MiB)
        return store, a, b, loc_a, loc_b

    def test_orphan_duplicate_copy_is_removed_on_open(self):
        store, loc_a, loc_b = self.make_store(piece_size=1024)
        store.add_location(str(loc_a), 1 * MiB)
        store.add_location(str(loc_b), 1 * MiB)
        with store.open("f.bin", "wb") as f:
            f.write(os.urandom(3000))
        ico = store.stat("f.bin")
        row = store.conn.execute(
            "SELECT p.id, pc.location_id FROM pieces p JOIN piece_copies pc ON pc.piece_id = p.id "
            "WHERE p.inode_id = ? LIMIT 1",
            (ico.id,),
        ).fetchone()
        locs = store.list_locations()
        src_loc = next(l for l in locs if l["id"] == row["location_id"])
        other_loc = next(l for l in locs if l["id"] != row["location_id"])
        src_file = os.path.join(src_loc["path"], ".cpartition", "vault", row["id"])
        extra_file = os.path.join(other_loc["path"], ".cpartition", "vault", row["id"])
        # Duplicate the piece file into the other vault with no copy record.
        import shutil
        shutil.copy2(src_file, extra_file)
        self.assertTrue(os.path.isfile(src_file))
        store.close()

        reopened = CPartitionStore(str(self.tmp / "pool"))
        self.addCleanup(reopened.close)
        self.assertFalse(os.path.exists(extra_file))
        self.assertTrue(os.path.isfile(src_file))
        self.assertTrue(reopened.verify("f.bin")["ok"])

    def test_restore_metadata_from_backup(self):
        store, a, b, loc_a, loc_b = self._mirror_pool()
        data = os.urandom(2500)
        with store.open("keep.bin", "wb") as f:
            f.write(data)
        backups = store.backup_metadata()
        self.assertGreaterEqual(len(backups), 1)
        store.close()

        # Removing the live database needs a restore.
        pool_dir = self.tmp / "pool"
        live = pool_dir / ".cpartition" / "pool.db"
        os.remove(live)
        with self.assertRaises(ExistsError):
            # No database now, so force an existing target for the refusal test.
            live.write_bytes(b"not a pool")
            CPartitionStore.restore_metadata(str(pool_dir), backups[0])
        restored = CPartitionStore.restore_metadata(str(pool_dir), backups[0], overwrite=True)
        self.assertEqual(restored, str(live))

        reopened = CPartitionStore(str(pool_dir))
        self.addCleanup(reopened.close)
        self.assertEqual(self.read_all(reopened, "keep.bin"), data)
        self.assertTrue(reopened.verify("keep.bin")["ok"])

    def test_restore_metadata_rejects_bad_backup(self):
        bad = self.tmp / "bad.db"
        bad.write_bytes(b"not sqlite at all")
        with self.assertRaises(CPartitionError):
            CPartitionStore.restore_metadata(str(self.tmp / "pool2"), str(bad))
        with self.assertRaises(NotFoundError):
            CPartitionStore.restore_metadata(str(self.tmp / "pool2"), str(self.tmp / "nope.db"))

    def test_maintenance_worker_run_once(self):
        store, a, b, loc_a, loc_b = self._mirror_pool()
        data = os.urandom(2500)
        with store.open("m.bin", "wb") as f:
            f.write(data)
        # Corrupt the copy on location a while it is offline, then return it.
        ico = store.stat("m.bin")
        row = store.conn.execute(
            "SELECT pc.piece_id, pc.location_id, l.path FROM piece_copies pc "
            "JOIN locations l ON l.id = pc.location_id JOIN pieces p ON p.id = pc.piece_id "
            "WHERE p.inode_id = ? AND pc.location_id = ? LIMIT 1",
            (ico.id, a.id),
        ).fetchone()
        moved = self.tmp / "loc_a_moved"
        os.rename(loc_a, moved)
        store.poll_locations()  # baseline after offline
        with open(moved / ".cpartition" / "vault" / row["piece_id"], "wb") as f:
            f.write(b"bad" * 10)
        os.rename(moved, loc_a)

        worker = MaintenanceWorker(
            store,
            interval=0.05,
            auto_repair=True,
            backup=True,
            rebalance=True,
            probe_unmeasured=True,
            probe_bytes=64 * 1024,
        )
        report = worker.run_once()
        self.assertEqual(report["changes"],
                         [{"location_id": a.id, "path": str(loc_a), "online": True}])
        self.assertIsNotNone(report["repair"])
        self.assertEqual(len(report["backup"]), 2)
        self.assertIsNotNone(report["rebalance"])
        self.assertEqual(set(report["probed"].keys()), {a.id, b.id})
        self.assertTrue(store.verify("m.bin")["ok"])
        self.assertEqual(self.read_all(store, "m.bin"), data)

    def test_maintenance_worker_thread_starts_and_stops(self):
        store, a, b, loc_a, loc_b = self._mirror_pool()
        seen = []
        worker = MaintenanceWorker(
            store, interval=0.05, backup=True, probe_bytes=64 * 1024,
            on_report=lambda r: seen.append(r),
        )
        self.addCleanup(worker.stop)
        self.assertFalse(worker.running)
        worker.start()
        self.assertTrue(worker.running)
        deadline = 3.0
        import time as _time
        start = _time.monotonic()
        while not seen and _time.monotonic() - start < deadline:
            _time.sleep(0.02)
        self.assertGreaterEqual(len(seen), 1)
        self.assertGreaterEqual(len(seen[0]["backup"]), 1)
        worker.stop()
        self.assertFalse(worker.running)
        self.assertEqual(worker.errors, [])


class TestAutoRestore(StoreTestCase):
    def _pool_with_backup(self):
        store, loc_a, loc_b = self.make_store(piece_size=1024)
        a = store.add_location(str(loc_a), 2 * MiB)
        b = store.add_location(str(loc_b), 2 * MiB)
        data = os.urandom(2500)
        with store.open("f.bin", "wb") as f:
            f.write(data)
        backups = store.backup_metadata()
        self.assertEqual(len(backups), 2)
        manifest = self.tmp / "pool" / ".cpartition" / "backup_manifest.json"
        self.assertTrue(manifest.is_file())
        store.close()
        return a, b, data, backups

    def test_auto_restore_after_pool_db_deleted(self):
        a, b, data, backups = self._pool_with_backup()
        live = self.tmp / "pool" / ".cpartition" / "pool.db"
        os.remove(live)
        self.assertFalse(live.exists())
        store = CPartitionStore(str(self.tmp / "pool"))
        self.addCleanup(store.close)
        self.assertEqual(store.auto_restored_from, backups[0])
        self.assertEqual(self.read_all(store, "f.bin"), data)
        self.assertTrue(store.verify("f.bin")["ok"])

    def test_auto_restore_after_pool_db_corrupted(self):
        a, b, data, backups = self._pool_with_backup()
        live = self.tmp / "pool" / ".cpartition" / "pool.db"
        live.write_bytes(b"garbage, not sqlite")
        store = CPartitionStore(str(self.tmp / "pool"))
        self.addCleanup(store.close)
        self.assertEqual(store.auto_restored_from, backups[0])
        self.assertEqual(self.read_all(store, "f.bin"), data)
        # Damaged database is kept aside, not deleted.
        corrupt_copies = list(live.parent.glob("pool.db.corrupt.*"))
        self.assertEqual(len(corrupt_copies), 1)

    def test_corrupt_db_without_manifest_raises(self):
        store, loc_a, loc_b = self.make_store()
        store.add_location(str(loc_a), 1 * MiB)
        store.close()
        live = self.tmp / "pool" / ".cpartition" / "pool.db"
        live.write_bytes(b"broken" * 100)
        with self.assertRaises(CPartitionError):
            CPartitionStore(str(self.tmp / "pool"))
        # The damaged file is not replaced.
        self.assertEqual(live.read_bytes(), b"broken" * 100)

    def test_manifest_with_missing_backups_raises(self):
        a, b, data, backups = self._pool_with_backup()
        live = self.tmp / "pool" / ".cpartition" / "pool.db"
        os.remove(live)
        for path in backups:
            os.remove(path)
        with self.assertRaises(CPartitionError):
            CPartitionStore(str(self.tmp / "pool"))
        # It must not create a new empty pool database.
        self.assertFalse(live.exists())

    def test_auto_restore_falls_back_to_second_backup(self):
        a, b, data, backups = self._pool_with_backup()
        live = self.tmp / "pool" / ".cpartition" / "pool.db"
        os.remove(live)
        os.remove(backups[0])
        store = CPartitionStore(str(self.tmp / "pool"))
        self.addCleanup(store.close)
        self.assertEqual(store.auto_restored_from, backups[1])
        self.assertEqual(self.read_all(store, "f.bin"), data)


class TestStage5c(StoreTestCase):
    def test_detect_media_type_returns_known_value(self):
        from engine import detect_media_type
        self.assertIn(detect_media_type(self.tmp), {"ssd", "hdd", "unknown"})

    def test_location_media_type_is_stored_and_can_be_set(self):
        store, loc_a, loc_b = self.make_store()
        a = store.add_location(str(loc_a), 1 * MiB)
        store.add_location(str(loc_b), 1 * MiB)
        self.assertIn(a.media_type, {"ssd", "hdd", "unknown"})
        locs = store.list_locations()
        self.assertTrue(all("media_type" in l for l in locs))
        store.set_location_media_type(a.id, "ssd")
        loc = next(l for l in store.list_locations() if l["id"] == a.id)
        self.assertEqual(loc["media_type"], "ssd")
        with self.assertRaises(CPartitionError):
            store.set_location_media_type(a.id, "floppy")

    def test_speed_aware_rebalance_moves_to_faster_location(self):
        store, loc_a, loc_b = self.make_store(piece_size=64 * 1024)
        a = store.add_location(str(loc_a), 2 * MiB)
        b = store.add_location(str(loc_b), 2 * MiB)
        store.set_location_speed(a.id, read_mbps=10, write_mbps=10)
        store.set_location_speed(b.id, read_mbps=100, write_mbps=100)
        data = os.urandom(512 * 1024)
        with store.open("f.bin", "wb") as f:
            f.write(data)
        used_before = {l["id"]: l["used_bytes"] for l in store.list_locations()}
        self.assertGreater(used_before[a.id], 0)
        self.assertGreater(used_before[b.id], 0)

        report = store.rebalance(prefer_fast=True)
        self.assertGreater(report["count"], 0)
        self.assertTrue(any(m.get("reason") == "speed" for m in report["moved"]))
        used_after = {l["id"]: l["used_bytes"] for l in store.list_locations()}
        self.assertEqual(used_after[a.id], 0)
        self.assertEqual(used_after[b.id], len(data))
        self.assertEqual(self.read_all(store, "f.bin"), data)
        self.assertTrue(store.verify("f.bin")["ok"])

        # A second speed-aware pass finds nothing left to move.
        again = store.rebalance(prefer_fast=True)
        self.assertEqual(again["count"], 0)

    def test_speed_aware_rebalance_stops_when_fast_location_is_full(self):
        store, loc_a, loc_b = self.make_store(piece_size=64 * 1024)
        a = store.add_location(str(loc_a), 2 * MiB)
        data = os.urandom(800 * 1024)
        with store.open("f.bin", "wb") as f:
            f.write(data)
        b = store.add_location(str(loc_b), 300 * 1024)
        store.set_location_speed(a.id, read_mbps=10, write_mbps=10)
        store.set_location_speed(b.id, read_mbps=100, write_mbps=100)
        report = store.rebalance(prefer_fast=True)
        used_after = {l["id"]: l["used_bytes"] for l in store.list_locations()}
        self.assertGreater(used_after[b.id], 0)
        self.assertLessEqual(used_after[b.id], 300 * 1024)
        self.assertGreater(used_after[a.id], 0)
        self.assertEqual(sum(used_after.values()), len(data))
        self.assertEqual(self.read_all(store, "f.bin"), data)
        self.assertTrue(store.verify("f.bin")["ok"])
        self.assertGreater(report["count"], 0)


class TestStage5d(StoreTestCase):
    def test_probe_measures_random_speed_and_cleans_temp(self):
        store, loc_a, loc_b = self.make_store()
        a = store.add_location(str(loc_a), 2 * MiB)
        result = store.probe_location(a.id, size_bytes=64 * 1024, random_samples=10)
        for key in ("write_mbps", "read_mbps", "random_read_mbps", "random_write_mbps"):
            self.assertIn(key, result)
            self.assertGreater(result[key], 0)
        loc = next(l for l in store.list_locations() if l["id"] == a.id)
        self.assertEqual(loc["random_read_mbps"], result["random_read_mbps"])
        self.assertEqual(loc["random_write_mbps"], result["random_write_mbps"])
        self.assertEqual(os.listdir(loc_a / ".cpartition" / "vault"), [])

    def test_mirror_read_prefers_faster_measured_copy(self):
        store, loc_a, loc_b = self.make_store(piece_size=1024)
        store.set_default_copies(2)
        a = store.add_location(str(loc_a), 2 * MiB)
        b = store.add_location(str(loc_b), 2 * MiB)
        store.set_location_speed(a.id, read_mbps=10, write_mbps=10)
        store.set_location_speed(b.id, read_mbps=200, write_mbps=10)
        data = os.urandom(2500)
        with store.open("m.bin", "wb") as f:
            f.write(data)
        ico = store.stat("m.bin")
        piece = store.conn.execute(
            "SELECT * FROM pieces WHERE inode_id = ? ORDER BY offset LIMIT 1", (ico.id,)
        ).fetchone()
        ordered = store._ordered_copy_ids(piece["id"])
        self.assertEqual(ordered[0], b.id)
        self.assertEqual(set(ordered), {a.id, b.id})

        # Break the fast copy: the read must fall back to the slow copy.
        fast_path = loc_b / ".cpartition" / "vault" / piece["id"]
        with open(fast_path, "rb") as f:
            buf = bytearray(f.read())
        buf[0] ^= 0xFF
        with open(fast_path, "wb") as f:
            f.write(buf)
        self.assertEqual(self.read_all(store, "m.bin"), data)
        self.assertFalse(store.verify("m.bin")["ok"])

    def test_schema_columns_for_random_speed(self):
        store, loc_a, loc_b = self.make_store()
        a = store.add_location(str(loc_a), 1 * MiB)
        store.set_location_speed(a.id, random_read_mbps=12.5, random_write_mbps=7.5)
        loc = next(l for l in store.list_locations() if l["id"] == a.id)
        self.assertEqual(loc["random_read_mbps"], 12.5)
        self.assertEqual(loc["random_write_mbps"], 7.5)


class TestFailureDomainsAndRecovery(StoreTestCase):
    def test_detect_device_id_returns_none_or_string(self):
        from engine import detect_device_id
        value = detect_device_id(self.tmp)
        self.assertTrue(value is None or isinstance(value, str))

    def test_location_stores_device_id_and_can_be_set(self):
        store, loc_a, loc_b = self.make_store()
        a = store.add_location(str(loc_a), 1 * MiB)
        store.add_location(str(loc_b), 1 * MiB)
        locs = store.list_locations()
        self.assertTrue(all("device_id" in l for l in locs))
        store.set_location_failure_domain(a.id, "disk-A")
        loc = next(l for l in store.list_locations() if l["id"] == a.id)
        self.assertEqual(loc["device_id"], "disk-A")
        with self.assertRaises(CPartitionError):
            store.set_location_failure_domain(a.id, 123)

    def test_mirror_prefers_distinct_failure_domains(self):
        store, loc_a, loc_b = self.make_store(piece_size=1024)
        loc_c = self.tmp / "loc_c"
        loc_c.mkdir()
        store.set_default_copies(2)
        a = store.add_location(str(loc_a), 2 * MiB)
        b = store.add_location(str(loc_b), 2 * MiB)
        c = store.add_location(str(loc_c), 2 * MiB)
        store.set_location_failure_domain(a.id, "disk-1")
        store.set_location_failure_domain(b.id, "disk-1")
        store.set_location_failure_domain(c.id, "disk-2")
        data = os.urandom(5000)
        with store.open("m.bin", "wb") as f:
            f.write(data)
        ico = store.stat("m.bin")
        rows = store.conn.execute(
            "SELECT p.id AS piece_id, l.device_id FROM pieces p "
            "JOIN piece_copies pc ON pc.piece_id = p.id "
            "JOIN locations l ON l.id = pc.location_id "
            "WHERE p.inode_id = ?",
            (ico.id,),
        ).fetchall()
        by_piece = {}
        for r in rows:
            by_piece.setdefault(r["piece_id"], set()).add(r["device_id"])
        self.assertGreaterEqual(len(by_piece), 1)
        for domains in by_piece.values():
            self.assertEqual(domains, {"disk-1", "disk-2"})
        self.assertEqual(self.read_all(store, "m.bin"), data)
        self.assertTrue(store.verify("m.bin")["ok"])

    def test_mirror_falls_back_when_one_failure_domain(self):
        store, loc_a, loc_b = self.make_store(piece_size=1024)
        store.set_default_copies(2)
        a = store.add_location(str(loc_a), 2 * MiB)
        b = store.add_location(str(loc_b), 2 * MiB)
        store.set_location_failure_domain(a.id, "same-disk")
        store.set_location_failure_domain(b.id, "same-disk")
        data = os.urandom(3000)
        with store.open("m.bin", "wb") as f:
            f.write(data)
        self.assertEqual(self.read_all(store, "m.bin"), data)
        self.assertTrue(store.verify("m.bin")["ok"])

    def test_recover_pool_when_pool_folder_is_lost(self):
        import shutil as _shutil
        store, loc_a, loc_b = self.make_store(piece_size=1024)
        store.set_default_copies(2)
        store.add_location(str(loc_a), 2 * MiB)
        store.add_location(str(loc_b), 2 * MiB)
        data = os.urandom(2500)
        with store.open("m.bin", "wb") as f:
            f.write(data)
        backups = store.backup_metadata()
        self.assertEqual(len(backups), 2)
        store.close()
        _shutil.rmtree(self.tmp / "pool")
        self.assertFalse((self.tmp / "pool").exists())

        found = CPartitionStore.find_backups([str(self.tmp)])
        self.assertEqual(len(found), 2)

        new_pool = self.tmp / "pool_recovered"
        restored = CPartitionStore.recover_pool(str(new_pool), [str(self.tmp)])
        self.assertTrue(os.path.isfile(restored))
        reopened = CPartitionStore(str(new_pool))
        self.addCleanup(reopened.close)
        self.assertEqual(self.read_all(reopened, "m.bin"), data)
        self.assertTrue(reopened.verify("m.bin")["ok"])

    def test_find_backups_skips_invalid_and_recover_reports_none(self):
        fake = self.tmp / "fake" / ".cpartition" / "metadata"
        fake.mkdir(parents=True)
        (fake / "pool.db").write_bytes(b"broken backup")
        self.assertEqual(CPartitionStore.find_backups([str(self.tmp)]), [])
        with self.assertRaises(CPartitionError):
            CPartitionStore.recover_pool(str(self.tmp / "new_pool"), [str(self.tmp)])
        self.assertFalse((self.tmp / "new_pool").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)

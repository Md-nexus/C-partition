"""Stage 3 workload tests on the engine (no mount yet).

Each test checks correctness first, then prints time and speed.
Run: python3 -m unittest tests/test_workloads.py -v
"""

import hashlib
import os
import random
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path

from engine import CPartitionStore, NotEnoughSpaceError

MiB = 1024 * 1024
KiB = 1024


def timed(label, func):
    start = time.perf_counter()
    result = func()
    elapsed = time.perf_counter() - start
    return result, elapsed


class WorkloadTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cpartition_work_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def make_pool(self, piece_size, cap_a, cap_b, cache_bytes=0):
        loc_a = self.tmp / "loc_a"
        loc_b = self.tmp / "loc_b"
        loc_a.mkdir()
        loc_b.mkdir()
        store = CPartitionStore(
            str(self.tmp / "pool"),
            piece_size=piece_size,
            cache_bytes=cache_bytes,
        )
        self.addCleanup(store.close)
        store.add_location(str(loc_a), cap_a)
        store.add_location(str(loc_b), cap_b)
        return store, loc_a, loc_b

    @staticmethod
    def read_all(store, path):
        with store.open(path, "rb") as f:
            return f.read()


class TestWorkloads(WorkloadTestCase):
    def test_large_file_copy(self):
        size = 16 * MiB
        store, _, _ = self.make_pool(piece_size=MiB, cap_a=10 * MiB, cap_b=10 * MiB)
        data = os.urandom(size)

        def write():
            with store.open("big.bin", "wb") as f:
                f.write(data)

        _, w_time = timed("write", write)
        got, r_time = timed("read", lambda: self.read_all(store, "big.bin"))
        self.assertEqual(hashlib.sha256(got).hexdigest(), hashlib.sha256(data).hexdigest())
        self.assertEqual(store.stat("big.bin").size, size)
        self.assertTrue(store.verify("big.bin")["ok"])
        print(
            f"\n  large file {size // MiB} MiB: write {w_time:.2f}s "
            f"({size / MiB / w_time:.1f} MiB/s), read {r_time:.2f}s "
            f"({size / MiB / r_time:.1f} MiB/s)"
        )

    def test_in_place_patches(self):
        size = 4 * MiB
        store, _, _ = self.make_pool(piece_size=MiB, cap_a=8 * MiB, cap_b=8 * MiB)
        data = bytearray(os.urandom(size))
        with store.open("edit.bin", "wb") as f:
            f.write(data)

        rng = random.Random(42)
        patches = []
        for _ in range(50):
            off = rng.randrange(0, size - 64 * KiB)
            patch = rng.randbytes(64 * KiB)
            patches.append((off, patch))

        def apply():
            with store.open("edit.bin", "r+b") as f:
                for off, patch in patches:
                    f.seek(off)
                    f.write(patch)

        _, elapsed = timed("patch", apply)
        for off, patch in patches:
            data[off : off + len(patch)] = patch
        self.assertEqual(hashlib.sha256(self.read_all(store, "edit.bin")).digest(),
                         hashlib.sha256(bytes(data)).digest())
        self.assertTrue(store.verify("edit.bin")["ok"])
        pieces = store.conn.execute(
            "SELECT COUNT(*) AS n FROM pieces p JOIN inodes i ON i.id = p.inode_id "
            "WHERE i.name = 'edit.bin'"
        ).fetchone()["n"]
        print(f"\n  50 x 64 KiB patches on 4 MiB: {elapsed:.2f}s, {pieces} pieces")

    def test_seek_storm(self):
        size = 16 * MiB
        store, _, _ = self.make_pool(
            piece_size=MiB, cap_a=10 * MiB, cap_b=10 * MiB, cache_bytes=8 * MiB
        )
        data = os.urandom(size)
        with store.open("media.mkv", "wb") as f:
            f.write(data)

        rng = random.Random(7)
        reads = [(rng.randrange(0, size - 4 * KiB), 4 * KiB) for _ in range(500)]

        def run():
            with store.open("media.mkv", "rb") as f:
                for off, n in reads:
                    f.seek(off)
                    self.assertEqual(f.read(n), data[off : off + n])

        _, elapsed = timed("seek", run)
        print(f"\n  500 x 4 KiB random reads with 8 MiB cache: {elapsed:.2f}s")

    def test_many_small_files(self):
        store, _, _ = self.make_pool(piece_size=64 * KiB, cap_a=40 * MiB, cap_b=40 * MiB)
        for i in range(10):
            store.mkdir(f"dir{i}")
        payloads = {}

        def create():
            for i in range(300):
                path = f"dir{i % 10}/f{i}.bin"
                data = os.urandom(random.randrange(100, 8 * KiB))
                payloads[path] = data
                with store.open(path, "wb") as f:
                    f.write(data)

        _, create_time = timed("create", create)
        _, read_time = timed(
            "read", lambda: all(self.read_all(store, p) == d for p, d in payloads.items())
        )
        self.assertEqual(sum(len(store.listdir(f"dir{i}")) for i in range(10)), 300)

        def cleanup():
            for i in range(0, 300, 2):
                store.delete(f"dir{i % 10}/f{i}.bin")

        _, del_time = timed("delete", cleanup)
        self.assertEqual(sum(len(store.listdir(f"dir{i}")) for i in range(10)), 150)
        self.assertTrue(store.verify_all()["ok"])
        print(
            f"\n  300 small files: create {create_time:.2f}s, "
            f"read {read_time:.2f}s, delete half {del_time:.2f}s"
        )

    def test_concurrent_threads(self):
        store, _, _ = self.make_pool(piece_size=64 * KiB, cap_a=8 * MiB, cap_b=8 * MiB)
        shared = os.urandom(512 * KiB)
        with store.open("shared.bin", "wb") as f:
            f.write(shared)

        errors = []
        stop = threading.Event()

        def writer(tid):
            try:
                for it in range(5):
                    data = os.urandom(64 * KiB)
                    path = f"t{tid}_{it}.bin"
                    with store.open(path, "wb") as f:
                        f.write(data)
                    with store.open(path, "rb") as f:
                        self.assertEqual(f.read(), data)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        def reader():
            try:
                while not stop.is_set():
                    with store.open("shared.bin", "rb") as f:
                        self.assertEqual(f.read(), shared)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        reader_thread = threading.Thread(target=reader)
        reader_thread.start()
        writers = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
        start = time.perf_counter()
        for t in writers:
            t.start()
        for t in writers:
            t.join()
        elapsed = time.perf_counter() - start
        stop.set()
        reader_thread.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(store.listdir("/")), 21)  # 20 files + shared.bin
        self.assertTrue(store.verify_all()["ok"])
        print(f"\n  4 writer threads x 5 files + 1 reader thread: {elapsed:.2f}s")

    def test_fill_disk_then_free(self):
        store, _, _ = self.make_pool(piece_size=256 * KiB, cap_a=2 * MiB, cap_b=2 * MiB)
        with store.open("fill.bin", "wb") as f:
            f.write(os.urandom(3500 * KiB))
        self.assertTrue(store.verify("fill.bin")["ok"])
        self.assertLessEqual(
            store.capacity()["available_bytes"], 600 * KiB
        )

        with self.assertRaises(NotEnoughSpaceError):
            with store.open("more.bin", "wb") as f:
                f.write(b"x" * (1024 * KiB))
        self.assertEqual(store.stat("more.bin").size, 0)
        self.assertTrue(store.verify("fill.bin")["ok"])

        store.delete("fill.bin")
        store.delete("more.bin")
        self.assertGreaterEqual(store.capacity()["available_bytes"], 3500 * KiB)
        with store.open("again.bin", "wb") as f:
            f.write(os.urandom(2 * MiB))
        self.assertTrue(store.verify("again.bin")["ok"])
        print("\n  fill to full, reject, free, write again: ok")


if __name__ == "__main__":
    unittest.main(verbosity=2)

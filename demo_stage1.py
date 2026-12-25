"""Stage 1 demo: write one file across two locations and read it back.

Run from the repo root:

    python demo_stage1.py

The demo uses two local folders under ./demo_data and creates a 3 MB file.
Each location has a 2 MB cap, so the file cannot fit on either one alone.
"""

import os
import shutil

from engine import CPartitionStore

BASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "demo_data")
POOL = os.path.join(BASE, "pool")
LOC_A = os.path.join(BASE, "disk_a")
LOC_B = os.path.join(BASE, "disk_b")
MiB = 1024 * 1024


def main():
    if os.path.exists(BASE):
        shutil.rmtree(BASE)
    os.makedirs(LOC_A)
    os.makedirs(LOC_B)

    store = CPartitionStore(POOL, piece_size=512 * 1024)
    store.add_location(LOC_A, 2 * MiB)
    store.add_location(LOC_B, 2 * MiB)

    data = os.urandom(3 * MiB)
    store.mkdir("Videos")
    with store.open("Videos/Film.mkv", "wb") as f:
        f.write(data)

    cap = store.capacity()
    print("Virtual path: Videos/Film.mkv")
    print(f"File size:    {store.stat('Videos/Film.mkv').size} bytes")
    print(f"Assigned:     {cap['assigned_bytes']} bytes")
    print(f"Used:         {cap['used_bytes']} bytes")
    print(f"Available:    {cap['available_bytes']} bytes")
    for loc in cap["locations"]:
        print(f"  {loc['path']}: used {loc['used_bytes']} / {loc['capacity_bytes']}")

    with store.open("Videos/Film.mkv", "rb") as f:
        f.seek(1_000_000)
        part = f.read(100)
    got = data[1_000_000:1_000_100]
    print(f"Seek+read matches: {part == got}")

    with store.open("Videos/Film.mkv", "rb") as f:
        whole = f.read()
    print(f"Full read matches: {whole == data}")
    print(f"Verify: {store.verify('Videos/Film.mkv')['ok']}")

    store.close()


if __name__ == "__main__":
    main()

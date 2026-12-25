"""Guess whether a location sits on an SSD or an HDD.

Linux: reads the kernel rotational flag for the block device behind the
path (best matching mount point in /proc/mounts). Other systems, or any
error, return "unknown".
"""

import os


def _mounts_path_for(real_path):
    best_dev = None
    best_mount = None
    best_len = -1
    try:
        with open("/proc/mounts", "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError:
        return None, None
    for line in lines:
        parts = line.split()
        if len(parts) < 2:
            continue
        dev = parts[0]
        mount = parts[1].replace("\\040", " ")
        if real_path == mount or real_path.startswith(mount.rstrip("/") + "/"):
            if len(mount) > best_len:
                best_dev = dev
                best_mount = mount
                best_len = len(mount)
    return best_dev, best_mount


def detect_device_id(path):
    """Return a failure-domain id for the storage device behind a folder.

    Linux: the block disk name behind the mount point, for example
    "linux-sda" or "linux-nvme0n1". Partitions map to their parent disk.
    Windows: the drive letter, for example "win-C:". Otherwise None.
    """
    if os.name == "nt":
        drive = os.path.splitdrive(os.path.abspath(os.fspath(path)))[0]
        return ("win-" + drive.upper()) if drive else None
    try:
        real = os.path.realpath(os.fspath(path))
    except OSError:
        return None
    dev, _ = _mounts_path_for(real)
    if not dev or not dev.startswith("/dev/"):
        return None
    name = os.path.basename(dev)
    if not name:
        return None
    try:
        if os.path.exists(f"/sys/class/block/{name}/partition"):
            disk = os.path.basename(
                os.path.dirname(os.path.realpath(f"/sys/class/block/{name}"))
            )
        else:
            disk = name
    except OSError:
        return None
    if not disk:
        return None
    return "linux-" + disk


def detect_media_type(path):
    """Return "ssd", "hdd", or "unknown" for a folder path."""
    try:
        real = os.path.realpath(os.fspath(path))
    except OSError:
        return "unknown"
    dev, _ = _mounts_path_for(real)
    if not dev or not dev.startswith("/dev/"):
        return "unknown"
    name = os.path.basename(dev)
    if not name:
        return "unknown"
    candidates = [f"/sys/class/block/{name}/queue/rotational"]
    # A partition has no queue folder. Use its parent disk.
    sys_link = os.path.realpath(f"/sys/class/block/{name}")
    parent = os.path.basename(os.path.dirname(sys_link))
    if parent:
        candidates.append(f"/sys/block/{parent}/queue/rotational")
    for rot_path in candidates:
        try:
            with open(rot_path, "r", encoding="utf-8") as f:
                value = f.read().strip()
        except OSError:
            continue
        if value == "0":
            return "ssd"
        if value == "1":
            return "hdd"
    return "unknown"

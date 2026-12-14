"""Real ext4 transport controls for the retired, synthetic QEMU effect disk.

This is a host-side transport experiment, not evidence of Wine input delivery.
Only fixed, original synthetic receipts are written. No mounts or raw log export.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile

DISK_BYTES = 16 * 1024 * 1024
LIMIT = 4096
NONCE = "0123456789abcdef0123456789abcdef"
RECEIPT = "/userdata/target-oracle.json"
PAYLOAD = json.dumps({
    "schema": "wb.target-key-oracle/1", "nonce": NONCE, "closed": True,
    "unexpected": 0, "events": [[1, "F8", "down"], [2, "F8", "up"],
                               [3, "F9", "down"], [4, "F9", "up"]],
}, separators=(",", ":"), sort_keys=True).encode()


def require(condition):
    if not condition:
        raise ValueError("effect_transport_refused")


def identity(s):
    return (s.st_dev, s.st_ino, s.st_mode, s.st_nlink, s.st_size,
            s.st_mtime_ns, s.st_ctime_ns)


def debugfs(fd, command):
    result = subprocess.run(
        ["debugfs", "-R", command, f"/proc/self/fd/{fd}"],
        pass_fds=(fd,), capture_output=True, timeout=15, check=False,
        env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"},
    )
    require(result.returncode == 0 and 0 < len(result.stdout) <= LIMIT)
    require(not result.stderr or re.fullmatch(
        rb"debugfs [^\r\n]{1,120}\r?\n?", result.stderr) is not None)
    return result.stdout


def inode(fd, path, kind):
    data = debugfs(fd, "stat " + path)
    types = re.findall(rb"(?m)^Inode:[^\n]*?\bType:\s+(\w+)", data)
    # Anchor to the owner metadata line: debugfs also emits a fragment Size.
    sizes = re.findall(rb"(?m)^User:[^\n]*?\bSize:\s+([0-9]+)\s*$", data)
    links = re.findall(rb"(?m)^Links:\s+([0-9]+)\b", data)
    require(types == [kind] and len(sizes) == len(links) == 1)
    size, count = int(sizes[0]), int(links[0])
    if kind == b"regular":
        require(0 < size <= LIMIT and count == 1)
    else:
        require(0 < size <= DISK_BYTES and count >= 2)
    return size


def check_disk(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        before = os.fstat(fd)
        require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1
                and before.st_size == DISK_BYTES)
        inode(fd, "/userdata", b"directory")
        size = inode(fd, RECEIPT, b"regular")
        data = debugfs(fd, "cat " + RECEIPT)
        # Exact byte equality is a stronger oracle for this fixed transport
        # fixture than reusing the guest's receipt parser.
        require(len(data) == size and data == PAYLOAD)
        require(identity(before) == identity(os.fstat(fd)))
        require(identity(before) == identity(os.stat(path, follow_symlinks=False)))
    finally:
        os.close(fd)


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def build_case(directory, kind):
    root = directory / "root"
    user = root / "userdata"
    user.mkdir(parents=True)
    receipt = user / "target-oracle.json"
    if kind == "receipt_symlink":
        (user / "other.json").write_bytes(PAYLOAD)
        receipt.symlink_to("other.json")
    elif kind == "receipt_hardlink":
        receipt.write_bytes(PAYLOAD)
        os.link(receipt, user / "other.json")
    elif kind == "parent_symlink":
        user.rename(root / "other")
        (root / "other" / receipt.name).write_bytes(PAYLOAD)
        user.symlink_to("other", target_is_directory=True)
    elif kind == "missing":
        pass
    elif kind == "stale":
        receipt.write_bytes(PAYLOAD.replace(NONCE.encode(), b"f" * 32))
    elif kind == "truncated":
        receipt.write_bytes(PAYLOAD[:-1])
    elif kind == "oversized":
        receipt.write_bytes(b"x" * (LIMIT + 1))
    else:
        receipt.write_bytes(PAYLOAD)
    disk = directory / "effect.ext4"
    with disk.open("xb") as stream:
        stream.truncate(DISK_BYTES)
    result = subprocess.run(
        ["mke2fs", "-q", "-t", "ext4", "-F", "-d", str(root), str(disk)],
        capture_output=True, timeout=45, check=False,
        env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"},
    )
    require(result.returncode == 0)
    return disk


def main():
    cases = ("valid", "missing", "stale", "truncated", "oversized",
             "receipt_symlink", "receipt_hardlink", "parent_symlink",
             "disk_symlink", "disk_hardlink", "disk_wrong_size")
    with tempfile.TemporaryDirectory(prefix="wb-effect-control-") as work:
        for kind in cases:
            directory = Path(work) / kind
            directory.mkdir()
            disk = build_case(directory, kind)
            target = disk
            if kind == "disk_symlink":
                target = directory / "link.ext4"
                target.symlink_to(disk)
            elif kind == "disk_hardlink":
                target = directory / "link.ext4"
                os.link(disk, target)
            elif kind == "disk_wrong_size":
                with disk.open("r+b") as stream:
                    stream.truncate(DISK_BYTES - 1)
            before = sha(disk)
            rejected = False
            try:
                check_disk(target)
            except (OSError, ValueError):
                rejected = True
            if rejected != (kind != "valid") or sha(disk) != before:
                raise RuntimeError("WB_EFFECT_TRANSPORT failed case=" + kind)
            print("WB_EFFECT_TRANSPORT pass case=" + kind, flush=True)
    print("WB_EFFECT_TRANSPORT complete cases=" + str(len(cases)), flush=True)


if __name__ == "__main__":
    main()

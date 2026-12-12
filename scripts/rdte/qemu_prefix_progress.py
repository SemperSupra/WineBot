"""Project fixed observations for the dedicated fresh-prefix container."""

import json
import os
import re
import stat
import sys
from pathlib import Path

CGROUP = Path("/sys/fs/cgroup")
PROC = Path("/proc")
COUNTERS_UNAVAILABLE = ("unknown",) * 4
REGISTRY_HEADER = b"WINE REGISTRY Version 2\n"


def directory_present(path):
    try:
        return int(stat.S_ISDIR(path.lstat().st_mode))
    except OSError:
        return 0


def registry_present(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return 0
            return int(stream.read(len(REGISTRY_HEADER)) == REGISTRY_HEADER)
    except OSError:
        return 0


def file_milestones(prefix):
    drive = prefix / "drive_c"
    windows = drive / "windows"
    drive_present = directory_present(drive)
    system32_present = drive_present and directory_present(windows) and directory_present(windows / "system32")
    return drive_present, system32_present, registry_present(prefix / "system.reg"), registry_present(prefix / "user.reg")


def process_scope(pid, cid, proc=PROC, cgroups=CGROUP):
    process = proc / str(pid)
    fields = (process / "stat").read_text().rsplit(") ", 1)[1].split()
    if fields[0] in {"Z", "X", "x"}:
        raise ValueError("Workload process has exited")
    started = int(fields[19])
    memberships = (process / "cgroup").read_text().splitlines()
    if len(memberships) != 1 or not memberships[0].startswith("0::/"):
        raise ValueError("Expected cgroup v2 membership")
    scope = (cgroups / memberships[0][4:]).resolve(strict=True)
    if not scope.is_relative_to(cgroups) or scope.name not in {cid, f"docker-{cid}.scope"}:
        raise ValueError("Unexpected workload cgroup")
    identity = scope.stat()
    return scope, [pid, started, identity.st_dev, identity.st_ino]


def numeric(value):
    if not re.fullmatch(r"[0-9]{1,14}", value):
        raise ValueError("Invalid cgroup counter")
    return str(int(value))


def scoped_counters(pid, cid, pin, proc=PROC, cgroups=CGROUP):
    try:
        scope, identity = process_scope(pid, cid, proc, cgroups)
        if pin.exists() and json.loads(pin.read_text()) != identity:
            return COUNTERS_UNAVAILABLE
        cpu = dict(line.split() for line in (scope / "cpu.stat").read_text().splitlines())
        memory = (scope / "memory.current").read_text().strip()
        events = dict(line.split() for line in (scope / "memory.events").read_text().splitlines())
        values = tuple(numeric(value) for value in (cpu["usage_usec"], cpu["throttled_usec"], memory, events["oom_kill"]))
        if process_scope(pid, cid, proc, cgroups) != (scope, identity):
            return COUNTERS_UNAVAILABLE
        if not pin.exists():
            pin.write_text(json.dumps(identity))
        return values
    except (OSError, ValueError, IndexError, KeyError, RuntimeError):
        return COUNTERS_UNAVAILABLE


def main(argv):
    prefix, pin, cid, raw_pid, sample, elapsed = argv
    if not re.fullmatch(r"[0-9a-f]{64}", cid) or not re.fullmatch(r"[1-9][0-9]{0,9}", raw_pid):
        return 2
    if not re.fullmatch(r"[1-7]", sample) or not re.fullmatch(r"[0-9]{1,3}", elapsed):
        return 2
    drive, system32, system_reg, user_reg = file_milestones(Path(prefix))
    cpu, throttled, memory, oom = scoped_counters(int(raw_pid), cid, Path(pin))
    print(f"WB_PREFIX_PROGRESS sample={sample} elapsed_s={elapsed} drive_c={drive} system32={system32} "
          f"system_reg={system_reg} user_reg={user_reg} cpu_us={cpu} throttled_us={throttled} "
          f"memory_bytes={memory} oom_kills={oom}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

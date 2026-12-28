"""Read the effective cgroup v2 resource controls of the candidate container."""

import re
import sys
from pathlib import Path

CONTROLLER_BYTES = 4096


def read_control(root, name):
    with (root / name).open(encoding="ascii") as control:
        value = control.read(CONTROLLER_BYTES + 1)
    if len(value) > CONTROLLER_BYTES:
        raise ValueError("controller data too large")
    return value


def number(value):
    if re.fullmatch(r"[0-9]{1,20}", value) is None or int(value) > 2**64 - 1:
        raise ValueError("invalid controller count")
    return int(value)


def counters(root, name, keys):
    values = {}
    for line in read_control(root, name).splitlines():
        key, value = line.split()
        if re.fullmatch(r"[a-z][a-z0-9_]*", key) is None or key in values:
            raise ValueError("invalid controller key")
        values[key] = number(value)
    return tuple(values[key] for key in keys)


def snapshot(root, membership):
    if membership != "0::/\n":
        raise ValueError("candidate is outside its cgroup v2 namespace root")

    quota, period = map(number, read_control(root, "cpu.max").split())
    if period == 0 or quota != 2 * period:
        raise ValueError("candidate CPU limit changed")

    for control, expected in (
        ("memory.max", 3 * 1024**3),
        ("memory.swap.max", 0),
        ("pids.max", 512),
    ):
        if number(read_control(root, control).strip()) != expected:
            raise ValueError("candidate resource limit changed")

    memory = counters(root, "memory.events", ("max", "oom", "oom_kill"))
    pids = counters(root, "pids.events", ("max",))
    return quota, period, *memory, *pids


def main():
    try:
        membership = read_control(Path("/proc/self"), "cgroup")
        values = snapshot(Path("/sys/fs/cgroup"), membership)
    except (OSError, KeyError, ValueError):
        return 1
    # Caller keeps this fixed numeric record in memory for comparison.
    print(*values)
    return 0


if __name__ == "__main__":
    sys.exit(main())

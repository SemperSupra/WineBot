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
    if not directory_present(prefix):
        return 0, 0, 0, 0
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


PROCESS_LIMIT = 128
PROCESS_FIELDS = (
    "init", "server", "other", "init_ticks", "server_ticks", "other_ticks",
    "init_runnable", "init_sleeping", "init_blocked", "init_other",
    "init_wait_futex", "init_wait_child", "init_wait_timer", "init_wait_io", "init_wait_unknown",
    "setup", "setup_ticks", "services", "services_ticks",
    "setup_preinstall", "setup_defaultinstall", "setup_wow64install", "setup_unknown",
)
INIT_NAMES = {"wineboot", "wineboot.exe"}
SERVER_NAMES = {"wineserver", "wineserver64"}
# Fixed comm classes only; these are hints, not verified executable identities.
SETUP_NAMES = {"rundll32", "rundll32.exe"}
SERVICE_NAMES = {"services", "services.exe"}
WAIT_CLASSES = {
    "futex_wait_queue": "futex", "futex_wait": "futex",
    "do_wait": "child", "kernel_wait4": "child",
    "hrtimer_nanosleep": "timer", "do_nanosleep": "timer",
    "io_schedule": "io", "wait_on_page_bit_common": "io",
}


def process_ids(scope):
    with (scope / "cgroup.procs").open() as stream:
        raw = stream.read(8193)
    values = raw.splitlines()
    if len(raw) > 8192 or not 1 <= len(values) <= PROCESS_LIMIT:
        raise ValueError("Unbounded process census")
    if any(not re.fullmatch(r"[1-9][0-9]{0,9}", value) for value in values):
        raise ValueError("Invalid process identity")
    ids = sorted(map(int, values))
    if len(set(ids)) != len(ids):
        raise ValueError("Duplicate process identity")
    return ids


def process_snapshot(proc, pid, scope, cgroups):
    process = proc / str(pid)
    raw = (process / "stat").read_text()
    prefix, data = raw.rsplit(") ", 1)
    if not prefix.startswith(f"{pid} ("):
        raise ValueError("Unexpected process identity")
    name = prefix[len(f"{pid} ("):]
    fields = data.split()
    started = int(numeric(fields[19]))
    ticks = int(numeric(fields[11])) + int(numeric(fields[12]))
    membership = (process / "cgroup").read_text().splitlines()
    if len(membership) != 1 or not membership[0].startswith("0::/"):
        raise ValueError("Unexpected process membership")
    if (cgroups / membership[0][4:]).resolve(strict=True) != scope:
        raise ValueError("Foreign process scope")
    return started, name, fields[0], ticks


def setup_phase(process):
    # Project fixed tokens only; combined or rewritten argv stays unknown.
    try:
        with (process / "cmdline").open("rb") as stream:
            raw = stream.read(4097)
        if not raw or len(raw) > 4096 or not raw.endswith(b"\0"):
            return "unknown"
        args = raw[:-1].split(b"\0")
        phases = {b"PreInstall": "preinstall", b"DefaultInstall": "defaultinstall",
                  b"Wow64Install": "wow64install"}
        # Wine 11 build_argv reserves two entries for the Unix loader and
        # preloader. loader_exec can expose either or both before the PE argv.
        # Accept only these exact shapes; never scan arbitrary argv for tokens.
        def basename(value):
            return value.replace(b"\\", b"/").rsplit(b"/", 1)[-1]

        if not 5 <= len(args) <= 7:
            return "unknown"
        loaders = [basename(value) for value in args[:-5]]
        if loaders:
            if loaders[-1] not in {b"wine", b"wine64"}:
                return "unknown"
            if len(loaders) == 2 and loaders[0] != loaders[1] + b"-preloader":
                return "unknown"
        executable, entry, phase, mode, inf = args[-5:]
        if (basename(executable).lower() == b"rundll32.exe"
                and entry == b"setupapi,InstallHinfSection"
                and phase in phases and mode == b"128" and inf):
            return phases[phase]
        return "unknown"
    except OSError:
        return "unknown"


def scoped_processes(pid, cid, pin, proc=PROC, cgroups=CGROUP):
    try:
        scope, identity = process_scope(pid, cid, proc, cgroups)
        if not pin.exists() or json.loads(pin.read_text()) != identity:
            return None
        ids = process_ids(scope)
        if pid not in ids:
            return None
        values = dict.fromkeys(PROCESS_FIELDS, 0)
        births = {}
        for member in ids:
            started, name, state, ticks = process_snapshot(proc, member, scope, cgroups)
            births[member] = started
            group = "init" if name in INIT_NAMES else "server" if name in SERVER_NAMES else "other"
            values[group] += 1
            values[f"{group}_ticks"] += ticks
            # These disjoint classes are subsets of the existing other group.
            if group == "other":
                subgroup = "setup" if name in SETUP_NAMES else "services" if name in SERVICE_NAMES else None
                if subgroup is not None:
                    values[subgroup] += 1
                    values[f"{subgroup}_ticks"] += ticks
                    if subgroup == "setup":
                        phase = setup_phase(proc / str(member))
                        values[f"setup_{phase}"] += 1
            if group == "init":
                state_class = {"R": "runnable", "S": "sleeping", "D": "blocked"}.get(state, "other")
                values[f"init_{state_class}"] += 1
                wait_class = "unknown"
                if state in {"S", "D"}:
                    try:
                        wait = (proc / str(member) / "wchan").read_text().strip()
                        wait_class = WAIT_CLASSES.get(wait, "unknown")
                    except OSError:
                        pass
                values[f"init_wait_{wait_class}"] += 1
        if process_ids(scope) != ids or process_scope(pid, cid, proc, cgroups) != (scope, identity):
            return None
        for member in ids:
            if process_snapshot(proc, member, scope, cgroups)[0] != births[member]:
                return None
        return tuple(numeric(str(values[key])) for key in PROCESS_FIELDS)
    except (OSError, ValueError, IndexError, KeyError, RuntimeError):
        return None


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
    processes = scoped_processes(int(raw_pid), cid, Path(pin))
    details = "unavailable" if processes is None else " ".join(
        f"{key}={value}" for key, value in zip(PROCESS_FIELDS, processes)
    )
    print(f"WB_PREFIX_PROCESS sample={sample} {details}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

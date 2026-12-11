"""Bounded stock-QEMU TCG synthetic and Linux tracefs venue witnesses.

No networking, host device forwarding, image publication, Wine or connected CRE
qualification. Only fixed-stage diagnostics are emitted. Python stdlib.
"""
import gzip
import hashlib
import json
import lzma
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ASSEMBLY = r"""
.section .text
.align 4
.long 0x1badb002
.long 0
.long -0x1badb002
.global _start
.code32
_start:
    cli
    cld
    mov $0x3f9, %dx
    xor %al, %al
    out %al, %dx
    mov $0x3fb, %dx
    mov $0x80, %al
    out %al, %dx
    mov $0x3f8, %dx
    mov $1, %al
    out %al, %dx
    mov $0x3f9, %dx
    xor %al, %al
    out %al, %dx
    mov $0x3fb, %dx
    mov $3, %al
    out %al, %dx
    mov $0x3fc, %dx
    mov $3, %al
    out %al, %dx
    mov $marker, %esi
next_byte:
    lodsb
    test %al, %al
    jz idle
    mov %al, %bl
wait_tx:
    mov $0x3fd, %dx
    in %dx, %al
    test $0x20, %al
    jz wait_tx
    mov $0x3f8, %dx
    mov %bl, %al
    out %al, %dx
    jmp next_byte
idle:
    hlt
    jmp idle
marker:
    .asciz "WINEBOT_SYNTHETIC_BOOT_OK\n"
"""
MARKER = b"WINEBOT_SYNTHETIC_BOOT_OK\n"


def require(condition):
    if not condition:
        raise ValueError("witness assertion")


def wait_for(predicate, process, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        require(process.poll() is None)
        if predicate():
            return
        time.sleep(0.05)
    raise TimeoutError("witness deadline")


class QMP:
    def __init__(self, connection):
        self.stream = connection.makefile("rwb")
        self.number = 0
        require("QMP" in self.read())

    def read(self):
        raw = self.stream.readline(1024 * 1024)
        require(raw.endswith(b"\n"))
        obj = json.loads(raw)
        require(isinstance(obj, dict))
        return obj

    def command(self, name, arguments=None, expected_error=False):
        self.number += 1
        request = {"execute": name, "id": self.number}
        if arguments is not None:
            request["arguments"] = arguments
        self.stream.write(json.dumps(request).encode("ascii") + b"\n")
        self.stream.flush()
        # No unbounded event loop even if the emulator emits extra events.
        for _ in range(128):
            reply = self.read()
            if "event" in reply:
                continue
            require(reply.get("id") == self.number)
            if expected_error:
                require("error" in reply and "return" not in reply)
                return None
            require("return" in reply and "error" not in reply)
            return reply["return"]
        raise TimeoutError("QMP response limit")

    def close(self):
        self.stream.close()


def pci_devices(buses):
    for bus in buses:
        for device in bus.get("devices", []):
            yield device
            bridge = device.get("pci_bridge")
            if bridge:
                yield from pci_devices([bridge])


def witness():
    stage = "compile"
    process = None
    try:
        with tempfile.TemporaryDirectory(prefix="wb-qemu-") as directory:
            root = Path(directory)
            assembly = root / "guest.S"
            assembly.write_text(ASSEMBLY, encoding="ascii")
            subprocess.run(
                ["as", "--32", "-o", str(root / "guest.o"), str(assembly)],
                check=True, timeout=15, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            subprocess.run(
                ["ld", "-m", "elf_i386", "-nostdlib", "-Ttext=0x100000",
                 "-e", "_start", "-o", str(root / "guest.elf"), str(root / "guest.o")],
                check=True, timeout=15, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            stage = "launch"
            qmp_path = root / "qmp"
            serial = root / "serial"
            args = [
                "qemu-system-x86_64", "-no-user-config", "-nodefaults",
                "-machine", "q35,accel=tcg", "-cpu", "qemu64",
                "-m", "128M", "-smp", "1", "-display", "none",
                "-monitor", "none", "-nic", "none", "-no-reboot",
                "-serial", f"file:{serial}", "-qmp", f"unix:{qmp_path},server=on,wait=off",
                "-device", "VGA,id=display0",
                "-device", "qemu-xhci,id=usb0",
                "-device", "usb-kbd,bus=usb0.0,id=keyboard0",
                "-audiodev", "none,id=silent",
                "-device", "ich9-intel-hda,id=audio0",
                "-device", "hda-duplex,bus=audio0.0,audiodev=silent,id=codec0",
                "-kernel", str(root / "guest.elf"), "-S",
            ]
            process = subprocess.Popen(
                args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                wait_for(qmp_path.exists, process)
                stage = "qmp"
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                    connection.settimeout(5)
                    connection.connect(str(qmp_path))
                    qmp = QMP(connection)
                    try:
                        qmp.command("qmp_capabilities")
                        version = qmp.command("query-version")["qemu"]
                        require(all(type(version[k]) is int and version[k] >= 0
                                    for k in ("major", "minor", "micro")))
                        print("QEMU_VENUE version={major}.{minor}.{micro}".format(**version))
                        require(qmp.command("query-kvm")["enabled"] is False)
                        require(qmp.command("query-status")["running"] is False)
                        stage = "device_inventory"
                        pci = {item.get("qdev_id"): item for item in
                               pci_devices(qmp.command("query-pci"))}
                        require({"display0", "usb0", "audio0"} <= pci.keys())
                        expected_classes = {"display0": 0x03, "usb0": 0x0c, "audio0": 0x04}
                        for key, expected in expected_classes.items():
                            require(pci[key]["class_info"]["class"] >> 8 == expected)
                        peripherals = {item["name"] for item in
                                       qmp.command("qom-list", {"path": "/machine/peripheral"})}
                        require({"display0", "usb0", "keyboard0", "audio0", "codec0"} <= peripherals)
                        # Negative control: a nonexistent device may not acquire identity.
                        qmp.command("qom-list", {"path": "/machine/peripheral/wb-missing"},
                                    expected_error=True)
                        print("QEMU_VENUE stage=emulated_inventory result=pass pci=3 peripheral=5")
                        stage = "guest_boot"
                        qmp.command("cont")
                        require(qmp.command("query-status")["running"] is True)

                        def marker_seen():
                            if not serial.exists():
                                return False
                            with serial.open("rb") as handle:
                                return MARKER in handle.read(4096)

                        wait_for(marker_seen, process)
                        print("QEMU_VENUE stage=synthetic_serial_boot result=pass")
                        stage = "pause"
                        qmp.command("stop")
                        require(qmp.command("query-status")["running"] is False)
                        qmp.command("quit")
                    finally:
                        qmp.close()
                stage = "clean_exit"
                require(process.wait(timeout=10) == 0)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=10)
        require(not os.path.exists(directory))
        print("QEMU_VENUE stage=cleanup result=pass")
        print("QEMU_VENUE result=pass scope=synthetic_tcg_only hardware_ready=false")
        return 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print(f"QEMU_VENUE stage={stage} result=fail")
        return 1



# A separate real Linux boot witness. This is still stock QEMU, not CRE.
LINUX_INIT = b"""#!/bin/busybox sh
set -eu
b=/bin/busybox
stage=mount
trap 'echo WINEBOT_LINUX_GUEST_FAIL stage=$stage; /bin/busybox poweroff -f' EXIT
$b mount -t proc proc /proc
$b mount -t sysfs sysfs /sys
$b mount -t tracefs tracefs /sys/kernel/tracing
t=/sys/kernel/tracing
stage=trace
echo 0 > "$t/tracing_on"
echo 0 > "$t/events/enable"
echo > "$t/trace"
event="$t/events/sched/sched_process_exec/enable"
test -f "$event"
echo 0 > "$event"
echo 1 > "$t/tracing_on"
/bin/busybox true &
p=$!
wait "$p"
echo 0 > "$t/tracing_on"
echo WINEBOT_LINUX_BEGIN off pid=$p
$b cat "$t/trace"
echo WINEBOT_LINUX_END off
echo > "$t/trace"
echo 1 > "$event"
echo 1 > "$t/tracing_on"
/bin/busybox true &
p=$!
wait "$p"
echo 0 > "$t/tracing_on"
echo WINEBOT_LINUX_BEGIN on pid=$p
$b cat "$t/trace"
echo WINEBOT_LINUX_END on
echo 0 > "$event"
stage=cgroup
c=/sys/fs/cgroup
$b mount -t cgroup2 none "$c"
echo '+cpu +memory +pids' > "$c/cgroup.subtree_control"
g="$c/wb-witness"
$b mkdir "$g"
echo '50000 100000' > "$g/cpu.max"
echo 67108864 > "$g/memory.max"
echo 8 > "$g/pids.max"
/bin/busybox sleep 60 &
p=$!
echo "$p" > "$g/cgroup.procs"
echo WINEBOT_CGROUP_BEGIN pid=$p
echo "WINEBOT_CGROUP_CPU $($b cat "$g/cpu.max")"
echo "WINEBOT_CGROUP_MEMORY $($b cat "$g/memory.max")"
echo "WINEBOT_CGROUP_PIDS $($b cat "$g/pids.max")"
echo "WINEBOT_CGROUP_MEMBER $($b cat "$g/cgroup.procs")"
echo "WINEBOT_CGROUP_PROC $($b cat "/proc/$p/cgroup")"
$b kill "$p"
wait "$p" || :
echo "WINEBOT_CGROUP_RETIRED $($b grep '^populated ' "$g/cgroup.events")"
test -z "$($b cat "$g/cgroup.procs")"
$b rmdir "$g"
echo WINEBOT_CGROUP_END
stage=storage
$b mount -t devtmpfs devtmpfs /dev
for module in /modules/*.ko; do
    test -f "$module" || continue
    $b insmod "$module"
done
for attempt in 1 2 3 4 5 6 7 8 9 10; do
    test ! -b /dev/vda || break
    $b sleep 1
done
test -b /dev/vda
test "$($b cat /sys/block/vda/ro)" = 1
# A raw write to the dedicated synthetic read-only disk must fail.
if $b dd if=/dev/zero of=/dev/vda bs=512 count=1 2>/dev/null; then
    exit 1
fi
$b mkdir -p /lower /scratch /merged
$b mount -t ext4 -o ro,noload /dev/vda /lower
test -f /lower/payload
echo WINEBOT_STORAGE_BEGIN
echo "WINEBOT_STORAGE_RO $($b cat /sys/block/vda/ro)"
echo WINEBOT_STORAGE_WRITE refused
echo "WINEBOT_STORAGE_ORIGINAL $($b sha256sum /lower/payload | $b cut -d ' ' -f1)"
$b mount -t tmpfs -o size=16m tmpfs /scratch
$b mkdir /scratch/upper /scratch/work
$b mount -t overlay overlay -o lowerdir=/lower,upperdir=/scratch/upper,workdir=/scratch/work /merged
echo "WINEBOT_STORAGE_OVERLAY_BEFORE $($b sha256sum /merged/payload | $b cut -d ' ' -f1)"
echo 'winebot disposable overlay' > /merged/payload
echo "WINEBOT_STORAGE_OVERLAY_AFTER $($b sha256sum /merged/payload | $b cut -d ' ' -f1)"
echo "WINEBOT_STORAGE_LOWER_AFTER $($b sha256sum /lower/payload | $b cut -d ' ' -f1)"
$b umount /merged
$b umount /scratch
$b umount /lower
echo WINEBOT_STORAGE_END
echo WINEBOT_LINUX_KERNEL release=$($b uname -r)
echo WINEBOT_LINUX_GUEST_COMPLETE
trap - EXIT
exec /bin/busybox poweroff -f
"""


def initramfs(busybox, modules=(), init=LINUX_INIT):
    """Deterministic newc initramfs including console nodes, no host mknod."""
    archive = bytearray()

    def add(name, mode, data=b"", major=0, minor=0):
        encoded = name.encode("ascii") + b"\0"
        fields = (0, mode, 0, 0, 1, 0, len(data), 0, 0, major, minor, len(encoded), 0)
        archive.extend(b"070701" + "".join(f"{n:08x}" for n in fields).encode("ascii"))
        archive.extend(encoded)
        archive.extend(b"\0" * (-len(archive) % 4))
        archive.extend(data)
        archive.extend(b"\0" * (-len(archive) % 4))

    for directory in ("bin", "dev", "proc", "sys"):
        add(directory, 0o40755)
    add("dev/console", 0o20600, major=5, minor=1)
    add("dev/null", 0o20666, major=1, minor=3)
    add("bin/busybox", 0o100755, busybox)
    add("modules", 0o40755)
    for index, module in enumerate(modules):
        add(f"modules/{index:03d}.ko", 0o100644, module)
    add("init", 0o100755, init)
    add("TRAILER!!!", 0)
    return gzip.compress(bytes(archive), mtime=0)


STORAGE_PAYLOAD = b"winebot read-only transfer fixture\n"
STORAGE_OVERLAY = b"winebot disposable overlay\n"


def digest_bytes(data):
    return hashlib.sha256(data).hexdigest()


def storage_modules(release):
    """Use only the executing runner kernel's matching dependency order."""
    modules = []
    seen = set()
    module_root = Path("/lib/modules", release).resolve()
    for name in ("virtio_pci", "virtio_blk", "ext4", "overlay"):
        output = subprocess.check_output(
            ["modprobe", "--set-version", release, "--show-depends", name],
            text=True, timeout=20,
        )
        for line in output.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] == "builtin":
                continue
            require(len(parts) == 2 and parts[0] == "insmod")
            path = Path(parts[1]).resolve()
            require(path.is_relative_to(module_root) and path.is_file())
            if path in seen:
                continue
            seen.add(path)
            require(len(seen) <= 64 and 0 < path.stat().st_size <= 16 * 1024**2)
            if path.suffix == ".zst":
                data = subprocess.check_output(["zstd", "-dc", str(path)], timeout=20)
            elif path.suffix == ".xz":
                data = lzma.decompress(path.read_bytes())
            elif path.suffix == ".gz":
                data = gzip.decompress(path.read_bytes())
            else:
                require(path.suffix == ".ko")
                data = path.read_bytes()
            require(data.startswith(b"\x7fELF") and len(data) <= 16 * 1024**2)
            modules.append(data)
            print(f"WINEBOT_STORAGE module={path.name} sha256={digest_bytes(data)}")
    require(sum(map(len, modules)) <= 64 * 1024**2)
    return modules


def verify_storage_serial(lines, previous_end, complete):
    receipt = [(i, line) for i, line in enumerate(lines)
               if line.startswith("WINEBOT_STORAGE_")]
    original = digest_bytes(STORAGE_PAYLOAD)
    changed = digest_bytes(STORAGE_OVERLAY)
    require(len(receipt) == 8)
    require(previous_end < receipt[0][0] < receipt[-1][0] < complete)
    require([line for _, line in receipt] == [
        "WINEBOT_STORAGE_BEGIN",
        "WINEBOT_STORAGE_RO 1",
        "WINEBOT_STORAGE_WRITE refused",
        f"WINEBOT_STORAGE_ORIGINAL {original}",
        f"WINEBOT_STORAGE_OVERLAY_BEFORE {original}",
        f"WINEBOT_STORAGE_OVERLAY_AFTER {changed}",
        f"WINEBOT_STORAGE_LOWER_AFTER {original}",
        "WINEBOT_STORAGE_END",
    ])


def verify_linux_serial(raw, release):
    """Validate guest-produced trace records outside the guest; no raw export."""
    lines = raw.decode("ascii", errors="replace").splitlines()
    require(lines.count("WINEBOT_LINUX_GUEST_COMPLETE") == 1)
    require(lines.count(f"WINEBOT_LINUX_KERNEL release={release}") == 1)
    require(not any("WINEBOT_LINUX_GUEST_FAIL" in line for line in lines))
    previous_end = -1
    for mode in ("off", "on"):
        start_pattern = re.compile(rf"WINEBOT_LINUX_BEGIN {mode} pid=([1-9][0-9]*)")
        starts = [(i, start_pattern.fullmatch(line)) for i, line in enumerate(lines)]
        starts = [(i, match) for i, match in starts if match is not None]
        ends = [i for i, line in enumerate(lines) if line == f"WINEBOT_LINUX_END {mode}"]
        require(len(starts) == 1 and len(ends) == 1)
        start, match = starts[0]
        end = ends[0]
        require(previous_end < start < end)
        previous_end = end
        event = re.compile(
            rf"sched_process_exec:\s+filename=/bin/busybox\s+pid={match.group(1)}(?:\s|$)"
        )
        trace = lines[start + 1:end]
        stats = [re.search(r"entries-in-buffer/entries-written:\s*(\d+)/(\d+)", line)
                 for line in trace]
        stats = [match for match in stats if match is not None]
        require(len(stats) == 1 and stats[0].group(1) == stats[0].group(2))
        count = sum(event.search(line) is not None for line in trace)
        exec_count = sum("sched_process_exec:" in line for line in trace)
        expected = 0 if mode == "off" else 1
        require(count == expected and exec_count == expected)
        require(int(stats[0].group(1)) == expected)
    complete = lines.index("WINEBOT_LINUX_GUEST_COMPLETE")
    verify_cgroup_serial(lines, previous_end, complete)
    verify_storage_serial(lines, lines.index("WINEBOT_CGROUP_END"), complete)


def verify_cgroup_serial(lines, previous_end, complete):
    """Match actual leaf readbacks and process identity; no stress/host claim."""
    receipt = [(i, line) for i, line in enumerate(lines)
               if line.startswith("WINEBOT_CGROUP_")]
    require(len(receipt) == 8)
    require(previous_end < receipt[0][0] < receipt[-1][0] < complete)
    match = re.fullmatch(r"WINEBOT_CGROUP_BEGIN pid=([1-9][0-9]*)", receipt[0][1])
    require(match is not None)
    pid = match.group(1)
    require([line for _, line in receipt[1:]] == [
        "WINEBOT_CGROUP_CPU 50000 100000",
        "WINEBOT_CGROUP_MEMORY 67108864",
        "WINEBOT_CGROUP_PIDS 8",
        f"WINEBOT_CGROUP_MEMBER {pid}",
        "WINEBOT_CGROUP_PROC 0::/wb-witness",
        "WINEBOT_CGROUP_RETIRED populated 0",
        "WINEBOT_CGROUP_END",
    ])


def linux_witness(kernel, config, busybox, release):
    stage = "inputs"
    process = None
    try:
        require(re.fullmatch(r"[A-Za-z0-9._+-]{1,128}", release) is not None)
        config_text = config.read_text(encoding="ascii")
        for flag in ("CONFIG_TRACING", "CONFIG_FTRACE", "CONFIG_TRACEPOINTS",
                     "CONFIG_EVENT_TRACING", "CONFIG_BLK_DEV_INITRD",
                     "CONFIG_CGROUPS", "CONFIG_CFS_BANDWIDTH", "CONFIG_MEMCG",
                     "CONFIG_CGROUP_PIDS"):
            require(f"{flag}=y" in config_text.splitlines())
        qemu = shutil.which("qemu-system-x86_64")
        require(qemu is not None)
        with tempfile.TemporaryDirectory(prefix="wb-linux-") as directory:
            root = Path(directory)
            archive = root / "initramfs.gz"
            require(0 < busybox.stat().st_size <= 8 * 1024 * 1024)
            stage = "storage_inputs"
            modules = storage_modules(release)
            archive.write_bytes(initramfs(busybox.read_bytes(), modules))
            payload = root / "payload-dir"
            payload.mkdir()
            (payload / "payload").write_bytes(STORAGE_PAYLOAD)
            disk = root / "transfer.ext4"
            with disk.open("wb") as stream:
                stream.truncate(16 * 1024**2)
            subprocess.run(
                ["mke2fs", "-q", "-t", "ext4", "-F", "-d", str(payload), str(disk)],
                check=True, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            disk_digest = digest_bytes(disk.read_bytes())
            print(f"WINEBOT_STORAGE disk_sha256={disk_digest} bytes={disk.stat().st_size}")
            for label, path in (("kernel", kernel), ("config", config),
                                ("busybox", busybox), ("initramfs", archive),
                                ("qemu", Path(qemu))):
                require(0 < path.stat().st_size <= 128 * 1024 * 1024)
                print(f"WINEBOT_LINUX input={label} sha256={hashlib.sha256(path.read_bytes()).hexdigest()}")
            stage = "launch"
            serial = root / "serial"
            qmp_path = root / "qmp"
            process = subprocess.Popen(
                [qemu, "-no-user-config", "-nodefaults", "-machine", "q35,accel=tcg",
                 "-cpu", "max", "-m", "1024M", "-smp", "1", "-display", "none",
                 "-monitor", "none", "-nic", "none", "-no-reboot", "-S",
                 "-serial", f"file:{serial}", "-qmp", f"unix:{qmp_path},server=on,wait=off",
                 "-drive", f"file={disk},format=raw,if=none,id=transfer,readonly=on",
                 "-device", "virtio-blk-pci,drive=transfer",
                 "-kernel", str(kernel), "-initrd", str(archive),
                 "-append", "console=ttyS0,115200 rdinit=/init panic=1 quiet loglevel=3"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            try:
                wait_for(qmp_path.exists, process)
                stage = "qmp"
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                    connection.settimeout(5)
                    connection.connect(str(qmp_path))
                    qmp = QMP(connection)
                    try:
                        qmp.command("qmp_capabilities")
                        version = qmp.command("query-version")["qemu"]
                        require(all(type(version[k]) is int and version[k] >= 0
                                    for k in ("major", "minor", "micro")))
                        require(qmp.command("query-kvm")["enabled"] is False)
                        require(qmp.command("query-status")["running"] is False)
                        qmp.command("cont")
                        require(qmp.command("query-status")["running"] is True)
                        print("WINEBOT_LINUX stage=qmp_running result=pass mode=tcg "
                              "version={major}.{minor}.{micro}".format(**version))
                        stage = "guest_shutdown"
                        connection.settimeout(150)
                        for _ in range(128):
                            event = qmp.read()
                            if event.get("event") == "SHUTDOWN":
                                data = event.get("data", {})
                                require(data.get("guest") is True
                                        and data.get("reason") == "guest-shutdown")
                                print("WINEBOT_LINUX stage=guest_shutdown result=pass")
                                break
                        else:
                            raise TimeoutError("shutdown event limit")
                    finally:
                        qmp.close()
                stage = "guest_exit"
                require(process.wait(timeout=150) == 0)
                stage = "trace_oracle"
                require(0 < serial.stat().st_size <= 2 * 1024 * 1024)
                verify_linux_serial(serial.read_bytes(), release)
                print(f"WINEBOT_LINUX stage=trace_oracle result=pass release={release} off=0 on=1")
                print("WINEBOT_LINUX stage=cgroup_leaf result=pass controllers=cpu,memory,pids retired=true")
                stage = "storage_host_oracle"
                require(digest_bytes(disk.read_bytes()) == disk_digest)
                print("WINEBOT_STORAGE stage=guest_read_only_overlay result=pass host_disk_unchanged=true")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=10)
        require(not os.path.exists(directory))
        print("WINEBOT_LINUX stage=retirement result=pass")
        print("WINEBOT_LINUX result=pass scope=stock_qemu_linux_tracefs_cgroup_storage wine=false cre=false")
        return 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print(f"WINEBOT_LINUX stage={stage} result=fail")
        return 1



def linux_self_test():
    good = (
        b"WINEBOT_LINUX_BEGIN off pid=5\n"
        b"# entries-in-buffer/entries-written: 0/0   #P:1\n"
        b"WINEBOT_LINUX_END off\n"
        b"WINEBOT_LINUX_BEGIN on pid=6\n"
        b"# entries-in-buffer/entries-written: 1/1   #P:1\n"
        b"busybox-6 [000] ... 1.0: sched_process_exec: filename=/bin/busybox pid=6 old_pid=6\n"
        b"WINEBOT_LINUX_END on\n"
        b"WINEBOT_CGROUP_BEGIN pid=7\n"
        b"WINEBOT_CGROUP_CPU 50000 100000\n"
        b"WINEBOT_CGROUP_MEMORY 67108864\n"
        b"WINEBOT_CGROUP_PIDS 8\n"
        b"WINEBOT_CGROUP_MEMBER 7\n"
        b"WINEBOT_CGROUP_PROC 0::/wb-witness\n"
        b"WINEBOT_CGROUP_RETIRED populated 0\n"
        b"WINEBOT_CGROUP_END\n"
        b"WINEBOT_STORAGE_BEGIN\n"
        b"WINEBOT_STORAGE_RO 1\n"
        b"WINEBOT_STORAGE_WRITE refused\n"
        + f"WINEBOT_STORAGE_ORIGINAL {digest_bytes(STORAGE_PAYLOAD)}\n".encode()
        + f"WINEBOT_STORAGE_OVERLAY_BEFORE {digest_bytes(STORAGE_PAYLOAD)}\n".encode()
        + f"WINEBOT_STORAGE_OVERLAY_AFTER {digest_bytes(STORAGE_OVERLAY)}\n".encode()
        + f"WINEBOT_STORAGE_LOWER_AFTER {digest_bytes(STORAGE_PAYLOAD)}\n".encode()
        + b"WINEBOT_STORAGE_END\n"
        b"WINEBOT_LINUX_KERNEL release=fixture\n"
        b"WINEBOT_LINUX_GUEST_COMPLETE\n"
    )
    verify_linux_serial(good, "fixture")
    negatives = (
        good.replace(b"pid=6 old_pid", b"pid=7 old_pid"),
        good.replace(b"1/1", b"1/2"),
        good.replace(b"1/1", b"0/0"),
        good.replace(b"0/0", b"1/1"),
        good.replace(b"WINEBOT_LINUX_END off", b"WINEBOT_LINUX_END on"),
        good.replace(b"release=fixture", b"release=other"),
        good.replace(b"pid=5\n", b"pid=5\nsched_process_exec: filename=/bin/busybox pid=5\n"),
        good + b"WINEBOT_LINUX_GUEST_COMPLETE\n",
        good + b"WINEBOT_LINUX_GUEST_FAIL stage=trace\n",
        good.replace(b"50000 100000", b"max 100000"),
        good.replace(b"MEMORY 67108864", b"MEMORY max"),
        good.replace(b"PIDS 8", b"PIDS 9"),
        good.replace(b"MEMBER 7", b"MEMBER 8"),
        good.replace(b"0::/wb-witness", b"0::/"),
        good.replace(b"populated 0", b"populated 1"),
        good.replace(b"WINEBOT_CGROUP_END\n", b""),
        good.replace(b"WINEBOT_CGROUP_END\n", b"WINEBOT_CGROUP_END\nWINEBOT_CGROUP_END\n"),
        good.replace(b"WINEBOT_STORAGE_RO 1", b"WINEBOT_STORAGE_RO 0"),
        good.replace(b"WINEBOT_STORAGE_WRITE refused", b"WINEBOT_STORAGE_WRITE allowed"),
        good.replace(f"WINEBOT_STORAGE_OVERLAY_AFTER {digest_bytes(STORAGE_OVERLAY)}".encode(),
                     f"WINEBOT_STORAGE_OVERLAY_AFTER {digest_bytes(STORAGE_PAYLOAD)}".encode()),
        good.replace(f"WINEBOT_STORAGE_LOWER_AFTER {digest_bytes(STORAGE_PAYLOAD)}".encode(),
                     f"WINEBOT_STORAGE_LOWER_AFTER {digest_bytes(STORAGE_OVERLAY)}".encode()),
        good.replace(b"WINEBOT_STORAGE_END\n", b""),
    )
    for bad in negatives:
        require(bad != good)
        try:
            verify_linux_serial(bad, "fixture")
        except ValueError:
            continue
        raise ValueError("invalid Linux receipt accepted")
    packed = initramfs(b"fixture")
    require(packed == initramfs(b"fixture"))
    unpacked = gzip.decompress(packed)
    require(unpacked.startswith(b"070701") and b"TRAILER!!!\0" in unpacked)
    print("WINEBOT_LINUX self_test=pass positive=1 negative=22 deterministic_archive=pass")
    return 0



def verify_transfer_bytes(archive, digest, size):
    """Check a same-job expected digest before loading from a read-only mount."""
    require(re.fullmatch(r"[0-9a-f]{64}", digest) is not None)
    require(type(size) is int and 0 < size <= 16 * 1024**3)
    require(archive.is_file() and not archive.is_symlink())
    hasher = hashlib.sha256()
    count = 0
    with archive.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            count += len(block)
            require(count <= size)
            hasher.update(block)
    require(count == size and hasher.hexdigest() == digest)


def verify_loaded_image(receipt, image, source):
    """Verify actual docker image inspect output after load, not a tag."""
    require(re.fullmatch(r"sha256:[0-9a-f]{64}", image) is not None)
    require(re.fullmatch(r"[0-9a-f]{40}", source) is not None)
    require(isinstance(receipt, list) and len(receipt) == 1)
    item = receipt[0]
    require(isinstance(item, dict) and item.get("Id") == image)
    require(item.get("Os") == "linux" and item.get("Architecture") == "amd64")
    config = item.get("Config")
    require(isinstance(config, dict))
    labels, env = config.get("Labels"), config.get("Env")
    require(isinstance(labels, dict) and isinstance(env, list))
    require(all(isinstance(entry, str) for entry in env))
    require(labels.get("org.opencontainers.image.revision") == source)
    require(labels.get("io.winebot.runtime_mode") == "instrumented")
    require([entry for entry in env if entry.startswith("WINEBOT_RUNTIME_MODE=")]
            == ["WINEBOT_RUNTIME_MODE=instrumented"])
    require([entry for entry in env if entry.startswith("WINEBOT_SOURCE_REVISION=")]
            == [f"WINEBOT_SOURCE_REVISION={source}"])


def transfer_self_test():
    """Synthetic negative controls only; no Docker, image load or guest run."""
    image, source = "sha256:" + "a" * 64, "b" * 40
    good = [{"Id": image, "Os": "linux", "Architecture": "amd64", "Config": {
        "Labels": {"org.opencontainers.image.revision": source,
                   "io.winebot.runtime_mode": "instrumented"},
        "Env": ["WINEBOT_RUNTIME_MODE=instrumented", f"WINEBOT_SOURCE_REVISION={source}"]}}]
    verify_loaded_image(good, image, source)
    invalid = [[], good + good]
    for key, value in (("Id", "sha256:" + "c" * 64), ("Architecture", "arm64"), ("Os", "windows")):
        invalid.append([{**good[0], key: value}])
    for key, value in (("org.opencontainers.image.revision", "c" * 40),
                       ("io.winebot.runtime_mode", "runtime")):
        bad = json.loads(json.dumps(good))
        bad[0]["Config"]["Labels"][key] = value
        invalid.append(bad)
    bad = json.loads(json.dumps(good))
    bad[0]["Config"]["Env"].append("WINEBOT_RUNTIME_MODE=runtime")
    invalid.append(bad)
    bad = json.loads(json.dumps(good))
    bad[0]["Config"]["Env"].pop()
    invalid.append(bad)
    for receipt in invalid:
        try:
            verify_loaded_image(receipt, image, source)
        except ValueError:
            continue
        raise ValueError("invalid image identity accepted")
    with tempfile.TemporaryDirectory(prefix="wb-transfer-") as directory:
        archive = Path(directory) / "fixture"
        data = b"synthetic transfer fixture"
        archive.write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        verify_transfer_bytes(archive, digest, len(data))
        for wanted, size in (("0" * 64, len(data)), (digest, len(data) - 1),
                             (digest, len(data) + 1), (digest, 0), (digest, 16 * 1024**3 + 1)):
            try:
                verify_transfer_bytes(archive, wanted, size)
            except ValueError:
                continue
            raise ValueError("invalid transfer accepted")
        link = archive.with_name("link")
        link.symlink_to(archive)
        try:
            verify_transfer_bytes(link, digest, len(data))
        except ValueError:
            pass
        else:
            raise ValueError("symlink accepted")
    print("WINEBOT_V2 transfer_self_test=pass positive=2 negative=15 scope=synthetic_only")


def transfer_cli(args):
    """The trusted caller must hold the transfer disk read-only and expectations separately."""
    stage = "arguments"
    try:
        if len(args) == 4 and args[0] == "--verify-transfer-bytes":
            stage = "archive_bytes"
            require(re.fullmatch(r"[1-9][0-9]{0,10}", args[3]) is not None)
            verify_transfer_bytes(Path(args[1]), args[2], int(args[3]))
        elif len(args) == 4 and args[0] == "--verify-loaded-image":
            stage = "loaded_identity"
            receipt = Path(args[1])
            require(receipt.is_file() and not receipt.is_symlink())
            with receipt.open("rb") as stream:
                raw = stream.read(1024 * 1024 + 1)
            require(0 < len(raw) <= 1024 * 1024)
            verify_loaded_image(json.loads(raw), args[2], args[3])
        else:
            return 2
        print(f"WINEBOT_V2 stage={stage} result=pass scope=identity_only")
        return 0
    except (OSError, ValueError, TypeError):
        print(f"WINEBOT_V2 stage={stage} result=fail")
        return 1


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        transfer_self_test()
        sys.exit(linux_self_test())
    if len(sys.argv) > 1 and sys.argv[1] in ("--verify-transfer-bytes", "--verify-loaded-image"):
        sys.exit(transfer_cli(sys.argv[1:]))
    if len(sys.argv) == 1:
        sys.exit(witness())
    if len(sys.argv) == 6 and sys.argv[1] == "--linux":
        sys.exit(linux_witness(*(Path(arg) for arg in sys.argv[2:5]), sys.argv[5]))
    sys.exit(2)

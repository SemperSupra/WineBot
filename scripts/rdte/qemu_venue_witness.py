"""Bounded stock-QEMU TCG synthetic and Linux tracefs venue witnesses.

No networking, host device forwarding, image publication, Wine or connected CRE
qualification. Only fixed-stage diagnostics are emitted. Python stdlib.
"""
import gzip
import hashlib
import json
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
echo WINEBOT_LINUX_KERNEL release=$($b uname -r)
echo WINEBOT_LINUX_GUEST_COMPLETE
trap - EXIT
exec /bin/busybox poweroff -f
"""


def initramfs(busybox):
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
    add("init", 0o100755, LINUX_INIT)
    add("TRAILER!!!", 0)
    return gzip.compress(bytes(archive), mtime=0)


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
    require(previous_end < lines.index("WINEBOT_LINUX_GUEST_COMPLETE"))


def linux_witness(kernel, config, busybox, release):
    stage = "inputs"
    process = None
    try:
        require(re.fullmatch(r"[A-Za-z0-9._+-]{1,128}", release) is not None)
        config_text = config.read_text(encoding="ascii")
        for flag in ("CONFIG_TRACING", "CONFIG_FTRACE", "CONFIG_TRACEPOINTS",
                     "CONFIG_EVENT_TRACING", "CONFIG_BLK_DEV_INITRD"):
            require(f"{flag}=y" in config_text.splitlines())
        qemu = shutil.which("qemu-system-x86_64")
        require(qemu is not None)
        with tempfile.TemporaryDirectory(prefix="wb-linux-") as directory:
            root = Path(directory)
            archive = root / "initramfs.gz"
            require(0 < busybox.stat().st_size <= 8 * 1024 * 1024)
            archive.write_bytes(initramfs(busybox.read_bytes()))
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
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=10)
        require(not os.path.exists(directory))
        print("WINEBOT_LINUX stage=retirement result=pass")
        print("WINEBOT_LINUX result=pass scope=stock_qemu_linux_tracefs_only wine=false cre=false")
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
        b"WINEBOT_LINUX_KERNEL release=fixture\n"
        b"WINEBOT_LINUX_GUEST_COMPLETE\n"
    )
    verify_linux_serial(good, "fixture")
    negatives = (
        good.replace(b"pid=6 old_pid", b"pid=7 old_pid"),
        good.replace(b"1/1", b"1/2"),
        good.replace(b"WINEBOT_LINUX_END off", b"WINEBOT_LINUX_END on"),
        good.replace(b"release=fixture", b"release=other"),
        good.replace(b"pid=5\n", b"pid=5\nsched_process_exec: filename=/bin/busybox pid=5\n"),
        good + b"WINEBOT_LINUX_GUEST_COMPLETE\n",
        good + b"WINEBOT_LINUX_GUEST_FAIL stage=trace\n",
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
    print("WINEBOT_LINUX self_test=pass positive=1 negative=7 deterministic_archive=pass")
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        sys.exit(linux_self_test())
    if len(sys.argv) == 1:
        sys.exit(witness())
    if len(sys.argv) == 6 and sys.argv[1] == "--linux":
        sys.exit(linux_witness(*(Path(arg) for arg in sys.argv[2:5]), sys.argv[5]))
    sys.exit(2)

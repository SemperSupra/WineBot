"""Bounded QEMU TCG venue witness using a source-built synthetic guest.

No guest OS, external networking, host device forwarding, image publication or
Wine qualification. Only fixed-stage diagnostics are emitted. Python stdlib.
"""
import json
import os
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


if __name__ == "__main__":
    sys.exit(witness())

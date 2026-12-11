"""Stock-QEMU full userspace and offline Docker Engine prerequisite.

No Wine, connected CRE, network, publication or physical qualification.
The host checks a separate effect disk after clean guest retirement.
"""
import hashlib
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

from qemu_venue_witness import QMP, initramfs, require, storage_modules, wait_for

EARLY_INIT = b"""#!/bin/busybox sh
set -eu
b=/bin/busybox
stage=mounts
trap 'echo WB_BOOT_FAIL stage=$stage; $b poweroff -f' EXIT
echo WB_BOOT_BEGIN
$b mount -t devtmpfs devtmpfs /dev
$b mount -t proc proc /proc
$b mount -t sysfs sysfs /sys
stage=modules
for module in /modules/*.ko; do
    test -f "$module" || continue
    $b insmod "$module"
done
echo WB_BOOT_MODULES
stage=root_disk
for attempt in 1 2 3 4 5 6 7 8 9 10; do
    test ! -b /dev/vda || break
    $b sleep 1
done
$b mkdir /newroot
test -b /dev/vda
$b mount -t ext4 /dev/vda /newroot
test -x /newroot/usr/local/sbin/wb-engine-init
echo WB_BOOT_ROOT_MOUNTED
stage=move_mounts
for dir in dev proc sys; do
    test -d "/newroot/$dir"
    $b mount -o move "/$dir" "/newroot/$dir"
done
# Retain the already executing static initramfs PID1. Chroot the worker
# explicitly instead of execing a script via a renamed BusyBox interpreter.
stage=worker
echo WB_BOOT_SUPERVISOR
if $b chroot /newroot /bin/sh /usr/local/sbin/wb-engine-init worker; then
    echo WB_ENGINE_WORKER_OK
else
    echo WB_BOOT_WORKER_FAILED
fi
$b sync
trap - EXIT
$b poweroff -f
echo WB_BOOT_POWEROFF_RETURNED
while :; do $b sleep 1; done
"""

GUEST_INIT = """#!/bin/sh
# The initramfs supervisor retains PID1; this script is only the worker.
test "$#" = 1 && test "$1" = worker || exit 2
set -eu
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
stage=mount_run
daemon=
finish() {
    rc=$?
    trap - EXIT
    set +e
    if [ "$rc" != 0 ]; then
        echo "WB_ENGINE_FAIL stage=$stage"
        # Raw daemon logs remain in the disposable guest.
    fi
    if [ -n "$daemon" ]; then kill "$daemon" 2>/dev/null || :; wait "$daemon" || :; fi
    sync
    exit "$rc"
}
trap finish EXIT
echo WB_BOOT_USERSPACE
mount -t tmpfs -o mode=0755 tmpfs /run
echo WB_BOOT_RUN_MOUNTED
stage=mount_cgroup
mount -t cgroup2 none /sys/fs/cgroup
echo WB_BOOT_CGROUP_MOUNTED
stage=mount_devices
mkdir -p /dev/pts /dev/shm
mount -t devpts devpts /dev/pts
mount -t tmpfs -o mode=1777 tmpfs /dev/shm
echo WB_BOOT_DEVICES_MOUNTED
stage=mount_effect
mkdir -p /effect /run/fixture/bin
test -b /dev/vdb
mount -t ext4 /dev/vdb /effect
chmod 0777 /effect
test ! -e /effect/receipt
stage=userspace
. /etc/os-release
test "$ID" = ubuntu
test "$VERSION_ID" = 24.04
echo "WB_ENGINE_USERSPACE ubuntu=24.04"
stage=engine
dockerd --host=unix:///run/wb-docker.sock --data-root=/var/lib/wb-docker \
    --exec-root=/run/wb-docker --pidfile=/run/wb-docker.pid --storage-driver=vfs \
    --iptables=false --ip6tables=false --bridge=none --ip-forward=false \
    --ip-masq=false > /run/wb-engine.log 2>&1 &
daemon=$!
export DOCKER_HOST=unix:///run/wb-docker.sock
ready=0
for attempt in $(seq 1 90); do
    kill -0 "$daemon"
    if docker info --format '{{.Driver}}' 2>/dev/null | grep -qx vfs; then ready=1; break; fi
    sleep 1
done
test "$ready" = 1
echo "WB_ENGINE_DAEMON driver=vfs"
stage=container
cp /usr/local/bin/wb-busybox /run/fixture/bin/busybox
tar -C /run/fixture -cf /run/fixture.tar .
docker import /run/fixture.tar wb-engine-fixture:local >/dev/null
docker run --name wb-engine-fixture --pull=never --network none --read-only \
    --cap-drop ALL --security-opt no-new-privileges --user 65534:65534 \
    --mount type=bind,src=/effect,dst=/effect \
    wb-engine-fixture:local /bin/busybox sh -ec \
    'if (echo denied > /forbidden) 2>/dev/null; then exit 1; fi; echo winebot-engine-effect-v1 > /effect/receipt'
test "$(docker inspect --format '{{.State.ExitCode}}:{{.State.Running}}' wb-engine-fixture)" = 0:false
test "$(docker inspect --format '{{.HostConfig.NetworkMode}}:{{.HostConfig.ReadonlyRootfs}}' wb-engine-fixture)" = none:true
docker rm wb-engine-fixture >/dev/null
test -z "$(docker ps -aq)"
echo "WB_ENGINE_CONTAINER effect=written root_write=refused retired=true"
stage=retirement
kill "$daemon"
wait "$daemon"
daemon=
sync
umount /effect
echo "WB_ENGINE_COMPLETE"
trap - EXIT
exit 0
"""

EFFECT = b"winebot-engine-effect-v1\n"


def file_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def verify_effect(value):
    require(value == EFFECT)


def verify_serial(raw):
    require(0 < len(raw) <= 2 * 1024 * 1024)
    lines = raw.decode("ascii", errors="replace").replace("\r", "").splitlines()
    markers = [line for line in lines if line.startswith("WB_ENGINE_")]
    require(markers == [
        "WB_ENGINE_USERSPACE ubuntu=24.04",
        "WB_ENGINE_DAEMON driver=vfs",
        "WB_ENGINE_CONTAINER effect=written root_write=refused retired=true",
        "WB_ENGINE_COMPLETE",
        "WB_ENGINE_WORKER_OK",
    ])


BOOT_MARKERS = {
    "WB_BOOT_BEGIN", "WB_BOOT_MODULES", "WB_BOOT_ROOT_MOUNTED",
    "WB_BOOT_SWITCH_ROOT", "WB_BOOT_USERSPACE", "WB_BOOT_SUPERVISOR",
    "WB_BOOT_WORKER_FAILED", "WB_BOOT_POWEROFF_RETURNED",
    "WB_BOOT_RUN_MOUNTED", "WB_BOOT_CGROUP_MOUNTED", "WB_BOOT_DEVICES_MOUNTED",
    *("WB_BOOT_FAIL stage=" + stage for stage in
      ("mounts", "modules", "root_disk", "move_mounts", "switch_root", "worker")),
    *("WB_ENGINE_FAIL stage=" + stage for stage in
      ("mount_run", "mount_cgroup", "mount_devices", "mount_effect",
       "userspace", "engine", "container", "retirement")),
}


def failure_diagnostics(raw):
    """Fixed allowlisted labels only; never export guest text or daemon logs."""
    lines = raw.decode("ascii", errors="replace").replace("\r", "").splitlines()
    markers = sorted(set(lines) & BOOT_MARKERS)
    for label, signature in (
        ("kernel_panic", "Kernel panic - not syncing:"),
        ("init_killed", "Attempted to kill init!"),
        ("init_exec_failure", "Failed to execute"),
        ("root_mount_failure", "Unable to mount root fs"),
        ("busybox_applet_missing", "applet not found"),
    ):
        if any(signature in line for line in lines):
            markers.append("WB_BOOT_DIAG " + label)
    # Only a fixed classification, never raw panic text or exit-code payload.
    for label, code in (("init_exit_zero", "00000000"), ("init_sigsegv", "0000000b"),
                        ("init_sigill", "00000004"), ("init_exit_one", "00000100")):
        if any("Attempted to kill init!" in line and "exitcode=0x" + code in line
               for line in lines):
            markers.append("WB_BOOT_DIAG " + label)
    return markers


def self_test():
    for script in (EARLY_INIT, GUEST_INIT.encode("utf-8")):
        subprocess.run(["/bin/sh", "-n"], input=script, check=True, timeout=5)
    good = b"WB_ENGINE_USERSPACE ubuntu=24.04\nWB_ENGINE_DAEMON driver=vfs\nWB_ENGINE_CONTAINER effect=written root_write=refused retired=true\nWB_ENGINE_COMPLETE\nWB_ENGINE_WORKER_OK\n"
    verify_serial(good)
    verify_effect(EFFECT)
    negatives = (
        good.replace(b"vfs", b"overlay2"),
        good.replace(b"refused", b"allowed"),
        good.replace(b"retired=true", b"retired=false"),
        good.replace(b"WB_ENGINE_COMPLETE\n", b""),
        good + b"WB_ENGINE_COMPLETE\n",
        good.replace(b"WB_ENGINE_WORKER_OK\n", b""),
        good + b"WB_ENGINE_FAIL stage=retirement\n",
    )
    for bad in negatives:
        try:
            verify_serial(bad)
        except ValueError:
            continue
        raise ValueError("invalid serial accepted")
    for bad in (b"", EFFECT + b"x", EFFECT[:-1]):
        try:
            verify_effect(bad)
        except ValueError:
            continue
        raise ValueError("invalid effect accepted")
    require(failure_diagnostics(b"WB_BOOT_BEGIN\nKernel panic - not syncing: private text\n")
            == ["WB_BOOT_BEGIN", "WB_BOOT_DIAG kernel_panic"])
    require(failure_diagnostics(b"WB_BOOT_FAIL stage=secret\nWB_BOOT_BEGIN injected\n") == [])
    require(failure_diagnostics(b"WB_BOOT_SUPERVISOR\nWB_BOOT_WORKER_FAILED\n"
                                b"Kernel panic - not syncing: Attempted to kill init! exitcode=0x0000000b\n")
            == ["WB_BOOT_SUPERVISOR", "WB_BOOT_WORKER_FAILED", "WB_BOOT_DIAG kernel_panic",
                "WB_BOOT_DIAG init_killed", "WB_BOOT_DIAG init_sigsegv"])
    require(failure_diagnostics(b"wb-busybox: applet not found\r\nWB_BOOT_SUPERVISOR\r\n")
            == ["WB_BOOT_SUPERVISOR", "WB_BOOT_DIAG busybox_applet_missing"])
    print("WB_ENGINE_SELF_TEST positive=5 negative=11 scope=synthetic shell_parse=required")


def witness(kernel, busybox, release, rootfs):
    stage = "inputs"
    process = None
    try:
        require(kernel.is_file() and busybox.is_file() and rootfs.is_file())
        require(0 < rootfs.stat().st_size <= 4 * 1024**3)
        qemu = shutil.which("qemu-system-x86_64")
        require(qemu is not None)
        before = file_digest(rootfs)
        print(f"WB_ENGINE_INPUT rootfs_sha256={before} kernel_sha256={file_digest(kernel)}")
        with tempfile.TemporaryDirectory(prefix="wb-engine-") as directory:
            root = Path(directory)
            archive = root / "initramfs.gz"
            archive.write_bytes(initramfs(busybox.read_bytes(), storage_modules(release), EARLY_INIT))
            overlay = root / "root.qcow2"
            subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-F", "raw",
                            "-b", str(rootfs.resolve()), str(overlay)], check=True, timeout=30)
            effect = root / "effect.ext4"
            with effect.open("wb") as stream:
                stream.truncate(16 * 1024**2)
            subprocess.run(["mke2fs", "-q", "-t", "ext4", "-F", str(effect)], check=True, timeout=30)
            initial_effect = file_digest(effect)
            serial = root / "serial"
            qmp_path = root / "qmp"
            stage = "boot"
            process = subprocess.Popen([
                qemu, "-no-user-config", "-nodefaults", "-machine", "q35,accel=tcg",
                "-cpu", "max", "-m", "2048M", "-smp", "2", "-display", "none",
                "-monitor", "none", "-nic", "none", "-no-reboot", "-S",
                "-serial", f"file:{serial}", "-qmp", f"unix:{qmp_path},server=on,wait=off",
                "-drive", f"file={overlay},format=qcow2,if=none,id=root",
                "-device", "virtio-blk-pci,drive=root",
                "-drive", f"file={effect},format=raw,if=none,id=effect",
                "-device", "virtio-blk-pci,drive=effect",
                "-kernel", str(kernel), "-initrd", str(archive),
                "-append", "console=ttyS0,115200 rdinit=/init panic=1 quiet loglevel=3",
            ], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                wait_for(qmp_path.exists, process)
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                    connection.settimeout(10)
                    connection.connect(str(qmp_path))
                    qmp = QMP(connection)
                    try:
                        qmp.command("qmp_capabilities")
                        require(qmp.command("query-kvm")["enabled"] is False)
                        qmp.command("cont")
                        require(qmp.command("query-status")["running"] is True)
                        stage = "guest_shutdown"
                        connection.settimeout(420)
                        for _ in range(128):
                            event = qmp.read()
                            if event.get("event") == "SHUTDOWN":
                                reason = event.get("data", {}).get("reason")
                                known = ("guest-shutdown", "guest-reset", "guest-panic",
                                         "host-error", "host-qmp-quit", "host-signal")
                                print("WB_BOOT_QMP_SHUTDOWN reason=" +
                                      (reason if reason in known else "other"))
                                require(event.get("data", {}).get("guest") is True)
                                require(event["data"].get("reason") == "guest-shutdown")
                                break
                        else:
                            raise TimeoutError("shutdown event limit")
                    finally:
                        qmp.close()
                require(process.wait(timeout=30) == 0)
                stage = "serial"
                require(serial.stat().st_size <= 2 * 1024 * 1024)
                raw = serial.read_bytes()
                # Public-safe fixed fixture; only emit scoped stage markers.
                verify_serial(raw)
                for line in raw.decode("ascii", errors="replace").splitlines():
                    if line.startswith("WB_ENGINE_"):
                        print(line)
                stage = "independent_effect"
                value = subprocess.check_output(["debugfs", "-R", "cat /receipt", str(effect)],
                                                stderr=subprocess.DEVNULL, timeout=15)
                verify_effect(value)
                require(file_digest(effect) != initial_effect)
                require(file_digest(rootfs) == before)
                print("WB_ENGINE_EFFECT host_readback=pass base_unchanged=true")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=10)
                if serial.is_file() and serial.stat().st_size <= 2 * 1024 * 1024:
                    for marker in failure_diagnostics(serial.read_bytes()):
                        print(marker)
        require(not os.path.exists(directory))
        print("WB_ENGINE_RESULT pass scope=stock_qemu_offline_engine_synthetic wine=false cre=false")
        return 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print(f"WB_ENGINE_RESULT fail stage={stage}")
        return 1


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        self_test()
    elif sys.argv[1:] == ["--guest-init"]:
        print(GUEST_INIT)
    elif len(sys.argv) == 5:
        sys.exit(witness(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], Path(sys.argv[4])))
    else:
        sys.exit(2)

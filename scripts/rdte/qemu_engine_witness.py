"""Stock-QEMU full userspace and offline Docker Engine prerequisite.

Optional same-job Wine image command or service witness; no connected CRE, network,
publication or physical qualification.
The host checks a separate effect disk after clean guest retirement.
"""
import hashlib
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

from qemu_prefix_progress import PROCESS_FIELDS, PROCESS_LIMIT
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
driver=vfs
if test -x /usr/local/sbin/wb-wine-worker; then driver=overlay2; fi
dockerd --host=unix:///run/wb-docker.sock --data-root=/var/lib/wb-docker \
    --exec-root=/run/wb-docker --pidfile=/run/wb-docker.pid --storage-driver="$driver" \
    --iptables=false --ip6tables=false --bridge=none --ip-forward=false \
    --ip-masq=false > /run/wb-engine.log 2>&1 &
daemon=$!
export DOCKER_HOST=unix:///run/wb-docker.sock
ready=0
for attempt in $(seq 1 90); do
    kill -0 "$daemon"
    if docker info --format '{{.Driver}}' 2>/dev/null | grep -qx "$driver"; then ready=1; break; fi
    sleep 1
done
test "$ready" = 1
echo "WB_ENGINE_DAEMON driver=$driver"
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
if test -x /usr/local/sbin/wb-wine-worker; then
    stage=wine
    /bin/sh /usr/local/sbin/wb-wine-worker
fi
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


def verify_serial(raw, wine=False):
    require(0 < len(raw) <= 2 * 1024 * 1024)
    lines = raw.decode("ascii", errors="replace").replace("\r", "").splitlines()
    markers = [line for line in lines if line.startswith("WB_ENGINE_")]
    require(markers == [
        "WB_ENGINE_USERSPACE ubuntu=24.04",
        "WB_ENGINE_DAEMON driver=" + ("overlay2" if wine else "vfs"),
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
       "userspace", "engine", "container", "wine", "retirement")),
}


def trace_screen_rows(lines, *, complete=False):
    """Validate fixed count rows independently; no raw events or IDs cross this boundary."""
    rows = [line for line in lines if line.startswith("WB_TRACE_SCREEN")]
    pattern = (r"WB_TRACE_SCREEN scope=(initial|restart[1-3]) result=(observed|missed) "
               r"response_events=([0-9]{1,3}) receipts=([0-9]) vk_types=([0-9]) pairs=([0-9]{1,3})")
    if len(rows) > 4 or (complete and len(rows) < 2):
        return None
    results = []
    for index, row in enumerate(rows):
        match = re.fullmatch(pattern, row)
        scope = "initial" if index == 0 else f"restart{index}"
        if not match or match[1] != scope:
            return None
        count, received, types, pairs = map(int, match.groups()[2:])
        wanted, vk_wanted = (3, 2) if index == 0 else (1, 1)
        if (count > 200 or received > wanted or types > vk_wanted
                or types > pairs or (pairs > 0) != (types > 0)
                or 2 * pairs + received > count):
            return None
        if (match[2] == "observed") != (received == wanted and types > 0):
            return None
        results.append(match[2])
    if results:
        if results[0] != "observed" and len(results) != 1:
            return None
        if "observed" in results[1:-1]:
            return None
    if complete and (results[0] != "observed" or results[-1] != "observed"):
        return None
    return rows


def trace_file_rows(lines):
    """Project only fixed producer-journal counts, independent of API screen acceptance."""
    rows = [line for line in lines if line.startswith("WB_TRACE_FILE")]
    pattern = (r"WB_TRACE_FILE scope=(initial|restart[1-3]) result=(?:unavailable|read "
               r"file_events=([0-9]{1,4}) receipts=([0-9]) vk_types=([0-9]) pairs=([0-9]{1,4}) "
               r"window_events=([0-9]{1,4}) api_events=([0-9]{1,3}) matched_events=([0-9]{1,3}))")
    if len(rows) > 4:
        return None
    for index, row in enumerate(rows):
        match = re.fullmatch(pattern, row)
        scope = "initial" if index == 0 else f"restart{index}"
        if not match or match[1] != scope:
            return None
        if match[2] is None:
            continue
        count, received, types, pairs, window, api, matched = map(int, match.groups()[1:])
        wanted, vk_wanted = (3, 2) if index == 0 else (1, 1)
        if (not 0 < count <= 4096 or received > wanted or types > vk_wanted
                or types > pairs or (pairs > 0) != (types > 0)
                or 2 * pairs + received > window or window > count
                or api > 200 or matched > min(window, api)):
            return None
    return rows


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
    markers.extend(sorted(set(lines) & (set(WINE_MARKERS) | set(SERVICE_MARKERS) | set(FRESH_PREFIX_MARKERS)
                          | COMMAND_DIAGNOSTICS | SIGNAL_DIAGNOSTICS | WATCHDOG_DIAGNOSTICS
                          | PREFIX_CAUSAL_DIAGNOSTICS | SERVICE_DIAGNOSTICS | RETIREMENT_DIAGNOSTICS)))
    timing_rows = {line for line in lines if line.startswith("WB_PREPARE_WINEBOOT")}
    if timing_rows:
        timing = next(iter(timing_rows)) if len(timing_rows) == 1 else ""
        match = re.fullmatch(r"WB_PREPARE_WINEBOOT elapsed_ms=([0-9]{1,7}) outcome=(success|failure)", timing)
        if match and 0 < int(match[1]) <= 1_100_000:
            markers.append(timing)
        else:
            markers.append("WB_PREPARE_WINEBOOT unavailable")
    cost_rows = [line for line in lines if line.startswith("WB_OBSERVER_COST")]
    if cost_rows:
        # Only a complete counterbalanced sequence is comparable. Malformed,
        # duplicate, missing or contradictory rows invalidate the screen.
        cost_pattern = (r"WB_OBSERVER_COST phase=(off1|on1|on2|off2) elapsed_ms=([0-9]{6}) "
                        r"cpu_us=([0-9]{1,14}) throttled_us=([0-9]{1,14}) "
                        r"memory_start=([0-9]{1,14}) memory_end=([0-9]{1,14}) "
                        r"oom_kills=([0-9]{1,14})")
        matches = [re.fullmatch(cost_pattern, row) for row in cost_rows]
        if (len(matches) == 4 and all(matches)
                and [match[1] for match in matches] == ["off1", "on1", "on2", "off2"]
                and all(120_000 <= int(match[2]) <= 310_000 for match in matches)):
            markers.extend(cost_rows)
        else:
            markers.append("WB_OBSERVER_COST unavailable")
    client_rows = [line for line in lines if line.startswith("WB_OBSERVER_CLIENT")]
    if client_rows:
        pattern = r"WB_OBSERVER_CLIENT phase=(on1|on2) elapsed_ms=([0-9]{6}) cpu_us=([0-9]{1,9})"
        client_matches = [re.fullmatch(pattern, row) for row in client_rows]
        if (len(client_matches) == 2 and all(client_matches)
                and [match[1] for match in client_matches] == ["on1", "on2"]
                and all(120_000 <= int(match[2]) <= 300_000
                        and int(match[3]) <= (int(match[2]) + 1) * 1000 for match in client_matches)):
            markers.extend(client_rows)
        else:
            markers.append("WB_OBSERVER_CLIENT unavailable")
    screen = trace_screen_rows(lines)
    if screen is None:
        markers.append("WB_TRACE_SCREEN unavailable")
    else:
        markers.extend(screen)
    direct = trace_file_rows(lines)
    if direct is None:
        markers.append("WB_TRACE_FILE unavailable")
    else:
        markers.extend(direct)
    progress = {}
    invalid_progress = set()
    for line in lines:
        if match := PREFIX_PROGRESS.fullmatch(line):
            sample = match["sample"]
            fields = match.groupdict()
            unknown = sum(fields[key] == "unknown" for key in
                          ("cpu_us", "throttled_us", "memory_bytes", "oom_kills"))
            if (fields["system32"] == "1" and fields["drive_c"] == "0") or unknown not in (0, 4):
                invalid_progress.add(sample)
            else:
                progress.setdefault(sample, set()).add(line)
        elif malformed := PREFIX_PROGRESS_SAMPLE.match(line):
            invalid_progress.add(malformed["sample"])
    if ("WB_PREFIX_PROGRESS_UNAVAILABLE" in lines or invalid_progress
            or any(len(rows) != 1 for rows in progress.values())):
        markers.append("WB_PREFIX_PROGRESS_UNAVAILABLE")
    markers.extend(sorted(next(iter(rows)) for sample, rows in progress.items()
                          if sample not in invalid_progress and len(rows) == 1))
    processes = {}
    for line in lines:
        if match := PREFIX_PROCESS.fullmatch(line):
            sample = match["sample"]
            row = line if valid_prefix_process(match) else f"WB_PREFIX_PROCESS sample={sample} unavailable"
            processes.setdefault(sample, set()).add(row)
    markers.extend(
        next(iter(rows)) if len(rows) == 1 else f"WB_PREFIX_PROCESS sample={sample} unavailable"
        for sample, rows in sorted(processes.items())
    )
    return markers


WINE_MARKERS = (
    "WB_WINE_MEDIA_READ_ONLY",
    "WB_WINE_WRONG_DIGEST_REFUSED",
    "WB_WINE_ARCHIVE_VERIFIED",
    "WB_WINE_IMAGE_VERIFIED",
    "WB_WINE_VERSION_11",
    "WB_WINE_COMMAND_EFFECT",
    "WB_WINE_RETIRED",
)
COMMAND_DIAGNOSTICS = {
    *("WB_CMD_STAGE " + stage for stage in (
        "version", "display", "prefix", "command", "server_stop", "server_wait",
        "complete", "container_returned", "effect_check", "retirement")),
    *("WB_CMD_EXIT " + reason for reason in (
        "timeout", "docker_error", "exec_error", "killed", "other", "oom",
        "prefix_timeout_term", "prefix_timeout_kill", "guest_oom_delta", "guest_oom_unknown",
        "guest_oom_no_delta")),
}
SIGNAL_DIAGNOSTICS = {
    *("WB_SIGNAL_TRACE " + label for label in (
        "control_pass", "unavailable", "collect_failed", "no_signal", "no_wine_target",
        "loss_unknown", "loss_observed", "loss_zero_reported")),
    *("WB_SIGNAL_TRACE first_" + target + "_from_" + sender
      for target in ("any", "wine")
      for sender in ("timeout", "wine", "runtime", "kernel", "other", "python", "shell", "windows")),
}
WATCHDOG_DIAGNOSTICS = {
    "WB_PREFIX_WATCHDOG " + label for label in (
        "control_pass", "control_failed", "deadline", "term_sent", "kill_sent",
        "child_signaled", "child_success", "child_nonzero")
}
PREFIX_CAUSAL_DIAGNOSTICS = {
    *("WB_SIGNAL_ORIGIN " + x for x in ("user", "tkill", "kernel", "other", "unknown")),
    *("WB_SIGNAL_RELATION " + x for x in ("self", "other", "unknown")),
    *("WB_EXEC_TRACE " + x for x in ("control_pass", "unavailable", "target_negative_before",
                                     "target_negative_after", "target_negative_not_observed")),
    *("WB_SIGNAL_PRECURSOR " + x for x in ("sigill", "sigabrt", "sigsegv", "sigsys")),
    *("WB_WINE_ERROR " + x for x in ("error_channel", "no_error_channel", "loader_hint",
                                      "permission_hint", "exception_hint")),
}
WINE_EFFECT = b"winebot-v2d\r\n"
SERVICE_MARKERS = (
    "WB_SERVICE_STATE_READY",
    "WB_SERVICE_PREFIX_PREPARED",
    "WB_SERVICE_STARTED",
    "WB_SERVICE_HEALTH_READY",
    "WB_SERVICE_GUI_AND_TRACE_READY",
    "WB_SERVICE_OBSERVER_OFF",
    "WB_SERVICE_OBSERVER_ON",
    "WB_SERVICE_OBSERVER_ON",
    "WB_SERVICE_OBSERVER_OFF",
    "WB_SERVICE_RETIRED",
)
FRESH_PREFIX_MARKERS = (
    "WB_SERVICE_STATE_READY",
    "WB_SERVICE_PREFIX_EMPTY",
    "WB_SERVICE_STARTED",
    "WB_SERVICE_API_STAGE contract",
    "WB_SERVICE_HEALTH_READY",
    "WB_SERVICE_PREFIX_GENERATED",
    "WB_SERVICE_DIAGNOSTIC retired_by_api",
    "WB_SERVICE_RETIRED",
)
PREFIX_PROGRESS = re.compile(
    r"WB_PREFIX_PROGRESS sample=(?P<sample>[1-7]) elapsed_s=[0-9]{1,3} "
    r"drive_c=(?P<drive_c>[01]) system32=(?P<system32>[01]) system_reg=[01] user_reg=[01] "
    r"cpu_us=(?P<cpu_us>[0-9]{1,14}|unknown) throttled_us=(?P<throttled_us>[0-9]{1,14}|unknown) "
    r"memory_bytes=(?P<memory_bytes>[0-9]{1,14}|unknown) oom_kills=(?P<oom_kills>[0-9]{1,14}|unknown)"
)
PREFIX_PROGRESS_SAMPLE = re.compile(r"WB_PREFIX_PROGRESS sample=(?P<sample>[1-7])(?: |$)")
PREFIX_PROCESS = re.compile(
    r"WB_PREFIX_PROCESS sample=(?P<sample>[1-7]) (?:(?P<unavailable>unavailable)|"
    + " ".join(fr"{field}=(?P<{field}>[0-9]{{1,14}})" for field in PROCESS_FIELDS)
    + ")"
)


def valid_prefix_process(match):
    if match["unavailable"]:
        return True
    counts = {field: int(match[field]) for field in PROCESS_FIELDS}
    groups = ("init", "server", "other")
    state_total = sum(counts[field] for field in ("init_runnable", "init_sleeping", "init_blocked", "init_other"))
    known_waits = sum(counts[field] for field in ("init_wait_futex", "init_wait_child", "init_wait_timer", "init_wait_io"))
    return (
        1 <= sum(counts[group] for group in groups) <= PROCESS_LIMIT
        and state_total == known_waits + counts["init_wait_unknown"] == counts["init"]
        and known_waits <= counts["init_sleeping"] + counts["init_blocked"]
        and counts["setup"] == sum(counts[field] for field in (
            "setup_preinstall", "setup_defaultinstall", "setup_wow64install", "setup_unknown"))
        and counts["setup"] + counts["services"] <= counts["other"]
        and counts["setup_ticks"] + counts["services_ticks"] <= counts["other_ticks"]
        and all(counts[group] or counts[f"{group}_ticks"] == 0 for group in (*groups, "setup", "services"))
    )


SERVICE_API_STAGES = tuple("WB_SERVICE_API_STAGE " + stage for stage in (
    "contract", "lease", "window", "window_verified", "keyboard", "save", "trace",
    "sampler_lifecycle", "sampler_lifecycle_verified", "sampler_ready", "sampler_event", "sampler_event_verified",
    "stop", "observe", "observe",
))
SERVICE_RETIREMENT = (
    "WB_SERVICE_DIAGNOSTIC retired_by_api",
    "WB_SERVICE_DIAGNOSTIC host_retirement_required",
)
SERVICE_DIAGNOSTICS = {
    *SERVICE_API_STAGES,
    *SERVICE_RETIREMENT,
    "WB_SERVICE_API_STAGE shutdown",
    *("WB_SERVICE_FAIL stage=" + stage for stage in (
        "state", "prefix_prepare", "launch", "readiness", "api_contract", "gui",
        "observer_off", "observer_on", "shutdown",
        "prefix_preflight", "prefix_generated", "prefix_receipt",
    )),
    *("WB_SERVICE_DIAGNOSTIC " + label for label in (
        "prefix_init_failed", "prefix_init_deadline_status", "prefix_init_kill_status",
        "prefix_init_watchdog_none", "prefix_init_watchdog_term", "prefix_init_watchdog_kill",
        "prefix_init_wrapper_status", "prefix_init_spawn_status", "prefix_init_nonzero_status",
        "entrypoint_failed", "reached_services", "reached_wine",
        "reached_infrastructure", "startup_stage_unknown", "container_exited", "container_oom",
        "inspection_failed", "api_startup_failed", "api_startup_complete", "api_startup_unknown",
        "api_log_unavailable", "health_ready_on_final_check",
        "health_prefix", "health_display", "health_tools", "health_storage", "health_security",
        "health_invariants", "health_degraded", "health_auth", "health_http_error",
        "health_timeout", "health_unreachable", "health_unparseable", "api_journey_failed",
        "editor_window_timeout", "editor_title_ambiguous",
        "editor_identity_mismatch", "editor_title_unexpected", "editor_receipt_malformed",
        "editor_api_request_rejected", "editor_api_auth_rejected", "editor_api_route_unavailable",
        "editor_api_preflight_failed", "editor_api_policy_denied", "editor_api_unavailable",
        "editor_api_server_error", "editor_api_unexpected_status", "editor_client_timeout",
        "editor_client_transport_failed", "editor_process_signaled", "editor_process_nonzero",
        "editor_process_timeout", "editor_process_unavailable", "editor_process_failure_unknown",
        "sampler_session_invalid", "sampler_poll_budget_invalid", "sampler_status_unavailable",
        "sampler_initial_state_invalid", "sampler_stop_refused", "sampler_restart_refused",
        "sampler_observer_stop_unprotected", "sampler_observer_start_unprotected",
        "sampler_transition_unverified", "sampler_event_bytes_changed", "sampler_event_attempts_exhausted",
        "observation_deadline",
        "keyboard_policy_denied",
        "keyboard_auth_denied",
        "keyboard_server_error",
        "keyboard_target_unresolved_or_inactive",
        "keyboard_http_other",
        "keyboard_transport_failed",
        "keyboard_deadline",
        "keyboard_response_invalid",
        "keyboard_receipt_invalid",
        "keyboard_trace_reused",
    )),
}
RETIREMENT_DIAGNOSTICS = {
    "WB_RETIREMENT_DIAG " + label for label in (
        "request_accepted",
        "request_auth_denied",
        "request_policy_denied",
        "request_http_other",
        "request_receipt_invalid",
        "request_transport_error",
        "client_timeout",
        "client_failure",
        "wait_timeout",
        "wait_failure",
        "exit_unexpected",
        "lifecycle_log_unavailable",
        "lifecycle_no_fresh_events",
        "shutdown_requested",
        "wine_shutdown_requested",
        "wine_shutdown_complete",
        "wine_shutdown_failed",
        "wineserver_killed",
        "wineserver_kill_failed",
        "wineserver_wait_failed",
        "wineserver_already_stopped",
        "component_shutdown_requested",
        "shutdown_scheduled",
        "shutdown_signal",
        "shutdown_signal_failed",
        "shutdown_recorder_start",
        "novnc_proxy_stop_failed",
        "websockify_stop_failed",
        "x11vnc_stop_failed",
        "winedbg_stop_failed",
        "gdb_stop_failed",
        "openbox_stop_failed",
        "wine_explorer_stop_failed",
        "xvfb_stop_failed",
    )
}
SERVICE_EFFECT = "WineBot disposable Wine 11 qualification"
FRESH_PREFIX_RECEIPT = b"winebot-fresh-prefix-v1\n"


def verify_wine_serial(raw, service=None):
    lines = raw.decode("ascii", errors="replace").replace("\r", "").splitlines()
    observed = [line for line in lines if line.startswith(("WB_WINE_", "WB_SERVICE_"))]
    expected = WINE_MARKERS
    if service == "fresh":
        expected = (*WINE_MARKERS[:4], *FRESH_PREFIX_MARKERS)
    elif service == "prepared":
        stages = [line for line in observed if line.startswith("WB_SERVICE_API_STAGE ")]
        retirement = [line for line in observed if line in SERVICE_RETIREMENT]
        require(stages == list(SERVICE_API_STAGES) and len(retirement) == 1)
        require(trace_screen_rows(lines, complete=True) is not None)
        observed = [line for line in observed if line not in SERVICE_API_STAGES]
        expected = (*WINE_MARKERS[:4], *SERVICE_MARKERS[:-1], *retirement, SERVICE_MARKERS[-1])
    require(observed == list(expected))


def verify_wine_effect(value):
    require(value == WINE_EFFECT)


def verify_service_effect(value):
    # Match the saved-text contract of the pinned probe, including Notepad BOMs.
    encoding = "utf-16" if value.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    require(value.decode(encoding) == SERVICE_EFFECT)


def verify_fresh_prefix_effect(receipt, seed, root_entries):
    require(receipt == FRESH_PREFIX_RECEIPT and seed == b"seed\n")
    # debugfs ls -p delimits ext4 directory metadata with slashes. Check the
    # complete root listing for absence of the separate preparation mount.
    names = []
    for entry in root_entries.splitlines():
        if entry:
            parts = entry.split(b"/")
            require(len(parts) == 8 and parts[1].isdigit())
            names.append(parts[5])
    require(sorted(names) == [b".", b"..", b"fresh-prefix-receipt", b"lost+found", b"receipt", b"userdata"])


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
    wine_good = ("\n".join(WINE_MARKERS) + "\n").encode()
    verify_wine_serial(wine_good)
    verify_wine_effect(WINE_EFFECT)
    verify_serial(good.replace(b"vfs", b"overlay2"), wine=True)
    for bad in (wine_good[:-len(WINE_MARKERS[-1])-1], wine_good + wine_good,
                wine_good.replace(b"WRONG_DIGEST_REFUSED", b"WRONG_DIGEST_ACCEPTED")):
        try:
            verify_wine_serial(bad)
        except ValueError:
            continue
        raise ValueError("invalid Wine serial accepted")
    for bad in (b"", WINE_EFFECT[:-1]):
        try:
            verify_wine_effect(bad)
        except ValueError:
            continue
        raise ValueError("invalid Wine effect accepted")
    require(failure_diagnostics(b"WB_CMD_STAGE prefix\r\nWB_CMD_EXIT timeout\r\n")
            == ["WB_CMD_EXIT timeout", "WB_CMD_STAGE prefix"])
    require(failure_diagnostics(b"WB_CMD_EXIT arbitrary\nWB_CMD_STAGE prefix extra\n") == [])
    require(failure_diagnostics(b"WB_CMD_EXIT prefix_timeout_term\r\n"
                                b"WB_CMD_EXIT prefix_timeout_kill\r\nWB_CMD_EXIT guest_oom_delta\r\n")
            == ["WB_CMD_EXIT guest_oom_delta", "WB_CMD_EXIT prefix_timeout_kill",
                "WB_CMD_EXIT prefix_timeout_term"])
    require(failure_diagnostics(b"WB_CMD_EXIT guest_oom_unknown extra\n") == [])
    require(failure_diagnostics(b"WB_SIGNAL_TRACE control_pass\r\n"
                                b"WB_SIGNAL_TRACE first_wine_from_runtime\r\n"
                                b"WB_SIGNAL_TRACE loss_zero_reported\r\n")
            == ["WB_SIGNAL_TRACE control_pass", "WB_SIGNAL_TRACE first_wine_from_runtime",
                "WB_SIGNAL_TRACE loss_zero_reported"])
    require(failure_diagnostics(b"WB_SIGNAL_TRACE first_wine_from_secret\n"
                                b"WB_SIGNAL_TRACE control_pass extra\n") == [])
    require(failure_diagnostics(b"WB_PREFIX_WATCHDOG control_pass\r\n"
                                b"WB_PREFIX_WATCHDOG deadline\r\n")
            == ["WB_PREFIX_WATCHDOG control_pass", "WB_PREFIX_WATCHDOG deadline"])
    require(failure_diagnostics(b"WB_PREFIX_WATCHDOG arbitrary\n"
                                b"WB_PREFIX_WATCHDOG deadline extra\n") == [])
    require(failure_diagnostics(b"WB_SIGNAL_ORIGIN user\nWB_SIGNAL_PRECURSOR sigsys\n"
                                b"WB_WINE_ERROR permission_hint\n")
            == ["WB_SIGNAL_ORIGIN user", "WB_SIGNAL_PRECURSOR sigsys",
                "WB_WINE_ERROR permission_hint"])
    require(failure_diagnostics(b"WB_SIGNAL_ORIGIN raw text\nWB_WINE_ERROR exception_hint extra\n"
                                b"WB_SIGNAL_PRECURSOR 99\n") == [])
    require(failure_diagnostics(b"WB_EXEC_TRACE control_pass\nWB_SIGNAL_RELATION self\n"
                                b"WB_EXEC_TRACE target_negative_after\n")
            == ["WB_EXEC_TRACE control_pass", "WB_EXEC_TRACE target_negative_after",
                "WB_SIGNAL_RELATION self"])
    require(failure_diagnostics(b"WB_EXEC_TRACE raw pid=1\nWB_SIGNAL_RELATION self extra\n") == [])
    require(failure_diagnostics(b"WB_RETIREMENT_DIAG request_accepted\n"
                                b"WB_RETIREMENT_DIAG wine_shutdown_failed\n"
                                b"WB_RETIREMENT_DIAG wait_timeout\n"
                                b"WB_RETIREMENT_DIAG secret path=/private\n"
                                b"WB_RETIREMENT_DIAG shutdown_signal extra\n")
            == ["WB_RETIREMENT_DIAG request_accepted", "WB_RETIREMENT_DIAG wait_timeout",
                "WB_RETIREMENT_DIAG wine_shutdown_failed"])
    print("WB_ENGINE_SELF_TEST positive=14 negative=22 scope=synthetic shell_parse=required")
    service_good = ("\n".join((*WINE_MARKERS[:4], *SERVICE_API_STAGES, *SERVICE_MARKERS[:-1],
                              SERVICE_RETIREMENT[0], SERVICE_MARKERS[-1])) + "\n").encode()
    screen_initial = "WB_TRACE_SCREEN scope=initial result=observed response_events=5 receipts=3 vk_types=1 pairs=1"
    screen_missed = "WB_TRACE_SCREEN scope=restart1 result=missed response_events=1 receipts=1 vk_types=0 pairs=0"
    screen_observed = "WB_TRACE_SCREEN scope=restart2 result=observed response_events=3 receipts=1 vk_types=1 pairs=1"
    screen_good = [screen_initial, screen_missed, screen_observed]
    screen_direct = [screen_initial, screen_observed.replace("restart2", "restart1")]
    for rows in (screen_good, screen_direct):
        require(trace_screen_rows(rows, complete=True) == rows)
        require(failure_diagnostics("\n".join(rows).encode()) == rows)
    invalid_screens = [
        [], [screen_initial], [screen_initial, screen_missed],
        [screen_initial, screen_observed], list(reversed(screen_direct)),
        screen_direct + [screen_observed], screen_good + [screen_observed],
        [screen_initial + " private", screen_direct[1]],
        [screen_initial.replace("response_events=5", "response_events=201"), screen_direct[1]],
        [screen_initial.replace("receipts=3", "receipts=2"), screen_direct[1]],
        [screen_initial.replace("vk_types=1", "vk_types=3"), screen_direct[1]],
        [screen_initial.replace("pairs=1", "pairs=0"), screen_direct[1]],
        [screen_initial.replace("response_events=5", "response_events=4"), screen_direct[1]],
        [screen_initial, "WB_TRACE_SCREEN scope=restart1 result=unavailable"],
        [screen_initial, screen_direct[1].replace("observed", "missed"), screen_observed],
    ]
    for rows in invalid_screens:
        require(trace_screen_rows(rows, complete=True) is None)
    print(f"WB_TRACE_SCREEN_SELF_TEST positive=2 negative={len(invalid_screens)} scope=synthetic")
    file_initial = ("WB_TRACE_FILE scope=initial result=read file_events=205 receipts=3 vk_types=2 pairs=6 "
                    "window_events=20 api_events=18 matched_events=17")
    file_restart = "WB_TRACE_FILE scope=restart1 result=unavailable"
    file_good = [file_initial, file_restart]
    require(trace_file_rows(file_good) == file_good)
    require(failure_diagnostics("\n".join(file_good).encode()) == file_good)
    invalid_files = [
        [file_restart], [file_initial, file_initial], list(reversed(file_good)),
        [file_initial + " private"], [file_initial.replace("file_events=205", "file_events=4097")],
        [file_initial.replace("receipts=3", "receipts=4")],
        [file_initial.replace("vk_types=2", "vk_types=3")],
        [file_initial.replace("pairs=6", "pairs=0")],
        [file_initial.replace("file_events=205", "file_events=5")],
        [file_initial, file_restart + " extra"],
        [file_initial.replace("window_events=20", "window_events=206")],
        [file_initial.replace("window_events=20", "window_events=14")],
        [file_initial.replace("api_events=18", "api_events=201")],
        [file_initial.replace("matched_events=17", "matched_events=19")],
        [file_initial.replace("window_events=20 api_events=18 matched_events=17", "").rstrip()],
    ]
    for rows in invalid_files:
        require(trace_file_rows(rows) is None)
        require(failure_diagnostics("\n".join(rows).encode()) == ["WB_TRACE_FILE unavailable"])
    print(f"WB_TRACE_FILE_SELF_TEST positive=1 negative={len(invalid_files)} scope=synthetic")
    service_good += ("\n".join(screen_good) + "\n").encode()
    verify_wine_serial(service_good, service="prepared")
    for encoding in ("utf-8", "utf-8-sig", "utf-16"):
        verify_service_effect(SERVICE_EFFECT.encode(encoding))
    # Reject the old single off/on contract as well as missing, extra or reordered ABBA windows.
    for bad in (service_good.replace(b"WB_SERVICE_OBSERVER_ON\nWB_SERVICE_OBSERVER_OFF\n", b"", 1),
                service_good.replace(b"WB_SERVICE_OBSERVER_ON\n", b"", 1),
                service_good.replace(b"WB_SERVICE_OBSERVER_OFF\n", b"", 1),
                service_good.replace(b"WB_SERVICE_OBSERVER_ON\n", b"WB_SERVICE_OBSERVER_ON\nWB_SERVICE_OBSERVER_ON\n", 1),
                service_good.replace(b"WB_SERVICE_OBSERVER_OFF\nWB_SERVICE_OBSERVER_ON\n",
                                     b"WB_SERVICE_OBSERVER_ON\nWB_SERVICE_OBSERVER_OFF\n", 1),
                service_good.replace(b"WB_SERVICE_API_STAGE observe\n", b"", 1),
                service_good.replace(b"WB_SERVICE_API_STAGE observe\n",
                                     b"WB_SERVICE_API_STAGE observe\nWB_SERVICE_API_STAGE observe\n", 1),
                service_good.replace(b"WB_SERVICE_API_STAGE stop\nWB_SERVICE_API_STAGE observe\n",
                                     b"WB_SERVICE_API_STAGE observe\nWB_SERVICE_API_STAGE stop\n", 1),
                service_good.replace(b"WB_SERVICE_API_STAGE sampler_ready\n", b""),
                service_good.replace(b"WB_SERVICE_API_STAGE sampler_event_verified\n", b""),
                service_good + b"WB_SERVICE_FAIL stage=shutdown\n",
                service_good + b"WB_SERVICE_RETIRED\n", wine_good):
        try:
            verify_wine_serial(bad, service="prepared")
        except ValueError:
            continue
        raise ValueError("invalid service serial accepted")
    for bad in (b"", b"seed\n", b"must-not-be-delivered", b"\xff\xfe\xff",
                (SERVICE_EFFECT + "\n").encode()):
        try:
            verify_service_effect(bad)
        except ValueError:
            continue
        raise ValueError("invalid service effect accepted")
    fresh_good = ("\n".join((*WINE_MARKERS[:4], *FRESH_PREFIX_MARKERS)) + "\n").encode()
    verify_wine_serial(fresh_good, service="fresh")
    for bad in (
        fresh_good.replace(b"WB_SERVICE_PREFIX_EMPTY\n", b""),
        fresh_good.replace(b"WB_SERVICE_PREFIX_EMPTY\n", b"WB_SERVICE_PREFIX_PREPARED\n"),
        fresh_good.replace(b"WB_SERVICE_PREFIX_GENERATED\n", b""),
        fresh_good.replace(b"WB_SERVICE_DIAGNOSTIC retired_by_api\n",
                           b"WB_SERVICE_DIAGNOSTIC host_retirement_required\n"),
        fresh_good + b"WB_SERVICE_RETIRED\n",
        service_good,
    ):
        try:
            verify_wine_serial(bad, service="fresh")
        except ValueError:
            continue
        raise ValueError("invalid fresh-prefix serial accepted")
    root = b"".join(b"/2/040755/0/0/" + name + b"//\n" for name in (
        b".", b"..", b"lost+found", b"receipt", b"userdata", b"fresh-prefix-receipt",
    ))
    verify_fresh_prefix_effect(FRESH_PREFIX_RECEIPT, b"seed\n", root)
    for receipt, seed, entries in (
        (b"", b"seed\n", root),
        (FRESH_PREFIX_RECEIPT, b"other\n", root),
        (FRESH_PREFIX_RECEIPT, b"seed\n", root + b"/3/040700/0/0/bootstrap//\n"),
        (FRESH_PREFIX_RECEIPT, b"seed\n", root + b"unexpected\n"),
    ):
        try:
            verify_fresh_prefix_effect(receipt, seed, entries)
        except ValueError:
            continue
        raise ValueError("invalid fresh-prefix effect accepted")
    print("WB_FRESH_PREFIX_SELF_TEST positive=2 negative=10 scope=synthetic")
    require(failure_diagnostics(b"WB_SERVICE_FAIL stage=gui\nWB_SERVICE_FAIL stage=private\n")
            == ["WB_SERVICE_FAIL stage=gui"])
    sample = ("WB_PREFIX_PROGRESS sample=1 elapsed_s=0 drive_c=0 system32=0 system_reg=0 "
              "user_reg=0 cpu_us=77 throttled_us=0 memory_bytes=442 oom_kills=0")
    progress_unavailable = "WB_PREFIX_PROGRESS_UNAVAILABLE"
    require(failure_diagnostics(sample.encode()) == [sample])
    require(failure_diagnostics((sample + "\n" + sample).encode()) == [sample])
    unknown_sample = (sample.replace("cpu_us=77", "cpu_us=unknown")
                      .replace("throttled_us=0", "throttled_us=unknown")
                      .replace("memory_bytes=442", "memory_bytes=unknown")
                      .replace("oom_kills=0", "oom_kills=unknown"))
    require(failure_diagnostics(unknown_sample.encode()) == [unknown_sample])
    require(failure_diagnostics((sample + "\n" + sample.replace("cpu_us=77", "cpu_us=78")).encode())
            == [progress_unavailable])
    independent = sample.replace("sample=1 ", "sample=2 ", 1)
    for bad in (sample + " private", sample.replace("system32=0", "system32=1"),
                sample.replace("cpu_us=77", "cpu_us=unknown"),
                "WB_PREFIX_PROGRESS sample=1"):
        require(failure_diagnostics(bad.encode()) == [progress_unavailable])
        require(failure_diagnostics((sample + "\n" + bad).encode()) == [progress_unavailable])
        require(failure_diagnostics((sample + "\n" + bad + "\n" + independent).encode())
                == [progress_unavailable, independent])
    print("WB_PREFIX_PROGRESS_SELF_TEST positive=3 negative=13 scope=synthetic")
    timed = "WB_PREPARE_WINEBOOT elapsed_ms=101234 outcome=success"
    timed_fail = "WB_PREPARE_WINEBOOT elapsed_ms=910123 outcome=failure"
    timed_unknown = "WB_PREPARE_WINEBOOT unavailable"
    require(failure_diagnostics(timed.encode()) == [timed])
    require(failure_diagnostics(timed_fail.encode()) == [timed_fail])
    require(failure_diagnostics((timed + "\n" + timed).encode()) == [timed])
    for invalid in (timed + " private", timed.replace("101234", "0"),
                    timed.replace("101234", "1100001"), timed.replace("success", "unknown"),
                    timed_unknown, timed + "\n" + timed_fail):
        require(failure_diagnostics(invalid.encode()) == [timed_unknown])
        require(failure_diagnostics((timed + "\n" + invalid).encode()) == [timed_unknown])
    print("WB_PREPARE_TIMING_SELF_TEST positive=3 negative=12 scope=synthetic")
    cost_off = ("WB_OBSERVER_COST phase=off1 elapsed_ms=120100 cpu_us=900 "
                "throttled_us=0 memory_start=100 memory_end=110 oom_kills=0")
    cost_on = cost_off.replace("phase=off1", "phase=on1").replace("cpu_us=900", "cpu_us=1200")
    cost_on2 = cost_on.replace("phase=on1", "phase=on2")
    cost_off2 = cost_off.replace("phase=off1", "phase=off2")
    cost_rows = [cost_off, cost_on, cost_on2, cost_off2]
    cost_sequence = "\n".join(cost_rows)
    require(failure_diagnostics(cost_sequence.encode()) == cost_rows)
    for invalid_cost in (
        cost_off, "\n".join(cost_rows[:2]), "\n".join(cost_rows[:-1]),
        "\n".join(reversed(cost_rows)), "\n".join([cost_off, cost_on2, cost_on, cost_off2]),
        cost_sequence + "\n" + cost_on,
        cost_sequence.replace("120100", "119999"), cost_sequence.replace("120100", "310001"),
        cost_sequence.replace("cpu_us=900", "cpu_us=-1"), cost_sequence + " private",
        cost_sequence + "\nWB_OBSERVER_COST phase=on2 unavailable",
        cost_sequence.replace("memory_end=110", "memory_end=unknown"),
        cost_sequence.replace("phase=on2", "phase=on1"),
    ):
        require(failure_diagnostics(invalid_cost.encode()) == ["WB_OBSERVER_COST unavailable"])
    print("WB_OBSERVER_COST_SELF_TEST positive=1 negative=13 scope=synthetic")
    client1 = "WB_OBSERVER_CLIENT phase=on1 elapsed_ms=125100 cpu_us=123456"
    client2 = client1.replace("on1", "on2")
    client_pair = client1 + "\n" + client2
    require(failure_diagnostics(client_pair.encode()) == [client1, client2])
    invalid_clients = (client1, client2 + "\n" + client1, client_pair + "\n" + client1,
                       client_pair.replace("125100", "119999"), client_pair.replace("125100", "300001"),
                       client_pair.replace("123456", "126000000"), client_pair.replace("123456", "-1"),
                       client_pair + " private", client_pair.replace("on2", "off2"),
                       client_pair + "\nWB_OBSERVER_CLIENT unavailable")
    for invalid in invalid_clients:
        require(failure_diagnostics(invalid.encode()) == ["WB_OBSERVER_CLIENT unavailable"])
    print(f"WB_OBSERVER_CLIENT_SELF_TEST positive=1 negative={len(invalid_clients)} scope=synthetic")
    process_sample = ("WB_PREFIX_PROCESS sample=1 " + " ".join((
        "init=1", "server=1", "other=0", "init_ticks=8", "server_ticks=18", "other_ticks=0",
        "init_runnable=0", "init_sleeping=1", "init_blocked=0", "init_other=0",
        "init_wait_futex=1", "init_wait_child=0", "init_wait_timer=0",
        "init_wait_io=0", "init_wait_unknown=0",
        "setup=0", "setup_ticks=0", "services=0", "services_ticks=0",
        "setup_preinstall=0", "setup_defaultinstall=0", "setup_wow64install=0", "setup_unknown=0",
    )))
    unavailable = "WB_PREFIX_PROCESS sample=1 unavailable"
    max_process_sample = process_sample.replace("other=0 ", f"other={PROCESS_LIMIT - 2} ", 1)
    require(failure_diagnostics((process_sample + "\n" + process_sample + " private\n").encode())
            == [process_sample])
    require(failure_diagnostics(unavailable.encode()) == [unavailable])
    require(failure_diagnostics(max_process_sample.encode()) == [max_process_sample])
    conflict = process_sample.replace("init_ticks=8", "init_ticks=9")
    require(failure_diagnostics((process_sample + "\n" + conflict).encode()) == [unavailable])
    empty_census = "WB_PREFIX_PROCESS sample=1 " + " ".join(f"{field}=0" for field in PROCESS_FIELDS)
    for bad in (
        process_sample.replace("init_sleeping=1", "init_sleeping=2"),
        process_sample.replace("init_wait_futex=1", "init_wait_futex=2"),
        process_sample.replace("other=0 ", f"other={PROCESS_LIMIT - 1} ", 1),
        process_sample.replace("other_ticks=0", "other_ticks=3"),
        process_sample.replace("init_runnable=0 init_sleeping=1", "init_runnable=1 init_sleeping=0"),
        empty_census,
    ):
        require(failure_diagnostics(bad.encode()) == [unavailable])
        require(failure_diagnostics((process_sample + "\n" + bad).encode()) == [unavailable])
    classified = process_sample.replace("other=0 ", "other=2 ", 1).replace("other_ticks=0", "other_ticks=30")
    classified = classified.replace("setup=0 setup_ticks=0 services=0 services_ticks=0",
                                    "setup=1 setup_ticks=12 services=1 services_ticks=18")
    classified = classified.replace("setup_unknown=0", "setup_unknown=1")
    require(failure_diagnostics(classified.encode()) == [classified])
    known_phase = classified.replace("setup_unknown=1", "setup_unknown=0").replace("setup_preinstall=0", "setup_preinstall=1")
    require(failure_diagnostics(known_phase.encode()) == [known_phase])
    for bad in (
        classified.replace("setup=1", "setup=2"),
        classified.replace("setup_ticks=12", "setup_ticks=13"),
        classified.replace("services=1", "services=0"),
        classified.replace("setup_unknown=1", "setup_unknown=0"),
        classified.replace("setup_preinstall=0", "setup_preinstall=1"),
    ):
        require(failure_diagnostics(bad.encode()) == [unavailable])
        require(failure_diagnostics((classified + "\n" + bad).encode()) == [unavailable])
    print("WB_PREFIX_PROCESS_SELF_TEST positive=5 negative=23 scope=synthetic")
    require(failure_diagnostics(b"WB_SERVICE_DIAGNOSTIC observation_deadline\n"
                                b"WB_SERVICE_DIAGNOSTIC observation_deadline private\n")
            == ["WB_SERVICE_DIAGNOSTIC observation_deadline"])
    require(failure_diagnostics(b"WB_SERVICE_DIAGNOSTIC prefix_init_deadline_status\n"
                                b"WB_SERVICE_DIAGNOSTIC prefix_init_watchdog_none\n"
                                b"WB_SERVICE_DIAGNOSTIC prefix_init_unknown_status\n"
                                b"WB_SERVICE_DIAGNOSTIC prefix_init_watchdog_term private\n")
            == ["WB_SERVICE_DIAGNOSTIC prefix_init_deadline_status",
                "WB_SERVICE_DIAGNOSTIC prefix_init_watchdog_none"])
    require(failure_diagnostics(b"WB_SERVICE_DIAGNOSTIC prefix_init_watchdog_term\n"
                                b"WB_SERVICE_DIAGNOSTIC prefix_init_watchdog_kill\n"
                                b"timeout: sending signal KILL to command 'env'\n")
            == ["WB_SERVICE_DIAGNOSTIC prefix_init_watchdog_kill",
                "WB_SERVICE_DIAGNOSTIC prefix_init_watchdog_term"])
    require(failure_diagnostics(b"WB_SERVICE_DIAGNOSTIC editor_process_timeout\n"
                                b"WB_SERVICE_DIAGNOSTIC sampler_event_attempts_exhausted\n"
                                b"WB_SERVICE_DIAGNOSTIC sampler_event_bytes_changed private\n"
                                b"WB_SERVICE_API_STAGE keyboard\n"
                                b"WB_SERVICE_API_STAGE keyboard private\n"
                                b"WB_SERVICE_API_STAGE private\n")
            == ["WB_SERVICE_API_STAGE keyboard", "WB_SERVICE_DIAGNOSTIC editor_process_timeout",
                "WB_SERVICE_DIAGNOSTIC sampler_event_attempts_exhausted"])
    keyboard_labels = ("keyboard_policy_denied", "keyboard_auth_denied", "keyboard_server_error", "keyboard_target_unresolved_or_inactive", "keyboard_http_other", "keyboard_transport_failed", "keyboard_deadline", "keyboard_response_invalid", "keyboard_receipt_invalid", "keyboard_trace_reused")
    for label in keyboard_labels:
        marker = "WB_SERVICE_DIAGNOSTIC " + label
        require(failure_diagnostics((marker + "\n" + marker + " private\n").encode()) == [marker])
    require(failure_diagnostics(b"WB_SERVICE_DIAGNOSTIC keyboard_private\n") == [])
    print("WB_SERVICE_SELF_TEST serial_positive=1 serial_negative=13 "
          "effect_positive=3 effect_negative=5 keyboard_projection_positive=10 "
          "keyboard_projection_negative=11 scope=synthetic")


def witness(kernel, busybox, release, rootfs, transfer=None, cpu_model="max", service=None):
    require(cpu_model in ("max", "Nehalem"))
    require(transfer is not None or cpu_model == "max")
    require(not service or (transfer is not None and cpu_model == "Nehalem"))
    print(f"WB_ENGINE_CPU model={cpu_model} accel=tcg", flush=True)
    stage = "inputs"
    process = None
    try:
        require(kernel.is_file() and busybox.is_file() and rootfs.is_file())
        require(0 < rootfs.stat().st_size <= (12 if transfer else 4) * 1024**3)
        transfer_before = None
        if transfer:
            require(transfer.is_file() and not transfer.is_symlink())
            require(0 < transfer.stat().st_size <= 8 * 1024**3)
            transfer_before = file_digest(transfer)
            print(f"WB_WINE_MEDIA input_sha256={transfer_before}")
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
            extra = ["-drive", f"file={transfer},format=raw,if=none,id=transfer,readonly=on",
                     "-device", "virtio-blk-pci,drive=transfer"] if transfer else []
            kernel_args = "console=ttyS0,115200 rdinit=/init panic=1 quiet loglevel=3"
            if service == "fresh":
                kernel_args += " winebot.fresh_prefix=1"
            process = subprocess.Popen([
                qemu, "-no-user-config", "-nodefaults", "-machine", "q35,accel=tcg",
                "-cpu", cpu_model, "-m", "4096M" if transfer else "2048M", "-smp", "2", "-display", "none",
                "-monitor", "none", "-nic", "none", "-no-reboot", "-S",
                "-serial", f"file:{serial}", "-qmp", f"unix:{qmp_path},server=on,wait=off",
                "-drive", f"file={overlay},format=qcow2,if=none,id=root",
                "-device", "virtio-blk-pci,drive=root",
                "-drive", f"file={effect},format=raw,if=none,id=effect",
                "-device", "virtio-blk-pci,drive=effect",
                *extra,
                "-kernel", str(kernel), "-initrd", str(archive),
                "-append", kernel_args,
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
                        connection.settimeout(2100 if service else 1500 if transfer else 420)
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
                verify_serial(raw, wine=bool(transfer))
                if transfer:
                    verify_wine_serial(raw, service=service)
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
                if transfer:
                    effect_path = "/userdata/winebot-candidate-probe.txt" if service else "/wine-receipt"
                    wine_value = subprocess.check_output(
                        ["debugfs", "-R", f"cat {effect_path}", str(effect)],
                        stderr=subprocess.DEVNULL, timeout=15)
                    require(file_digest(transfer) == transfer_before)
                    if service == "fresh":
                        receipt = subprocess.check_output(
                            ["debugfs", "-R", "cat /fresh-prefix-receipt", str(effect)],
                            stderr=subprocess.DEVNULL, timeout=15)
                        root_entries = subprocess.check_output(
                            ["debugfs", "-R", "ls -p /", str(effect)],
                            stderr=subprocess.DEVNULL, timeout=15)
                        verify_fresh_prefix_effect(receipt, wine_value, root_entries)
                        print("WB_FRESH_PREFIX_EFFECT host_readback=pass transfer_unchanged=true")
                    elif service == "prepared":
                        bootstrap_value = subprocess.check_output(
                            ["debugfs", "-R", "cat /bootstrap/wine-receipt", str(effect)],
                            stderr=subprocess.DEVNULL, timeout=15)
                        verify_wine_effect(bootstrap_value)
                        verify_service_effect(wine_value)
                        print("WB_SERVICE_PREFIX_EFFECT host_readback=pass")
                        print("WB_SERVICE_EFFECT host_readback=pass transfer_unchanged=true")
                    else:
                        verify_wine_effect(wine_value)
                        print("WB_WINE_EFFECT host_readback=pass transfer_unchanged=true")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=10)
                if serial.is_file() and serial.stat().st_size <= 2 * 1024 * 1024:
                    for marker in failure_diagnostics(serial.read_bytes()):
                        print(marker)
        require(not os.path.exists(directory))
        if service == "fresh":
            print("WB_ENGINE_RESULT pass scope=stock_qemu_unassisted_first_start_readiness wine=true cre=false")
        elif service == "prepared":
            print("WB_ENGINE_RESULT pass scope=stock_qemu_prepared_prefix_service wine=true cre=false")
        elif transfer:
            print("WB_ENGINE_RESULT pass scope=stock_qemu_instrumented_image_cmd wine=true cre=false")
        else:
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
    elif len(sys.argv) in (5, 6, 7, 8):
        model = sys.argv[6] if len(sys.argv) >= 7 else "max"
        service = None
        if len(sys.argv) == 8:
            service = {"--service": "prepared", "--fresh-prefix-service": "fresh"}.get(sys.argv[7])
            if service is None or model != "Nehalem":
                sys.exit(2)
        if model not in ("max", "Nehalem"):
            sys.exit(2)
        sys.exit(witness(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], Path(sys.argv[4]),
                         Path(sys.argv[5]) if len(sys.argv) >= 6 else None, model, service))
    else:
        sys.exit(2)

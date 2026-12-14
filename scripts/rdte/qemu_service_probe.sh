#!/bin/sh
# Run after image admission in the offline QEMU guest or hosted Linux control.
set -eu
host_control=0
case "$#:${3:-}" in
    2:) fresh_prefix=0 ;;
    3:--fresh-prefix) fresh_prefix=1 ;;
    4:--fresh-prefix-host) fresh_prefix=1; host_control=1 ;;
    *) exit 2 ;;
esac
image=$1
source=$2
witness_dir=/usr/local/lib/wb-witness
effect_dir=/effect
scratch=/run
state=/var/lib/wb-service
name=wb-wine-service
if [ "$host_control" = 1 ]; then
    control=$4
    test -d "$control"
    test "$control" = "$(realpath "$control")"
    witness_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
    effect_dir=$control/effect
    scratch=$control/run
    state=$control/state
    name=wb-$(basename -- "$control")
    mkdir -m 0700 "$effect_dir" "$scratch"
fi
probe=$witness_dir/qemu_service_journey.py
effect=$effect_dir/userdata/winebot-candidate-probe.txt
prefix_receipt=$effect_dir/fresh-prefix-receipt
writer=synthetic-qemu-writer-local-only
observer=synthetic-qemu-observer-local-only
stage=state
container=

target_namespace() {
    pid=$(docker inspect --format '{{.State.Pid}}' "$container") || return 1
    case "$pid" in ''|*[!0-9]*) return 1 ;; esac
    test "$pid" -gt 1 || return 1
    network=/proc/$pid/ns/net
    target_network=$(readlink "$network") || return 1
    test "$target_network" != "$(readlink /proc/self/ns/net)" || return 1
    printf '%s\n' "$network"
}

guest_client() {
    namespace=$(target_namespace) || return 1
    if [ "$1" = observe ]; then
        env -u WB_WITNESS_TOKEN WB_OBSERVER_TOKEN="$observer" WB_OBSERVER_PHASE="$phase" timeout -k 5s 300s \
            nsenter --net="$namespace" -- python3 "$probe" "$1" "$source" "$effect"
    else
        WB_WITNESS_TOKEN="$writer" WB_OBSERVER_TOKEN="$observer" WB_WITNESS_ARTIFACT_ROOT="$state/artifacts" timeout -k 5s "$2" \
            nsenter --net="$namespace" -- python3 "$probe" "$1" "$source" "$effect"
    fi
}

api_health() {
    namespace=$(target_namespace) || return 1
    # Join only the loopback namespace of the exact offline test container.
    # Run the read-only request as a guest process, independently of Docker exec.
    WB_WITNESS_TOKEN="$writer" timeout -k 2s 18s \
        nsenter --net="$namespace" -- python3 - "$1" "$state/artifacts" "$fresh_prefix" 2>/dev/null <<'PY'
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

mode, artifact_root, fresh_prefix = sys.argv[1:]


def emit(label):
    if mode == "diagnose":
        print("WB_SERVICE_DIAGNOSTIC " + label, flush=True)


if mode == "diagnose":
    root = Path(artifact_root).resolve()
    try:
        path = next(root.glob("sessions/*/logs/api.log")).resolve()
        if not path.is_relative_to(root):
            raise OSError("invalid log location")
        with path.open("rb") as log:
            log.seek(max(path.stat().st_size - 32768, 0))
            tail = log.read(32768)
        if b"Application startup failed" in tail:
            emit("api_startup_failed")
        elif b"Application startup complete" in tail:
            emit("api_startup_complete")
        else:
            emit("api_startup_unknown")
    except (OSError, StopIteration):
        emit("api_log_unavailable")

token = os.environ["WB_WITNESS_TOKEN"]
request = urllib.request.Request("http://127.0.0.1:8000/health", headers={"X-API-Key": token})
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    with opener.open(request, timeout=12) as response:
        health = json.loads(response.read(262144))
        prefix_ready = fresh_prefix == "0" or (
            response.status == 200 and health.get("wineprefix") == "ready"
        )
    if health.get("status") == "ok" and health.get("invariants_ok") is True and prefix_ready:
        emit("health_ready_on_final_check")
        raise SystemExit(0)
    for label, healthy in (
        ("health_prefix", health.get("wineprefix") == "ready"),
        ("health_display", health.get("x11") == "connected"),
        ("health_tools", health.get("tools", {}).get("ok") is True),
        ("health_storage", health.get("storage", {}).get("ok") is True),
        ("health_security", not health.get("security_warning")),
        ("health_invariants", health.get("invariants_ok") is True),
    ):
        if not healthy:
            emit(label)
    emit("health_degraded")
except urllib.error.HTTPError as error:
    emit("health_auth" if error.code in (401, 403) else "health_http_error")
except TimeoutError:
    emit("health_timeout")
except urllib.error.URLError as error:
    emit("health_timeout" if isinstance(error.reason, TimeoutError) else "health_unreachable")
except (AttributeError, ValueError):
    emit("health_unparseable")
raise SystemExit(0 if mode == "diagnose" else 1)
PY
}

diagnose_readiness() {
    log=$scratch/wb-service.log
    docker logs --tail 200 "$container" >"$log" 2>&1 || :
    if grep -Fxq 'WINE_PREFIX_DIAGNOSTIC stage=init_failed' "$log"; then
        echo WB_SERVICE_DIAGNOSTIC prefix_init_failed
        prefix_status=$(sed -nE 's/^WINE_PREFIX_DIAGNOSTIC stage=init_status branch=wine11 class=([a-z_]+)$/\1/p' "$log")
        case "$prefix_status" in
            deadline_status|kill_status|wrapper_status|spawn_status|nonzero_status)
                printf 'WB_SERVICE_DIAGNOSTIC prefix_init_%s\n' "$prefix_status" ;;
        esac
        for signal in none term kill; do
            if grep -Fxq "WINE_PREFIX_DIAGNOSTIC stage=init_watchdog branch=wine11 signal=$signal" "$log"; then
                echo "WB_SERVICE_DIAGNOSTIC prefix_init_watchdog_$signal"
            fi
        done
    elif grep -Eq '^WINEBOT_STARTUP_ERROR stage=(configuration|infrastructure|wine|services)(/[^[:space:]]+)? rc=[0-9]+$' "$log"; then
        echo WB_SERVICE_DIAGNOSTIC entrypoint_failed
    elif grep -Fq 'Pass 4: Service Startup' "$log"; then
        echo WB_SERVICE_DIAGNOSTIC reached_services
    elif grep -Fq 'Pass 3: Wine Environment' "$log"; then
        echo WB_SERVICE_DIAGNOSTIC reached_wine
    elif grep -Fq 'Pass 2: Infrastructure' "$log"; then
        echo WB_SERVICE_DIAGNOSTIC reached_infrastructure
    else
        echo WB_SERVICE_DIAGNOSTIC startup_stage_unknown
    fi

    if [ "$(docker inspect --format '{{.State.Running}}' "$container")" = true ]; then
        api_health diagnose || echo WB_SERVICE_DIAGNOSTIC inspection_failed
    else
        echo WB_SERVICE_DIAGNOSTIC container_exited
        if [ "$(docker inspect --format '{{.State.OOMKilled}}' "$container")" = true ]; then
            echo WB_SERVICE_DIAGNOSTIC container_oom
        fi
    fi
}

verify_no_service_containers() {
    if [ "$host_control" = 1 ]; then
        existing_containers=$(docker ps -aq --filter "name=^/$name$")
    else
        existing_containers=$(docker ps -aq)
    fi
    test -z "$existing_containers"
}

cleanup() {
    rc=$?
    trap - EXIT
    if [ "$rc" -ne 0 ]; then
        printf 'WB_SERVICE_FAIL stage=%s\n' "$stage"
        if [ -n "$container" ]; then
            if [ "$stage" = readiness ]; then
                diagnose_readiness
            fi
            guest_client shutdown 35s >/dev/null 2>&1 || :
            timeout -k 5s 45s docker rm -f "$container" >/dev/null 2>&1 || :
        fi
    fi
    exit "$rc"
}
trap cleanup EXIT
test ! -e "$state"
test ! -e "$effect_dir/userdata"
mkdir -m 0700 "$state" "$effect_dir/userdata"
for dir in prefix home config artifacts shared; do
    mkdir -m 0700 "$state/$dir"
done
timeout -k 5s 30s docker run --rm --pull=never --network none --read-only \
    --user 0:0 --cap-drop ALL --cap-add CHOWN --security-opt no-new-privileges \
    --pids-limit 32 --memory 128m \
    --mount "type=bind,src=$state/prefix,dst=/state/prefix" \
    --mount "type=bind,src=$state/home,dst=/state/home" \
    --mount "type=bind,src=$state/config,dst=/state/config" \
    --mount "type=bind,src=$effect_dir/userdata,dst=/state/userdata" \
    --mount "type=bind,src=$state/artifacts,dst=/state/artifacts" \
    --mount "type=bind,src=$state/shared,dst=/state/shared" \
    --entrypoint /bin/sh "$image" /scripts/layers/prepare-state.sh >"$scratch/wb-init.log" 2>&1
echo WB_SERVICE_STATE_READY

if [ "$fresh_prefix" = 0 ]; then
    stage=prefix_prepare
    test ! -e "$state/prefix/system.reg"
    install -d -m 0700 -o 1000 -g 1000 "$effect_dir/bootstrap"
    bootstrap_ok=0
    if timeout -k 10s 1100s docker run --rm --pull=never --network none --read-only \
        --user 1000:1000 --cap-drop ALL --security-opt no-new-privileges \
        --memory 3g --pids-limit 512 --tmpfs /tmp:rw,mode=1777,size=256m \
        --mount "type=bind,src=$state/prefix,dst=/wineprefix" \
        --mount "type=bind,src=$state/home,dst=/home/winebot" \
        --mount "type=bind,src=$effect_dir/bootstrap,dst=/effect" \
        -e HOME=/home/winebot -e WINEPREFIX=/wineprefix -e WINEARCH=win64 -e DISPLAY=:99 \
        -e WINEDEBUG=-all,err+all -e WINEDLLOVERRIDES=mscoree,mshtml= \
        --entrypoint /bin/sh "$image" -ec "$(cat "$witness_dir/wine-command-timed")" \
        >"$scratch/wb-prefix-prepare.log" 2>&1; then
        bootstrap_ok=1
    fi
    # Export at most one fixed bounded timing row; never export raw output.
    timing_rows=$(grep -c '^WB_PREPARE_WINEBOOT' "$scratch/wb-prefix-prepare.log" || :)
    if [ "$timing_rows" != 1 ] ||
       ! grep -xE 'WB_PREPARE_WINEBOOT elapsed_ms=[0-9]{1,7} outcome=(success|failure)' "$scratch/wb-prefix-prepare.log"; then
        echo WB_PREPARE_WINEBOOT unavailable
    fi
    if [ "$bootstrap_ok" != 1 ]; then
        grep -xE 'WB_CMD_STAGE (version|display|prefix|command|server_stop|server_wait|complete)' \
            "$scratch/wb-prefix-prepare.log" || :
        grep -xE 'WB_PREFIX_WATCHDOG (control_pass|control_failed|deadline|term_sent|kill_sent|child_signaled|child_success|child_nonzero)' \
            "$scratch/wb-prefix-prepare.log" || :
        exit 1
    fi
    test -s "$state/prefix/system.reg"
    printf 'winebot-v2d\r\n' | cmp -s - "$effect_dir/bootstrap/wine-receipt"
fi
test ! -e "$effect"
verify_no_service_containers
if [ "$fresh_prefix" = 0 ]; then
    echo WB_SERVICE_PREFIX_PREPARED
fi
printf 'seed\n' > "$effect"
chown 1000:1000 "$effect"

stage=launch
set --
if [ "$host_control" = 1 ]; then
    set -- --cidfile "$control/container-id"
fi
container=$(docker create "$@" --name "$name" --pull=never --network none --read-only \
    --user 1000:1000 --init --cap-drop ALL --security-opt no-new-privileges \
    --pids-limit 512 --memory 3g --memory-swap 3g --cpus 2 --shm-size 128m \
    --tmpfs /tmp:rw,nosuid,nodev,mode=1777,size=256m \
    --tmpfs /run:rw,nosuid,nodev,mode=0755,size=64m \
    --tmpfs /var/tmp:rw,nosuid,nodev,mode=1777,size=64m \
    --mount "type=bind,src=$state/prefix,dst=/wineprefix" \
    --mount "type=bind,src=$state/home,dst=/home/winebot" \
    --mount "type=bind,src=$state/config,dst=/config" \
    --mount "type=bind,src=$effect_dir/userdata,dst=/userdata" \
    --mount "type=bind,src=$state/artifacts,dst=/artifacts" \
    --mount "type=bind,src=$state/shared,dst=/winebot-shared" \
    -e HOME=/home/winebot -e WINEPREFIX=/wineprefix -e WINEARCH=win64 \
    -e DISPLAY=:99 -e SCREEN=1280x720x24 -e MODE=interactive -e BUILD_INTENT=rel \
    -e WINEBOT_RUNTIME_MODE=instrumented -e WINEBOT_STATE_MODEL=layered \
    -e WINEBOT_CONFIG_ROOT=/config -e WINEBOT_SYNC_OPENBOX_CONFIG=0 \
    -e WINEBOT_INSTANCE_CONTROL_MODE=hybrid -e WINEBOT_SESSION_CONTROL_MODE=hybrid \
    -e WINE_DPI=144 -e WINE_FONT_SMOOTHING=grayscale -e INIT_PREFIX=1 \
    -e APP_EXE=notepad.exe -e 'APP_ARGS=Z:\userdata\winebot-candidate-probe.txt' \
    -e ENABLE_API=1 -e ENABLE_VNC=1 -e WINE_INSTALL_MS_FONTS=0 \
    -e VNC_PASSWORD=synthetic-qemu-vnc-local-only \
    -e "API_TOKEN=$writer" -e "API_READONLY_TOKEN=$observer" "$image")
test "$(docker inspect --format '{{.Image}}:{{.Path}}:{{.Config.User}}:{{.HostConfig.NetworkMode}}:{{.HostConfig.ReadonlyRootfs}}' "$container")" \
    = "$image:/entrypoint.sh:1000:1000:none:true"
if [ "$fresh_prefix" = 1 ]; then
    stage=prefix_preflight
    test "$(docker inspect --format '{{.State.Status}}' "$container")" = created
    prefix_mount=$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/wineprefix"}}{{.Type}}:{{.Source}}:{{.RW}}{{end}}{{end}}' "$container")
    test "$prefix_mount" = "bind:$state/prefix:true"
    test -d "$state/prefix"
    test ! -L "$state/prefix"
    test -d "$state/home"
    test ! -L "$state/home"
    entry=$(find "$state/prefix" "$state/home" -mindepth 1 -maxdepth 1 -print -quit)
    test -z "$entry"
    test ! -e "$effect_dir/bootstrap"
    test ! -L "$effect_dir/bootstrap"
    test ! -e "$prefix_receipt"
    test ! -L "$prefix_receipt"
    echo WB_SERVICE_PREFIX_EMPTY
fi
docker start "$container" >/dev/null
echo WB_SERVICE_STARTED

stage=readiness
ready=0
readiness_start=$(date +%s)
deadline=$((readiness_start + 540))
progress_next=$readiness_start
progress_samples=0
while now=$(date +%s); [ "$now" -lt "$deadline" ]; do
    if [ "$fresh_prefix" = 1 ]; then
        workload=$(docker inspect --format '{{.State.Running}}:{{.State.Pid}}' "$container")
        case "$workload" in true:*) ;; *) exit 1 ;; esac
        if [ "$progress_samples" -lt 7 ] && [ "$now" -ge "$progress_next" ]; then
            progress_samples=$((progress_samples + 1))
            progress_next=$((now + 15))
            timeout -k 1s 2s python3 "$witness_dir/qemu_prefix_progress.py" "$state/prefix" \
                "$scratch/prefix-progress-cgroup.json" "$container" "${workload#true:}" \
                "$progress_samples" "$((now - readiness_start))" 2>/dev/null ||
                echo WB_PREFIX_PROGRESS_UNAVAILABLE
        fi
    else
        test "$(docker inspect --format '{{.State.Running}}' "$container")" = true
    fi
    if [ "$(date +%s)" -ge "$deadline" ]; then
        break
    fi
    if api_health check && [ "$(date +%s)" -lt "$deadline" ]; then
        ready=1
        break
    fi
    sleep 5
done
test "$ready" = 1
stage=api_contract
guest_client contract 100s
echo WB_SERVICE_HEALTH_READY

verify_registry_files() {
    for registry in "$state/prefix/system.reg" "$state/prefix/user.reg"; do
        test -f "$registry" && test ! -L "$registry" &&
            test "$(stat -c %s "$registry")" -gt 24 &&
            test "$(head -c 24 "$registry")" = 'WINE REGISTRY Version 2' || return 1
    done
}

if [ "$fresh_prefix" = 1 ]; then
    stage=prefix_generated
    verify_registry_files
    echo WB_SERVICE_PREFIX_GENERATED
else
    stage=gui
    guest_client journey 310s
    echo WB_SERVICE_GUI_AND_TRACE_READY

    # Same scoped service incarnation for all four intervals. No raw procfs or
    # cgroup data leaves the guest; unavailable diagnostics do not waive
    # application acceptance. This measures service CPU, not guest-client CPU.
    observer_sample() {
        sample_pid=$(docker inspect --format '{{.State.Pid}}' "$container") || return 1
        timeout -k 1s 5s python3 - "$witness_dir" "$scratch" "$container" "$sample_pid" "$1" "$2" <<'PY_OBSERVER'
import json
import sys
import time
from pathlib import Path

directory, scratch, cid, pid, phase, boundary = sys.argv[1:]
sys.path.insert(0, directory)
from qemu_prefix_progress import scoped_counters

root = Path(scratch)
path = root / ("observer-cost-" + phase + ".json")
try:
    values = scoped_counters(int(pid), cid, root / "observer-cost-cgroup.json")
    now = time.monotonic_ns() // 1_000_000
    counters = [int(value) for value in values]
    if boundary == "start":
        with path.open("x") as stream:
            json.dump([now, counters], stream)
    else:
        start, previous = json.loads(path.read_text())
        elapsed = now - start
        cpu = counters[0] - previous[0]
        throttled = counters[1] - previous[1]
        oom = counters[3] - previous[3]
        if not (120000 <= elapsed <= 310000 and min(cpu, throttled, oom) >= 0):
            raise ValueError("invalid interval")
        print(f"WB_OBSERVER_COST phase={phase} elapsed_ms={elapsed} cpu_us={cpu} "
              f"throttled_us={throttled} memory_start={previous[2]} "
              f"memory_end={counters[2]} oom_kills={oom}", flush=True)
except (OSError, ValueError, TypeError, IndexError):
    if boundary == "end":
        print(f"WB_OBSERVER_COST phase={phase} unavailable", flush=True)
PY_OBSERVER
    }

    # Counterbalanced ABBA screen, same incarnation and preserved effect.
    # A quiet baseline and B the existing read-only observer journey.
    before=$(sha256sum "$effect")
    for phase in off1 on1 on2 off2; do
        case "$phase" in
            off*) stage=observer_off ;;
            on*) stage=observer_on ;;
        esac
        observer_sample "$phase" start 2>/dev/null || :
        case "$phase" in
            off*) sleep 120 ;;
            on*) guest_client observe ;;
        esac
        observer_sample "$phase" end 2>/dev/null || echo "WB_OBSERVER_COST phase=$phase unavailable"
        printf '%s\n' "$before" | sha256sum --status -c -
        if [ "$stage" = observer_on ]; then
            api_health check
            echo WB_SERVICE_OBSERVER_ON
        else
            echo WB_SERVICE_OBSERVER_OFF
        fi
    done
fi

stage=shutdown
retired_by_api=0
shutdown_start_ms=$(python3 -c 'import time; print(time.time_ns() // 1000000)')
shutdown_rc=0
guest_client shutdown 45s >"$scratch/wb-shutdown.log" 2>&1 || shutdown_rc=$?
# Only fixed classifications leave the guest, never API bodies or arbitrary logs.
grep -xE 'WB_RETIREMENT_DIAG (request_accepted|request_auth_denied|request_policy_denied|request_http_other|request_receipt_invalid|request_transport_error)' "$scratch/wb-shutdown.log" || :
if [ "$shutdown_rc" = 0 ]; then
    wait_rc=0
    exit_status=$(timeout -k 5s 90s docker wait "$container" 2>/dev/null) || wait_rc=$?
    if [ "$wait_rc" = 0 ]; then
        case "$exit_status" in
            0|143) retired_by_api=1 ;;
            *) echo WB_RETIREMENT_DIAG exit_unexpected ;;
        esac
    else
        case "$wait_rc" in
            124|137) echo WB_RETIREMENT_DIAG wait_timeout ;;
            *) echo WB_RETIREMENT_DIAG wait_failure ;;
        esac
    fi
else
    case "$shutdown_rc" in
        124|137) echo WB_RETIREMENT_DIAG client_timeout ;;
        *) echo WB_RETIREMENT_DIAG client_failure ;;
    esac
fi
if [ "$retired_by_api" = 1 ]; then
    echo WB_SERVICE_DIAGNOSTIC retired_by_api
else
    # Inspect before host fallback so the fallback cannot manufacture evidence.
    python3 - "$state/artifacts" "$shutdown_start_ms" <<'PY'
import json
import sys
from pathlib import Path

root = Path(sys.argv[1]).resolve()
start = int(sys.argv[2])
kinds = {
    'shutdown_requested', 'wine_shutdown_requested', 'wine_shutdown_complete',
    'wine_shutdown_failed', 'wineserver_killed', 'wineserver_kill_failed',
    'wineserver_wait_failed', 'wineserver_already_stopped', 'component_shutdown_requested',
    'shutdown_scheduled', 'shutdown_signal', 'shutdown_signal_failed', 'shutdown_recorder_start',
    'novnc_proxy_stop_failed', 'websockify_stop_failed', 'x11vnc_stop_failed',
    'winedbg_stop_failed', 'gdb_stop_failed', 'openbox_stop_failed',
    'wine_explorer_stop_failed', 'xvfb_stop_failed',
}
try:
    sessions = root / "sessions"
    logs = list(sessions.glob("*/logs/lifecycle.jsonl"))
    if len(logs) != 1:
        raise OSError("ambiguous lifecycle evidence")
    path = logs[0]
    session = path.parent.parent.name
    if not path.resolve().is_relative_to(root) or not path.is_file():
        raise OSError("invalid lifecycle evidence")
    with path.open("rb") as stream:
        offset = max(path.stat().st_size - 65536, 0)
        stream.seek(offset)
        if offset:
            stream.readline(65536)
        data = stream.read(65536)
    observed = set()
    for line in data.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(event, dict):
            continue
        stamp = event.get("timestamp_epoch_ms")
        kind = event.get("kind")
        if (event.get("session_id") == session and event.get("source") == "api"
                and type(stamp) is int and stamp >= start and isinstance(kind, str)
                and kind in kinds):
            observed.add(kind)
    if not observed:
        print("WB_RETIREMENT_DIAG lifecycle_no_fresh_events")
    for kind in sorted(observed):
        print("WB_RETIREMENT_DIAG " + kind)
except OSError:
    print("WB_RETIREMENT_DIAG lifecycle_log_unavailable")
PY
    echo WB_SERVICE_DIAGNOSTIC host_retirement_required
    timeout -k 5s 45s docker stop --time 20 "$container" >/dev/null
fi
test "$(docker inspect --format '{{.State.Running}}:{{.State.OOMKilled}}' "$container")" = false:false
docker rm "$container" >/dev/null
container=
verify_no_service_containers
if [ "$fresh_prefix" = 1 ]; then
    stage=prefix_receipt
    test "$retired_by_api" = 1
    verify_registry_files
    printf 'seed\n' | cmp -s - "$effect"
    (umask 077; set -C; printf 'winebot-fresh-prefix-v1\n' > "$prefix_receipt")
fi
echo WB_SERVICE_RETIRED

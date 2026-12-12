#!/bin/sh
# Run inside the existing offline QEMU guest after image admission.
set -eu
image=$1
source=$2
probe=/usr/local/lib/wb-witness/candidate_runtime_probe.py
state=/var/lib/wb-service
name=wb-wine-service
writer=synthetic-qemu-writer-local-only
observer=synthetic-qemu-observer-local-only
stage=state
container=

shutdown() {
    timeout -k 5s 45s docker exec -i "$container" python3 - <<'PY'
import json
import os
import urllib.request

request = urllib.request.Request(
    "http://127.0.0.1:8000/lifecycle/shutdown?delay=1",
    data=b"", headers={"X-API-Key": os.environ["API_TOKEN"]}, method="POST",
)
with urllib.request.urlopen(request, timeout=30) as response:
    result = json.loads(response.read(16384))
    if response.status != 200 or result.get("status") != "shutting_down":
        raise SystemExit(1)
PY
}

api_health() {
    pid=$(docker inspect --format '{{.State.Pid}}' "$container") || return 1
    case "$pid" in ''|*[!0-9]*) return 1 ;; esac
    test "$pid" -gt 1 || return 1
    network=/proc/$pid/ns/net
    target_network=$(readlink "$network") || return 1
    test "$target_network" != "$(readlink /proc/self/ns/net)" || return 1
    # Join only the loopback namespace of the exact offline test container.
    # Run the read-only request as a guest process, independently of Docker exec.
    WB_WITNESS_TOKEN="$writer" timeout -k 2s 18s \
        nsenter --net="$network" -- python3 - "$1" "$state/artifacts" 2>/dev/null <<'PY'
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

mode, artifact_root = sys.argv[1:]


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
    if health.get("status") == "ok" and health.get("invariants_ok") is True:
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
    docker logs --tail 200 "$container" >/run/wb-service.log 2>&1 || :
    if grep -Fxq 'WINE_PREFIX_DIAGNOSTIC stage=init_failed' /run/wb-service.log; then
        echo WB_SERVICE_DIAGNOSTIC prefix_init_failed
    elif grep -Eq '^WINEBOT_STARTUP_ERROR stage=(configuration|infrastructure|wine|services)(/[^[:space:]]+)? rc=[0-9]+$' /run/wb-service.log; then
        echo WB_SERVICE_DIAGNOSTIC entrypoint_failed
    elif grep -Fq 'Pass 4: Service Startup' /run/wb-service.log; then
        echo WB_SERVICE_DIAGNOSTIC reached_services
    elif grep -Fq 'Pass 3: Wine Environment' /run/wb-service.log; then
        echo WB_SERVICE_DIAGNOSTIC reached_wine
    elif grep -Fq 'Pass 2: Infrastructure' /run/wb-service.log; then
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

cleanup() {
    rc=$?
    trap - EXIT
    if [ "$rc" -ne 0 ]; then
        printf 'WB_SERVICE_FAIL stage=%s\n' "$stage"
        if [ -n "$container" ]; then
            if [ "$stage" = readiness ]; then
                diagnose_readiness
            elif [ "$stage" = api_contract ] || [ "$stage" = gui ]; then
                grep -xE 'WINE11_CANDIDATE_PROBE category=(AssertionError|KeyError|FileNotFoundError|PermissionError|TimeoutExpired|CalledProcessError|URLError|ConnectionError|JSONDecodeError|UnicodeDecodeError|OSError|TypeError|Exception) line=[0-9]{1,4}' \
                    "/run/wb-$stage.log" || :
            fi
            shutdown >/dev/null 2>&1 || :
            timeout -k 5s 45s docker rm -f "$container" >/dev/null 2>&1 || :
        fi
    fi
    exit "$rc"
}
trap cleanup EXIT
test ! -e "$state" && test ! -e /effect/userdata
mkdir -m 0700 "$state" /effect/userdata
for dir in prefix home config artifacts shared; do
    mkdir -m 0700 "$state/$dir"
done
timeout -k 5s 30s docker run --rm --pull=never --network none --read-only \
    --user 0:0 --cap-drop ALL --cap-add CHOWN --security-opt no-new-privileges \
    --pids-limit 32 --memory 128m \
    --mount "type=bind,src=$state/prefix,dst=/state/prefix" \
    --mount "type=bind,src=$state/home,dst=/state/home" \
    --mount "type=bind,src=$state/config,dst=/state/config" \
    --mount type=bind,src=/effect/userdata,dst=/state/userdata \
    --mount "type=bind,src=$state/artifacts,dst=/state/artifacts" \
    --mount "type=bind,src=$state/shared,dst=/state/shared" \
    --entrypoint /bin/sh "$image" /scripts/layers/prepare-state.sh >/run/wb-init.log 2>&1
echo WB_SERVICE_STATE_READY

stage=prefix_prepare
test ! -e "$state/prefix/system.reg"
install -d -m 0700 -o 1000 -g 1000 /effect/bootstrap
if ! timeout -k 10s 1100s docker run --rm --pull=never --network none --read-only \
    --user 1000:1000 --cap-drop ALL --security-opt no-new-privileges \
    --memory 3g --pids-limit 512 --tmpfs /tmp:rw,mode=1777,size=256m \
    --mount "type=bind,src=$state/prefix,dst=/wineprefix" \
    --mount "type=bind,src=$state/home,dst=/home/winebot" \
    --mount type=bind,src=/effect/bootstrap,dst=/effect \
    -e HOME=/home/winebot -e WINEPREFIX=/wineprefix -e WINEARCH=win64 -e DISPLAY=:99 \
    -e WINEDEBUG=-all,err+all -e WINEDLLOVERRIDES=mscoree,mshtml= \
    --entrypoint /bin/sh "$image" -ec "$(cat /usr/local/lib/wb-witness/wine-command)" \
    >/run/wb-prefix-prepare.log 2>&1; then
    grep -xE 'WB_CMD_STAGE (version|display|prefix|command|server_stop|server_wait|complete)' \
        /run/wb-prefix-prepare.log || :
    grep -xE 'WB_PREFIX_WATCHDOG (control_pass|control_failed|deadline|term_sent|kill_sent|child_signaled|child_success|child_nonzero)' \
        /run/wb-prefix-prepare.log || :
    exit 1
fi
test -s "$state/prefix/system.reg"
printf 'winebot-v2d\r\n' | cmp -s - /effect/bootstrap/wine-receipt
test ! -e /effect/userdata/winebot-candidate-probe.txt
test -z "$(docker ps -aq)"
echo WB_SERVICE_PREFIX_PREPARED

stage=launch
container=$(docker create --name "$name" --pull=never --network none --read-only \
    --user 1000:1000 --init --cap-drop ALL --security-opt no-new-privileges \
    --pids-limit 512 --memory 3g --memory-swap 3g --cpus 2 --shm-size 128m \
    --tmpfs /tmp:rw,nosuid,nodev,mode=1777,size=256m \
    --tmpfs /run:rw,nosuid,nodev,mode=0755,size=64m \
    --tmpfs /var/tmp:rw,nosuid,nodev,mode=1777,size=64m \
    --mount "type=bind,src=$state/prefix,dst=/wineprefix" \
    --mount "type=bind,src=$state/home,dst=/home/winebot" \
    --mount "type=bind,src=$state/config,dst=/config" \
    --mount type=bind,src=/effect/userdata,dst=/userdata \
    --mount "type=bind,src=$state/artifacts,dst=/artifacts" \
    --mount "type=bind,src=$state/shared,dst=/winebot-shared" \
    -e HOME=/home/winebot -e WINEPREFIX=/wineprefix -e WINEARCH=win64 \
    -e DISPLAY=:99 -e SCREEN=1280x720x24 -e MODE=interactive -e BUILD_INTENT=rel \
    -e WINEBOT_RUNTIME_MODE=instrumented -e WINEBOT_STATE_MODEL=layered \
    -e WINEBOT_CONFIG_ROOT=/config -e WINEBOT_SYNC_OPENBOX_CONFIG=0 \
    -e WINEBOT_INSTANCE_CONTROL_MODE=hybrid -e WINEBOT_SESSION_CONTROL_MODE=hybrid \
    -e WINE_DPI=144 -e WINE_FONT_SMOOTHING=grayscale -e INIT_PREFIX=1 \
    -e ENABLE_API=1 -e ENABLE_VNC=1 -e WINE_INSTALL_MS_FONTS=0 \
    -e VNC_PASSWORD=synthetic-qemu-vnc-local-only \
    -e "API_TOKEN=$writer" -e "API_READONLY_TOKEN=$observer" "$image")
test "$(docker inspect --format '{{.Image}}:{{.Path}}:{{.Config.User}}:{{.HostConfig.NetworkMode}}:{{.HostConfig.ReadonlyRootfs}}' "$container")" \
    = "$image:/entrypoint.sh:1000:1000:none:true"
docker start "$container" >/dev/null
echo WB_SERVICE_STARTED

stage=readiness
ready=0
deadline=$(($(date +%s) + 540))
while [ "$(date +%s)" -lt "$deadline" ]; do
    test "$(docker inspect --format '{{.State.Running}}' "$container")" = true
    if api_health check; then
        ready=1
        break
    fi
    sleep 5
done
test "$ready" = 1
stage=api_contract
timeout -k 5s 40s docker exec -i "$container" python3 - instrumented health \
    < "$probe" >/run/wb-api_contract.log 2>&1
grep -Fxq 'WINE11_CANDIDATE mode=instrumented phase=health result=pass' /run/wb-api_contract.log
echo WB_SERVICE_HEALTH_READY

stage=gui
timeout -k 5s 150s docker exec -i "$container" python3 - instrumented journey \
    < "$probe" >/run/wb-gui.log 2>&1
grep -Fxq 'WINE11_CANDIDATE mode=instrumented phase=journey result=pass' /run/wb-gui.log
grep -Fxq 'WINE11_CANDIDATE_TRACE mode=instrumented result=pass' /run/wb-gui.log
echo WB_SERVICE_GUI_AND_TRACE_READY

# The separate API client shares the loopback namespace only. It receives no
# writable state mounts or writer credential. Sample once per second after
# a matching 30-second quiet interval, allowing for the HTTP request time.
for observation in off on; do
    stage="observer_$observation"
    timeout -k 5s 150s docker run --rm -i --pull=never --network "container:$container" \
        --read-only --user 1000:1000 --cap-drop ALL --security-opt no-new-privileges \
        --pids-limit 32 --memory 128m --entrypoint python3 "$image" - \
        "$source" "$observation" "$observer" >/run/wb-observer.log 2>&1 <<'PY'
import json
import sys
import time
import urllib.error
import urllib.request

source, observation, token = sys.argv[1:]


def request(path, headers, body=None):
    request = urllib.request.Request("http://127.0.0.1:8000" + path, data=body, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            return response.status, json.loads(response.read(262144))
    except urllib.error.HTTPError as error:
        return error.code, None


if request("/health/runtime", {})[0] not in (401, 403):
    raise SystemExit(1)
if observation == "off":
    time.sleep(30)
else:
    read_headers = {"X-API-Key": token}
    write_headers = {**read_headers, "Content-Type": "application/json"}
    for _ in range(30):
        status, data = request("/health/runtime", read_headers)
        if status != 200 or data["source_revision"] != source or data["mode"] != "instrumented":
            raise SystemExit(1)
        status, data = request("/input/trace/windows/status", read_headers)
        if status != 200 or data["running"] is not True or data["backend"] != "ahk":
            raise SystemExit(1)
        if request("/input/key", write_headers, b'{"keys":"must-not-be-delivered"}')[0] != 403:
            raise SystemExit(1)
        time.sleep(1)
PY
    timeout -k 5s 40s docker exec -i "$container" python3 - instrumented replay \
        < "$probe" >/run/wb-replay.log 2>&1
    grep -Fxq 'WINE11_CANDIDATE mode=instrumented phase=replay result=pass' /run/wb-replay.log
    printf 'WB_SERVICE_OBSERVER_%s\n' "$(printf '%s' "$observation" | tr 'a-z' 'A-Z')"
done

stage=shutdown
shutdown >/run/wb-shutdown.log 2>&1
exit_status=$(timeout -k 5s 90s docker wait "$container")
# The accepted API operation terminates PID 1 with SIGTERM; the Docker init
# process may preserve that status rather than translate it to zero.
case "$exit_status" in 0|143) ;; *) exit 1 ;; esac
test "$(docker inspect --format '{{.State.Running}}:{{.State.OOMKilled}}' "$container")" = false:false
docker rm "$container" >/dev/null
container=
test -z "$(docker ps -aq)"
echo WB_SERVICE_RETIRED

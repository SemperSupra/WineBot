#!/usr/bin/env bash
# Source-exact, public-only CRE-compatible OCI sidecar vs real WineBot GUI.
# Parallel mode selection is owned by the workflow matrix; no registry writes.
set -euo pipefail
export DOCKER_BUILD_RECORD_UPLOAD=false

fail() { printf 'WINEBOT_CRE_BRIDGE mode=%s stage=%s result=fail\n' "${mode:-unknown}" "$1" >&2; exit 1; }
[[ $# == 1 ]] || fail invalid_arguments
mode=$1
[[ $mode == runtime || $mode == instrumented ]] || fail invalid_mode
[[ ${GITHUB_ACTIONS:-} == true && ${GITHUB_EVENT_NAME:-} == pull_request ]] || fail public_pr_only
[[ ${GITHUB_RUN_ID:-} =~ ^[0-9]+$ && ${GITHUB_RUN_ATTEMPT:-} =~ ^[0-9]+$ ]] || fail missing_run_identity
source_sha=$(git rev-parse HEAD)
[[ $source_sha =~ ^[a-f0-9]{40}$ && $source_sha == "${CRE_SOURCE_SHA:-}" ]] || fail source_mismatch
git diff --quiet --exit-code || fail modified_source
[[ -f scripts/cre/sidecar_probe.py ]] || fail missing_probe
# A separate source owner gates every publication; smoke must never enable it.
if output=$(env GITHUB_EVENT_NAME=push GITHUB_REF=refs/heads/rdte/r066-installer-integrated-20261127 \
    bash scripts/ci/publish-candidate-images.sh 2>&1); then
    fail publication_accepted
fi
[[ $output == 'WINE11_CANDIDATE stage=pre_hardware_admission_required result=fail' ]] || fail publication_guard_changed

work=$(mktemp -d)
project="winebot-cre-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}-${mode}"
probe_name="${project}-sidecar"
verify_name="${project}-verifier"
workcell_label="org.winebot.cre.workcell=$project"
created_volumes=()
started=0
cleanup() {
    # Emergency cleanup only touches exact names owned by this run.
    for owned_name in "$probe_name" "$verify_name"; do
        if [[ $(docker inspect --type container --format '{{index .Config.Labels "org.winebot.cre.workcell"}}' "$owned_name" 2>/dev/null) == "$project" ]]; then
            docker rm -f "$owned_name" >/dev/null 2>&1 || true
        fi
    done
    if ((started)); then
        docker compose -p "$project" -f compose/disposable.yml down --remove-orphans > /dev/null 2>&1 || true
    fi
    for volume in "${created_volumes[@]}"; do
        docker volume rm "$volume" >/dev/null 2>&1 || true
    done
    rm -rf "$work"
}
trap cleanup EXIT

# Use the same admitted public WineHQ 11 base and exact local source as the
# owning candidate workflow, but one mode per standard runner in parallel.
docker build --file docker/base.Dockerfile --target runtime \
    --tag winebot-base:cre-bridge . > "$work/base-build.log" 2>&1 || fail base_build
build_date=$(date -u +%Y-%m-%dT%H:%M:%SZ)
docker build --file docker/Dockerfile --target "intent-$mode" \
    --build-arg BASE_IMAGE=winebot-base:cre-bridge \
    --build-arg "VCS_REF=$source_sha" --build-arg "BUILD_DATE=$build_date" \
    --build-arg SOURCE_REPO=https://github.com/SemperSupra/WineBot \
    --tag "winebot:cre-bridge-$mode" . > "$work/mode-build.log" 2>&1 || fail mode_build
export WINEBOT_RUNTIME_IMAGE
WINEBOT_RUNTIME_IMAGE=$(docker image inspect --format '{{.Id}}' "winebot:cre-bridge-$mode")
[[ $WINEBOT_RUNTIME_IMAGE =~ ^sha256:[a-f0-9]{64}$ ]] || fail missing_local_image
export WINEBOT_RUNTIME_MODE="$mode"
export WINEBOT_API_TOKEN='cre-wine11-public-synthetic-writer'
export WINEBOT_API_READONLY_TOKEN='cre-wine11-public-synthetic-observer'
export WINEBOT_VNC_PASSWORD='cre-wine11-public-synthetic-vnc'
export WINEBOT_PREFIX_VOLUME="$project-prefix"
export WINEBOT_HOME_VOLUME="$project-home"
export WINEBOT_CONFIG_VOLUME="$project-config"
export WINEBOT_USERDATA_VOLUME="$project-userdata"
export WINEBOT_ARTIFACT_VOLUME="$project-artifacts"
export WINEBOT_SHARED_VOLUME="$project-shared"
volumes=("$WINEBOT_PREFIX_VOLUME" "$WINEBOT_HOME_VOLUME" "$WINEBOT_CONFIG_VOLUME" \
    "$WINEBOT_USERDATA_VOLUME" "$WINEBOT_ARTIFACT_VOLUME" "$WINEBOT_SHARED_VOLUME")
for volume in "${volumes[@]}"; do
    if docker volume inspect "$volume" >/dev/null 2>&1; then fail occupied_volume; fi
    docker volume create "$volume" >/dev/null || fail create_volume
    created_volumes+=("$volume")
done
compose=(docker compose -p "$project" -f compose/disposable.yml)
"${compose[@]}" config --quiet >/dev/null 2>&1 || fail invalid_compose
started=1
"${compose[@]}" up --no-build --detach --wait --wait-timeout 240 >"$work/start.log" 2>&1 || fail winebot_start
cid=$("${compose[@]}" ps -q winebot)
[[ -n $cid && $(docker inspect --format '{{.Image}}' "$cid") == "$WINEBOT_RUNTIME_IMAGE" ]] || fail wrong_target
[[ $(docker inspect --format '{{.HostConfig.ReadonlyRootfs}}' "$cid") == true ]] || fail writable_winebot
wine_version=$(timeout -k 3s 10s docker exec "$cid" wine --version 2>"$work/wine-version.log") || fail actual_wine_version
[[ $wine_version =~ ^wine-([0-9]+)\. ]] || fail actual_wine_version
(( BASH_REMATCH[1] >= 11 )) || fail actual_wine_below_11
printf 'WINEBOT_CRE_BRIDGE mode=%s stage=actual_wine11plus result=pass\n' "$mode"
network="${project}_session"
[[ $(docker network inspect --format '{{.Internal}}' "$network") == true ]] || fail target_network_not_internal

# A real Windows GUI application, not a mocked API.  Do not emit raw app logs.
if ! timeout -k 5s 80s docker exec -i "$cid" python3 - >"$work/fixture.log" 2>&1 <<'PY'
import os
import subprocess
import time
from pathlib import Path

for filename, seed in (
    ('cre-wine11-fixture.txt', 'seed\n'),
    ('cre-wine11-sibling.txt', 'sibling seed\n'),
):
    path = Path('/userdata') / filename
    path.write_text(seed, encoding='utf-8')
    with open(os.devnull, 'wb') as quiet:
        subprocess.Popen(['wine', 'notepad.exe', 'Z:\\userdata\\' + filename],
                         stdout=quiet, stderr=quiet)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        result = subprocess.run(
            ['xdotool', 'search', '--onlyvisible', '--name', filename],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
        if result.returncode == 0:
            break
        time.sleep(0.2)
    else:
        raise AssertionError('notepad_missing')
print('CRE_FIXTURE_READY')
PY
then
    fail original_gui_unavailable
fi
grep -Fxq 'CRE_FIXTURE_READY' "$work/fixture.log" || fail original_gui_unavailable
session=$(docker exec "$cid" sh -c 'basename "$(cat /tmp/winebot_current_session)"') || fail missing_session
[[ $session =~ ^[A-Za-z0-9_-]{1,95}$ ]] || fail invalid_session

# Probe is a distinct locked-down container with a single API credential,
# no guest state/volume mounts, no Docker socket and no extra network.
run_sidecar() {
    local phase=$1 role=$2 token log
    case "$role" in
        observer) token=$WINEBOT_API_READONLY_TOKEN ;;
        operator) token=$WINEBOT_API_TOKEN ;;
        *) fail invalid_probe_role ;;
    esac
    log="$work/$phase.log"
    if ! timeout -k 5s 65s docker run --rm --name "$probe_name" \
        --network "$network" --label "$workcell_label" --user 1000:1000 \
        --read-only --cap-drop ALL --security-opt no-new-privileges:true \
        --pids-limit 32 --memory 128m --memory-swap 128m --cpus 0.5 \
        --mount "type=bind,src=$PWD/scripts/cre/sidecar_probe.py,dst=/cre-probe.py,readonly" \
        --env "CRE_FIXTURE_TOKEN=$token" --env "CRE_FIXTURE_SOURCE=$source_sha" \
        --env "CRE_FIXTURE_SESSION=$session" \
        --entrypoint python3 "$WINEBOT_RUNTIME_IMAGE" \
        -B /cre-probe.py "$mode" "$phase" >"$log" 2>&1; then
        if [[ $phase == missing-target ]]; then
            # Report only the fixed allowlisted result markers, never raw logs.
            grep -E "^WINEBOT_CRE_BRIDGE mode=$mode check=missing_(xdotool|ahk)_(refusal|hook_absence) result=(pass|fail)$" "$log" || true
            printf 'WINEBOT_CRE_BRIDGE mode=%s phase=missing-target result=fail\n' "$mode"
            return 1
        fi
        printf 'WINEBOT_CRE_BRIDGE mode=%s stage=%s_probe result=fail\n' "$mode" "$phase" >&2
        return 1
    fi
    if [[ $phase == missing-target ]]; then
        grep -E "^WINEBOT_CRE_BRIDGE mode=$mode check=missing_(xdotool|ahk)_(refusal|hook_absence) result=(pass|fail)$" "$log" || fail missing_target_receipt
    fi
    if ! grep -Fxq "WINEBOT_CRE_BRIDGE mode=$mode phase=$phase result=pass" "$log"; then
        printf 'WINEBOT_CRE_BRIDGE mode=%s stage=%s_receipt result=fail\n' "$mode" "$phase" >&2
        return 1
    fi
    printf 'WINEBOT_CRE_BRIDGE mode=%s phase=%s result=pass\n' "$mode" "$phase"
}

# Independent read-only byte check in a THIRD container, outside WineBot and
# CRE, without API credentials, Docker socket, guest process namespace or net.
verify_saved() {
    local expected=$1 stage=$2 filename=${3:-cre-wine11-fixture.txt}
    case "$filename" in
        cre-wine11-fixture.txt|cre-wine11-sibling.txt) ;;
        *) fail invalid_verifier_fixture ;;
    esac
    if ! timeout -k 5s 35s docker run --rm --name "$verify_name" --label "$workcell_label" --network none --user 1000:1000 \
        --read-only --cap-drop ALL --security-opt no-new-privileges:true \
        --pids-limit 16 --memory 96m --memory-swap 96m --cpus 0.25 \
        --mount "type=volume,src=$WINEBOT_USERDATA_VOLUME,dst=/verify,readonly" \
        --env "CRE_EXPECTED_TEXT=$expected" --env "CRE_VERIFY_FILENAME=$filename" \
        --entrypoint python3 "$WINEBOT_RUNTIME_IMAGE" -B -c '
import os
import time
from pathlib import Path
deadline = time.monotonic() + 8
while True:
    raw = (Path("/verify") / os.environ["CRE_VERIFY_FILENAME"]).read_bytes()
    text = raw.decode("utf-16") if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else raw.decode("utf-8-sig")
    if text == os.environ["CRE_EXPECTED_TEXT"]:
        break
    assert time.monotonic() < deadline
    time.sleep(0.2)
print("CRE_INDEPENDENT_BYTES_PASS")
' >"$work/verify.log" 2>&1; then
        printf 'WINEBOT_CRE_BRIDGE mode=%s stage=%s result=fail\n' "$mode" "$stage" >&2
        return 1
    fi
    if ! grep -Fxq 'CRE_INDEPENDENT_BYTES_PASS' "$work/verify.log"; then
        printf 'WINEBOT_CRE_BRIDGE mode=%s stage=%s result=fail\n' "$mode" "$stage" >&2
        return 1
    fi
    printf 'WINEBOT_CRE_BRIDGE mode=%s stage=%s result=pass\n' "$mode" "$stage"
}

# Distinguish an already-corrupted baseline from a new saved effect after STOP.
# Digests stay in runner scratch; only fixed receipt markers leave this function.
snapshot_saved() {
    local phase=$1 slot=$2 filename receipt stage
    case "$phase" in before|after) ;; *) return 1 ;; esac
    case "$slot" in
        original) filename=cre-wine11-fixture.txt ;;
        sibling) filename=cre-wine11-sibling.txt ;;
        *) return 1 ;;
    esac
    receipt="$work/stop-$phase-$slot.digest"
    stage="stop_snapshot_$phase"_"$slot"
    if ! timeout -k 5s 35s docker run --rm --name "$verify_name" --label "$workcell_label" --network none --user 1000:1000 \
        --read-only --cap-drop ALL --security-opt no-new-privileges:true \
        --pids-limit 16 --memory 96m --memory-swap 96m --cpus 0.25 \
        --mount "type=volume,src=$WINEBOT_USERDATA_VOLUME,dst=/verify,readonly" \
        --env "CRE_VERIFY_FILENAME=$filename" \
        --entrypoint python3 "$WINEBOT_RUNTIME_IMAGE" -B -c '
import hashlib
import os
from pathlib import Path
with (Path("/verify") / os.environ["CRE_VERIFY_FILENAME"]).open("rb") as source:
    raw = source.read(1048577)
assert len(raw) <= 1048576
print(hashlib.sha256(raw).hexdigest())
' >"$receipt" 2>"$work/stop-snapshot.log" ||
        [[ $(wc -c <"$receipt") != 65 ]] ||
        ! LC_ALL=C grep -Eq '^[0-9a-f]{64}$' "$receipt"; then
        rm -f -- "$receipt"
        printf 'WINEBOT_CRE_BRIDGE mode=%s stage=%s result=fail\n' "$mode" "$stage" >&2
        return 1
    fi
    printf 'WINEBOT_CRE_BRIDGE mode=%s stage=%s result=pass\n' "$mode" "$stage"
}

compare_stop_snapshot() {
    local slot=$1 before after
    case "$slot" in original|sibling) ;; *) return 1 ;; esac
    before="$work/stop-before-$slot.digest"
    after="$work/stop-after-$slot.digest"
    if [[ ! -s $before || ! -s $after ]] || ! cmp -s -- "$before" "$after"; then
        printf 'WINEBOT_CRE_BRIDGE mode=%s stage=stop_%s_no_new_saved_effect result=fail\n' "$mode" "$slot" >&2
        return 1
    fi
    printf 'WINEBOT_CRE_BRIDGE mode=%s stage=stop_%s_no_new_saved_effect result=pass\n' "$mode" "$slot"
}

run_sidecar inventory observer
run_sidecar actuate operator
run_sidecar observe observer
verify_saved 'CRE WineBot source-exact actuator witness' initial_bytes
if [[ $mode == instrumented ]]; then
    run_sidecar sensor-off operator
    verify_saved 'CRE sensor disabled witness' disabled_sensor_bytes
    run_sidecar sensor-on operator
fi
verify_saved 'CRE WineBot source-exact actuator witness' pre_stop_bytes
verify_saved $'sibling seed\n' sibling_seed cre-wine11-sibling.txt
# Expiry is distinct from explicit STOP: actual elapsed time, denied effect,
# independent state readback, then a fresh authorized grant and positive edit.
run_sidecar lease-expire operator
verify_saved 'CRE WineBot source-exact actuator witness' expired_original_unchanged
verify_saved $'sibling seed\n' expired_sibling_unchanged cre-wine11-sibling.txt
run_sidecar lease-regrant operator
run_sidecar target-pair operator
verify_saved 'CRE second window selected' sibling_selected cre-wine11-sibling.txt
verify_saved 'CRE WineBot source-exact actuator witness' original_unchanged
# Keep every missing-target assertion mandatory, but do not abandon STOP
# or confirmed retirement on the first independent mismatch. A failed
# assertion must remain a terminal non-qualification after cleanup.
missing_target_ok=1
run_sidecar missing-target operator || missing_target_ok=0
verify_saved 'CRE WineBot source-exact actuator witness' missing_target_original_unchanged || missing_target_ok=0
verify_saved 'CRE second window selected' missing_target_sibling_unchanged cre-wine11-sibling.txt || missing_target_ok=0
stop_snapshot_ok=1
snapshot_saved before original || stop_snapshot_ok=0
snapshot_saved before sibling || stop_snapshot_ok=0
stop_ok=1
run_sidecar stop operator || stop_ok=0
snapshot_saved after original || stop_snapshot_ok=0
snapshot_saved after sibling || stop_snapshot_ok=0
compare_stop_snapshot original || stop_snapshot_ok=0
compare_stop_snapshot sibling || stop_snapshot_ok=0
verify_saved 'CRE WineBot source-exact actuator witness' independent_bytes || stop_ok=0
verify_saved 'CRE second window selected' sibling_after_stop cre-wine11-sibling.txt || stop_ok=0
[[ $(docker inspect --format '{{.State.OOMKilled}} {{.RestartCount}} {{.State.Running}}' "$cid") == 'false 0 true' ]] || fail target_died
# Do not declare qualification while cleanup is merely a best-effort EXIT
# trap. Require positive successful provider inventories and exact absence.
# This is Docker-scoped retirement only, not host/guest process attestation.
project_ids=$(docker ps -aq --no-trunc --filter "label=com.docker.compose.project=$project") || fail retirement_inventory_before
grep -Fxq -- "$cid" <<<"$project_ids" || fail retirement_missing_target
if ! "${compose[@]}" down --remove-orphans >"$work/down.log" 2>&1; then
    fail retirement_compose_down
fi
started=0
for volume in "${created_volumes[@]}"; do
    docker volume rm "$volume" >>"$work/down.log" 2>&1 || fail retirement_volume_remove
done
all_ids=$(docker ps -aq --no-trunc) || fail retirement_container_inventory
while IFS= read -r owned_id; do
    [[ -n $owned_id ]] || continue
    if grep -Fxq -- "$owned_id" <<<"$all_ids"; then fail retirement_container_present; fi
done <<<"$project_ids"
compose_left=$(docker ps -aq --no-trunc --filter "label=com.docker.compose.project=$project") || fail retirement_compose_inventory
probe_left=$(docker ps -aq --no-trunc --filter "label=$workcell_label") || fail retirement_probe_inventory
[[ -z $compose_left && -z $probe_left ]] || fail retirement_owned_container_present
names=$(docker ps -a --format '{{.Names}}') || fail retirement_name_inventory
for owned_name in "$probe_name" "$verify_name"; do
    if grep -Fxq -- "$owned_name" <<<"$names"; then fail retirement_named_container_present; fi
done
networks=$(docker network ls --format '{{.Name}}') || fail retirement_network_inventory
for owned_network in "$network" "${project}_front"; do
    if grep -Fxq -- "$owned_network" <<<"$networks"; then fail retirement_network_present; fi
done
remaining_volumes=$(docker volume ls --format '{{.Name}}') || fail retirement_volume_inventory
for volume in "${created_volumes[@]}"; do
    if grep -Fxq -- "$volume" <<<"$remaining_volumes"; then fail retirement_volume_present; fi
done
created_volumes=()
printf 'WINEBOT_CRE_BRIDGE mode=%s stage=retirement_confirmed_absent result=pass\n' "$mode"
# A cleanup success cannot promote a failed actuator or effect assertion.
((missing_target_ok)) || fail missing_target_refusal_or_observation
((stop_ok)) || fail stop_or_post_stop_effect
((stop_snapshot_ok)) || fail stop_snapshot_or_new_saved_effect
printf 'WINEBOT_CRE_BRIDGE mode=%s stage=qualified source=%s boundary=public-oci-interface-only result=pass\n' \
    "$mode" "$source_sha"

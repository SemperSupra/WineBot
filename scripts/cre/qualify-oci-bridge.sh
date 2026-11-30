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
        fail "${phase}_probe"
    fi
    grep -Fxq "WINEBOT_CRE_BRIDGE mode=$mode phase=$phase result=pass" "$log" || fail "${phase}_receipt"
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
        fail "$stage"
    fi
    grep -Fxq 'CRE_INDEPENDENT_BYTES_PASS' "$work/verify.log" || fail "$stage"
    printf 'WINEBOT_CRE_BRIDGE mode=%s stage=%s result=pass\n' "$mode" "$stage"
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
verify_saved 
verify_saved 'CRE second window selected' sibling_selected cre-wine11-sibling.txt
verify_saved 'CRE WineBot source-exact actuator witness' original_unchanged
run_sidecar stop operator
verify_saved 'CRE WineBot source-exact actuator witness' independent_bytes
verify_saved 'CRE second window selected' sibling_after_stop cre-wine11-sibling.txt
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
printf 'WINEBOT_CRE_BRIDGE mode=%s stage=qualified source=%s boundary=public-oci-interface-only result=pass\n' \
    "$mode" "$source_sha"
sibling seed\n' expired_sibling_unchanged cre-wine11-sibling.txt
run_sidecar lease-regrant operator
run_sidecar target-pair operator
verify_saved 'CRE second window selected' sibling_selected cre-wine11-sibling.txt
verify_saved 'CRE WineBot source-exact actuator witness' original_unchanged
run_sidecar stop operator
verify_saved 'CRE WineBot source-exact actuator witness' independent_bytes
verify_saved 'CRE second window selected' sibling_after_stop cre-wine11-sibling.txt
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
printf 'WINEBOT_CRE_BRIDGE mode=%s stage=qualified source=%s boundary=public-oci-interface-only result=pass\n' \
    "$mode" "$source_sha"

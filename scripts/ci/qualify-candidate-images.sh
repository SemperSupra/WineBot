#!/usr/bin/env bash
# Build and exercise the exact two disposable images. Only synthetic app data
# is created; logs stay on this disposable runner and are never auto-uploaded.
set -euo pipefail
export DOCKER_BUILD_RECORD_UPLOAD=false
fail() { printf 'WINE11_CANDIDATE stage=%s result=fail\n' "$1" >&2; exit 1; }
[[ "${GITHUB_ACTIONS:-}" == true ]] || fail runner_required
[[ "${GITHUB_RUN_ID:-}" =~ ^[0-9]+$ ]] || fail invalid_run
[[ "${GITHUB_RUN_ATTEMPT:-}" =~ ^[0-9]+$ ]] || fail invalid_attempt
source_sha="$(git rev-parse HEAD)"
[[ "$source_sha" =~ ^[0-9a-f]{40}$ ]] || fail invalid_source
if [ "${GITHUB_EVENT_NAME:-}" = push ]; then
    [ "$source_sha" = "${GITHUB_SHA:-}" ] || fail source_event_mismatch
else
    [ "$source_sha" = "${CANDIDATE_SOURCE_SHA:-}" ] || fail source_event_mismatch
fi
git diff --quiet --exit-code || fail modified_source
for script in scripts/bin/winebot-runtime scripts/ci/qualify-candidate-images.sh scripts/ci/qualify-candidate-launcher.sh; do
    bash -n "$script" || fail launcher_shell_syntax
done
work="$(mktemp -d)"
created_volumes=()
copyup_containers=()
project=""
cleanup() {
    if [ -n "$project" ]; then
        docker compose -p "$project" -f compose/disposable.yml down --remove-orphans >/dev/null 2>&1 || true
    fi
    for container in "${copyup_containers[@]}"; do
        docker rm "$container" >/dev/null 2>&1 || true
    done
    for volume in "${created_volumes[@]}"; do
        docker volume rm "$volume" >/dev/null 2>&1 || true
    done
    rm -rf "$work"
}
trap cleanup EXIT
mkdir -p artifacts/candidate-images
build_date="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
build_failure() {
    python3 scripts/ci/project-candidate-build-log.py "$2" || true
    fail "$1"
}
probe_failure() {
    sed -nE '/^WINE11_CANDIDATE_PROBE category=[A-Za-z]+ line=[0-9]{1,6}$/p' "$2" | head -n 3
    fail "$1"
}
emit_screenshot() {
    local screenshot="$1" public_name="$2" screenshot_bytes screenshot_sha
    screenshot_bytes="$(stat -c %s "$screenshot")"
    (( screenshot_bytes > 0 && screenshot_bytes <= 256000 )) || fail screenshot_public_limit
    screenshot_sha="$(sha256sum "$screenshot" | cut -c 1-64)"
    printf 'WINE11_CANDIDATE_SCREENSHOT name=%s bytes=%s sha256=%s\n' "$public_name" "$screenshot_bytes" "$screenshot_sha"
}
docker build --file docker/base.Dockerfile --target runtime \
    --tag winebot-base:candidate . >"$work/base-build.log" 2>&1 || build_failure base_build "$work/base-build.log"
for mode in runtime instrumented; do
    docker build --file docker/Dockerfile --target "intent-$mode" \
        --build-arg BASE_IMAGE=winebot-base:candidate \
        --build-arg "VCS_REF=$source_sha" --build-arg "BUILD_DATE=$build_date" \
        --build-arg SOURCE_REPO=https://github.com/SemperSupra/WineBot \
        --tag "winebot:candidate-$mode" . >"$work/$mode-build.log" 2>&1 || build_failure "${mode}_build" "$work/$mode-build.log"
done

runtime_id="$(docker image inspect --format '{{.Id}}' winebot:candidate-runtime)"
instrumented_id="$(docker image inspect --format '{{.Id}}' winebot:candidate-instrumented)"
runtime_bytes="$(docker image inspect --format '{{.Size}}' winebot:candidate-runtime)"
instrumented_bytes="$(docker image inspect --format '{{.Size}}' winebot:candidate-instrumented)"
[[ "$runtime_id" =~ ^sha256:[0-9a-f]{64}$ ]] || fail runtime_identity
[[ "$instrumented_id" =~ ^sha256:[0-9a-f]{64}$ ]] || fail instrumented_identity
[[ "$runtime_bytes" =~ ^[0-9]+$ && "$instrumented_bytes" =~ ^[0-9]+$ ]] || fail size_unavailable
printf 'WINE11_CANDIDATE stage=images_built runtime_id=%s runtime_bytes=%s instrumented_id=%s instrumented_bytes=%s\n' \
    "$runtime_id" "$runtime_bytes" "$instrumented_id" "$instrumented_bytes"
(( runtime_bytes < instrumented_bytes )) || fail mode_size_regression
# Keep an explicit generous ceiling; actual measurements are in the receipt.
(( runtime_bytes <= 3500000000 && instrumented_bytes <= 4000000000 )) || fail size_budget

# Verify the installed canonical held initializer without state mounts or startup.
held_sha="$(sha256sum rdte/protected-control/held_state_init.py | cut -c 1-64)"
[[ "$held_sha" =~ ^[0-9a-f]{64}$ ]] || fail held_source_identity
for mode in runtime instrumented; do
    if [[ "$mode" == runtime ]]; then image="$runtime_id"; else image="$instrumented_id"; fi
    volumes="$(docker image inspect --format '{{json .Config.Volumes}}' "$image")"
    [[ "$volumes" == null || "$volumes" == '{}' ]] || fail "${mode}_held_image_volumes"
    timeout -k 5s 30s docker run --rm --pull=never --network none --read-only \
        --user 1000:1000 --cap-drop ALL --security-opt no-new-privileges \
        --entrypoint /bin/sh "$image" -ec '
            path=/scripts/layers/held-state-init.py
            test "$(stat -c "%a:%u:%g" "$path")" = 555:0:0
            test "$(sha256sum "$path" | cut -c 1-64)" = "$1"
            unset WINEBOT_INIT_GENERATION
            rc=0
            output="$(python3 "$path" </dev/null 2>&1)" || rc=$?
            test "$rc" -eq 1
            test "$output" = "STATE_LAYER_DIAGNOSTIC stage=admission_refused"
        ' sh "$held_sha" >"$work/held-package.log" 2>&1 || fail "${mode}_held_package"
    printf 'WINE11_CANDIDATE mode=%s stage=held_initializer_packaged_refused result=pass\n' "$mode"
done

# Reuse the same built objects for actual host-launcher qualification.
for mode in runtime instrumented; do
    if [[ $mode == runtime ]]; then
        image=$runtime_id; alternate_image=$instrumented_id
    else
        image=$instrumented_id; alternate_image=$runtime_id
    fi
    if timeout -k 15s 20m bash scripts/ci/qualify-candidate-launcher.sh "$mode" "$source_sha" "$image" "$alternate_image"; then
        :
    else
        rc=$?
        if [[ $rc == 124 || $rc == 137 ]]; then fail "${mode}_launcher_deadline"; fi
        fail "${mode}_launcher"
    fi
done

for mode in runtime instrumented; do
    project="winebot-candidate-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}-$mode"
    export WINEBOT_RUNTIME_IMAGE="$(docker image inspect --format '{{.Id}}' "winebot:candidate-$mode")"
    export WINEBOT_RUNTIME_MODE="$mode"
    export WINEBOT_PREFIX_VOLUME="$project-prefix"
    export WINEBOT_HOME_VOLUME="$project-home"
    export WINEBOT_CONFIG_VOLUME="$project-config"
    export WINEBOT_USERDATA_VOLUME="$project-userdata"
    export WINEBOT_ARTIFACT_VOLUME="$project-artifacts"
    export WINEBOT_SHARED_VOLUME="$project-shared"
    # These are disposable public-fixture credentials, not account secrets.
    export WINEBOT_API_TOKEN=synthetic-candidate-writer-local-only
    export WINEBOT_API_READONLY_TOKEN=synthetic-candidate-observer-local-only
    export WINEBOT_VNC_PASSWORD=synthetic-candidate-vnc-local-only
    volumes=("$WINEBOT_PREFIX_VOLUME" "$WINEBOT_HOME_VOLUME" "$WINEBOT_CONFIG_VOLUME"
        "$WINEBOT_USERDATA_VOLUME" "$WINEBOT_ARTIFACT_VOLUME" "$WINEBOT_SHARED_VOLUME")
    for volume in "${volumes[@]}"; do
        if docker volume inspect "$volume" >/dev/null 2>&1; then fail occupied_volume; fi
        docker volume create "$volume" >/dev/null || fail create_volume
        created_volumes+=("$volume")
    done
    compose=(docker compose -p "$project" -f compose/disposable.yml)
    "${compose[@]}" config --quiet >/dev/null 2>&1 || fail compose_contract
    # Paired create-only control: use a known public image file, never user data.
    # The observer also uses nocopy, so it cannot populate either test volume.
    for variant in default blocked; do
        volume="$project-copyup-$variant"
        if docker volume inspect "$volume" >/dev/null 2>&1; then fail occupied_copyup_volume; fi
        docker volume create "$volume" >/dev/null || fail create_copyup_volume
        created_volumes+=("$volume")
        mount="type=volume,source=$volume,target=/scripts"
        if [ "$variant" = blocked ]; then mount="$mount,volume-nocopy"; fi
        witness="$(docker create --network none --read-only --cap-drop ALL \
            --mount "$mount" --entrypoint /bin/true "$WINEBOT_RUNTIME_IMAGE")" || fail copyup_create
        [[ "$witness" =~ ^[0-9a-f]{64}$ ]] || fail copyup_identity
        copyup_containers+=("$witness")
        [ "$(docker inspect --format '{{.State.Status}}' "$witness")" = created ] || fail copyup_not_created
        docker run --rm --network none --read-only --cap-drop ALL \
            --security-opt no-new-privileges \
            --mount "type=volume,source=$volume,target=/copyup-witness,readonly,volume-nocopy" \
            --entrypoint /bin/sh "$WINEBOT_RUNTIME_IMAGE" -ec '
                if [ "$1" = default ]; then
                    cmp /scripts/layers/prepare-state.sh /copyup-witness/layers/prepare-state.sh
                else
                    entries="$(find /copyup-witness -mindepth 1 -maxdepth 1 -print -quit)" || exit 1
                    test -z "$entries"
                fi
            ' sh "$variant" || fail "${mode}_copyup_${variant}"
        docker rm "$witness" >/dev/null || fail copyup_retirement
    done
    copyup_containers=()
    printf 'WINE11_CANDIDATE mode=%s stage=copyup_create_control result=pass\n' "$mode"
    # Check the resolved production Compose contract independently of YAML spelling.
    "${compose[@]}" config --format json | python3 -c '
import json, sys
mounts = json.load(sys.stdin)["services"]["state-init"]["volumes"]
names = ("prefix", "home", "config", "userdata", "artifacts", "shared")
expected = {(name, "/state/" + name) for name in names}
actual = {(mount["source"], mount["target"]) for mount in mounts
          if mount.get("type") == "volume" and mount.get("volume", {}).get("nocopy") is True}
if len(mounts) != len(names) or actual != expected:
    sys.exit(1)
' || fail "${mode}_initializer_resolved_nocopy"
    printf 'WINE11_CANDIDATE mode=%s stage=initializer_resolved_nocopy result=pass\n' "$mode"
    python3 tests/qualification/held_initializer_probe.py "$WINEBOT_RUNTIME_IMAGE" "$mode" || fail "${mode}_held_start_transport"
    if ! "${compose[@]}" up --no-build --detach --wait --wait-timeout 240 >"$work/start.log" 2>&1; then
        "${compose[@]}" logs --no-color --tail 200 winebot 2>&1 |
            docker run --rm -i --network none --read-only --cap-drop ALL \
              --entrypoint python3 "$WINEBOT_RUNTIME_IMAGE" \
              /scripts/ci/classify-startup-logs.py || true
        fail "${mode}_startup"
    fi
    cid="$("${compose[@]}" ps -q winebot)"
    [ -n "$cid" ] || fail container_missing
    [ "$(docker inspect --format '{{.Image}}' "$cid")" = "$WINEBOT_RUNTIME_IMAGE" ] || fail wrong_image
    [ "$(docker inspect --format '{{.HostConfig.ReadonlyRootfs}}' "$cid")" = true ] || fail mutable_root
    [ "$(docker inspect --format '{{.Config.User}}' "$cid")" = 1000:1000 ] || fail root_identity
    [ "$(docker inspect --format '{{json .HostConfig.CapDrop}}' "$cid")" = '["ALL"]' ] || fail capabilities
    [ "$(docker inspect --format '{{len .NetworkSettings.Networks}}' "$cid")" = 1 ] || fail workload_network_count
    workload_network="$(docker inspect --format '{{range .NetworkSettings.Networks}}{{.NetworkID}}{{end}}' "$cid")"
    [ "$(docker network inspect --format '{{.Internal}}' "$workload_network")" = true ] || fail workload_network_external
    [ -z "$(docker port "$cid")" ] || fail workload_ports_published
    ingress_id="$("${compose[@]}" ps -q ingress)"
    [ -n "$ingress_id" ] || fail ingress_missing
    [ "$(docker inspect --format '{{.Image}}' "$ingress_id")" = "$WINEBOT_RUNTIME_IMAGE" ] || fail ingress_wrong_image
    [ "$(docker port "$ingress_id" 8000/tcp)" = "127.0.0.1:${WINEBOT_API_PORT:-8000}" ] || fail ingress_api_binding
    [ "$(docker port "$ingress_id" 6080/tcp)" = "127.0.0.1:${WINEBOT_VIEWER_PORT:-6080}" ] || fail ingress_viewer_binding
    # Host networking here observes the host-published loopback endpoints;
    # the application container retains its isolated internal network.
    docker run --rm -i --network host --read-only --cap-drop ALL \
        --security-opt no-new-privileges --user 1000:1000 \
        -e WINEBOT_API_PORT -e WINEBOT_VIEWER_PORT -e WINEBOT_API_READONLY_TOKEN \
        -e WINEBOT_RUNTIME_MODE -e "CANDIDATE_SOURCE_SHA=$source_sha" \
        --entrypoint python3 "$WINEBOT_RUNTIME_IMAGE" - \
        < tests/qualification/candidate_host_probe.py || fail "${mode}_host_ports"
    for phase in health journey; do
        if ! docker exec -i "$cid" python3 - "$mode" "$phase" \
            < tests/qualification/candidate_runtime_probe.py >"$work/probe.log" 2>&1; then
            probe_failure "${mode}_${phase}" "$work/probe.log"
        fi
        sed -nE '/^WINE11_CANDIDATE_TRACE mode=(runtime|instrumented) result=pass$/p' "$work/probe.log"
        printf 'WINE11_CANDIDATE mode=%s phase=%s result=pass\n' "$mode" "$phase"
    done
    resource_snapshot() {
        local values
        values="$(timeout 10 docker exec -i "$1" python3 - \
            < tests/qualification/candidate_resource_probe.py 2>"$work/resource-probe.log")" || return 1
        [[ $values =~ ^[0-9]+\ [0-9]+\ [0-9]+\ [0-9]+\ [0-9]+\ [0-9]+$ ]] || return 1
        printf '%s\n' "$values"
    }
    resource_before="$(resource_snapshot "$cid")" || fail "${mode}_resource_envelope"
    # Pressure is separate from the normal journey and does not replace soak.
    if ! timeout 120 docker exec -i "$cid" python3 - "$mode" pressure \
        < tests/qualification/candidate_runtime_probe.py >"$work/pressure.log" 2>&1; then
        probe_failure "${mode}_pressure" "$work/pressure.log"
    fi
    grep -Fxq "WINE11_CANDIDATE_PRESSURE mode=$mode clients=4 requests=480 result=pass" \
        "$work/pressure.log" || fail pressure_result_missing
    [ "$(docker inspect --format '{{.State.OOMKilled}} {{.RestartCount}} {{.State.Running}}' "$cid")" = 'false 0 true' ] || fail pressure_container_state
    resource_after="$(resource_snapshot "$cid")" || fail "${mode}_pressure_resource_envelope"
    [ "$resource_after" = "$resource_before" ] || fail "${mode}_pressure_resource_change"
    printf 'WINE11_CANDIDATE_PRESSURE mode=%s clients=4 requests=480 result=pass\n' "$mode"
    # Sustain each exact image under post-STOP observation for at least 55
    # minutes. This is not a hostile actor or physical hardware test.
    soak_start=$SECONDS
    for sample in $(seq 1 55); do
        sleep 60
        if ! timeout 40 docker exec -i "$cid" python3 - "$mode" replay \
            < tests/qualification/candidate_runtime_probe.py >"$work/soak.log" 2>&1; then
            probe_failure "${mode}_soak_replay" "$work/soak.log"
        fi
        grep -Fxq "WINE11_CANDIDATE mode=$mode phase=replay result=pass" "$work/soak.log" || fail "${mode}_soak_missing"
        [ "$(docker inspect --format '{{.State.OOMKilled}} {{.RestartCount}} {{.State.Running}}' "$cid")" = 'false 0 true' ] || fail "${mode}_soak_container_state"
        resource_after="$(resource_snapshot "$cid")" || fail "${mode}_soak_resource_envelope"
        [ "$resource_after" = "$resource_before" ] || fail "${mode}_soak_resource_change"
        if (( sample % 5 == 0 )); then
            printf 'WINE11_CANDIDATE_SOAK_PROGRESS mode=%s samples=%s elapsed_seconds=%s\n' "$mode" "$sample" "$((SECONDS - soak_start))"
        fi
    done
    (( SECONDS - soak_start >= 3300 )) || fail "${mode}_soak_duration"
    # Re-exercise STOP and read-only denials after the elapsed interval.
    if ! timeout 120 docker exec -i "$cid" python3 - "$mode" pressure \
        < tests/qualification/candidate_runtime_probe.py >"$work/post-soak.log" 2>&1; then
        probe_failure "${mode}_post_soak_pressure" "$work/post-soak.log"
    fi
    grep -Fxq "WINE11_CANDIDATE_PRESSURE mode=$mode clients=4 requests=480 result=pass" "$work/post-soak.log" || fail "${mode}_post_soak_result_missing"
    resource_after="$(resource_snapshot "$cid")" || fail "${mode}_post_soak_resource_envelope"
    [ "$resource_after" = "$resource_before" ] || fail "${mode}_post_soak_resource_change"
    [ "$(docker inspect --format '{{.State.OOMKilled}} {{.RestartCount}} {{.State.Running}}' "$cid")" = 'false 0 true' ] || fail "${mode}_post_soak_container_state"
    printf 'WINE11_CANDIDATE_SOAK mode=%s samples=55 elapsed_seconds=%s result=pass\n' "$mode" "$((SECONDS - soak_start))"
    docker cp "$cid:/artifacts/candidate-$mode.png" "artifacts/candidate-images/$mode.png" >/dev/null 2>&1 || fail screenshot_copy
    emit_screenshot "artifacts/candidate-images/$mode.png" "$mode.png"
    if ! CANDIDATE_SOURCE_SHA="$source_sha" docker compose \
        -f compose/docker-compose.yml -f compose/candidate-browser-probe.yml \
        --profile test --profile interactive run --rm --no-deps --pull never -T \
        test-runner python tests/qualification/candidate_browser_probe.py \
        >"$work/browser.log" 2>&1; then
        sed -nE '/^WINE11_CANDIDATE_BROWSER phase=[a-z_]+ category=[A-Za-z]+ line=[0-9]+ result=fail$/p' "$work/browser.log" | head -n 3
        fail "${mode}_browser"
    fi
    grep -Eq "^WINE11_CANDIDATE_BROWSER mode=$mode result=pass$" "$work/browser.log" || fail browser_result_missing
    # Project only the fixed, mode-bound keyboard success marker; never emit the raw browser log.
    [[ "$(grep -Ec "^WINE11_CANDIDATE_KEYBOARD mode=$mode result=pass$" "$work/browser.log")" == 1 ]] || fail keyboard_result_missing
    printf 'WINE11_CANDIDATE_KEYBOARD mode=%s result=pass\n' "$mode"
    printf 'WINE11_CANDIDATE_BROWSER mode=%s result=pass\n' "$mode"
    emit_screenshot "artifacts/candidate-images/$mode-dashboard.png" "$mode-dashboard.png"
    # Exercise abrupt disposable runtime loss with the exact same persistent
    # external volumes. No production container or foreign volume is touched.
    "${compose[@]}" kill -s SIGKILL winebot >/dev/null 2>&1 || fail fault_injection
    [ "$(docker inspect --format '{{.State.ExitCode}}' "$cid")" = 137 ] || fail fault_not_observed
    "${compose[@]}" up --no-build --force-recreate --detach --wait --wait-timeout 240 \
        >"$work/recreate.log" 2>&1 || fail recreate
    cid="$("${compose[@]}" ps -q winebot)"
    resource_snapshot "$cid" >/dev/null || fail "${mode}_recreated_resource_envelope"
    printf 'WINE11_CANDIDATE_RESOURCE_ENVELOPE mode=%s result=pass\n' "$mode"
    if ! docker exec -i "$cid" python3 - "$mode" replay \
        < tests/qualification/candidate_runtime_probe.py >"$work/replay.log" 2>&1; then
        probe_failure "${mode}_replay" "$work/replay.log"
    fi
    printf 'WINE11_CANDIDATE mode=%s phase=replay result=pass\n' "$mode"
    if [[ $mode == instrumented ]]; then
        # Preserve the factory configuration throughout the normal journey and
        # soak. Only this fixture enables recording on the already owned volumes.
        cat >"$work/recording.override.yml" <<'EOF'
services:
  winebot:
    environment:
      WINEBOT_RECORD: "1"
      WINEBOT_OPERATION_EVENT_LEVEL: standard
      WINEBOT_OPERATION_HEARTBEAT_SECONDS: "1"
EOF
        recording_compose=("${compose[@]}" -f "$work/recording.override.yml")
        "${recording_compose[@]}" up --no-deps --no-build --pull never --force-recreate \
            --detach --wait --wait-timeout 240 winebot >"$work/recording-start.log" 2>&1 ||
            fail recording_fixture_start
        recording_cid="$("${recording_compose[@]}" ps -q winebot)"
        [[ -n $recording_cid && $recording_cid != "$cid" ]] || fail recording_fixture_identity
        [ "$(docker inspect --format '{{.Image}} {{.HostConfig.ReadonlyRootfs}} {{.Config.User}}' "$recording_cid")" = \
          "$instrumented_id true 1000:1000" ] || fail recording_fixture_custody
        recording_resources=$(resource_snapshot "$recording_cid") || fail recording_fixture_resources
        if ! timeout -k 5s 160s docker exec -i "$recording_cid" python3 - exercise "$source_sha" \
            < tests/qualification/candidate_recording_probe.py >"$work/recording-api.log" 2>&1; then
            sed -nE '/^WINE11_CANDIDATE_RECORDING mode=instrumented phase=[a-z_]+ result=fail$/p' "$work/recording-api.log"
            fail recording_fixture_api
        fi
        read -r recording_session recording_capture recording_segment extra <"$work/recording-api.log"
        [[ $recording_session =~ ^session-[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]+-[0-9a-f]{6}-candidate-recording$ &&
           $recording_capture =~ ^capture-[0-9a-f]{32}$ && $recording_segment =~ ^[1-9][0-9]{0,2}$ &&
           -z $extra ]] || fail recording_fixture_artifact_identity
        if ! timeout -k 5s 25s docker run --rm -i --pull=never --network none --read-only \
            --cap-drop ALL --security-opt no-new-privileges --user 1000:1000 \
            --mount "type=volume,source=$WINEBOT_ARTIFACT_VOLUME,target=/artifacts,readonly,volume-nocopy" \
            --entrypoint python3 "$instrumented_id" - decode "$recording_session" "$recording_capture" "$recording_segment" \
            < tests/qualification/candidate_recording_probe.py >"$work/recording-media.log" 2>&1; then
            sed -nE '/^WINE11_CANDIDATE_RECORDING mode=instrumented phase=[a-z_]+ result=fail$/p' "$work/recording-media.log"
            fail recording_fixture_media
        fi
        grep -Fxq 'WINE11_CANDIDATE_RECORDING mode=instrumented result=pass' "$work/recording-media.log" ||
            fail recording_fixture_result_missing
        [ "$(resource_snapshot "$recording_cid")" = "$recording_resources" ] ||
            fail recording_fixture_resource_events
        printf 'WINE11_CANDIDATE_RECORDING mode=instrumented result=pass\n'
    fi
    "${compose[@]}" down --remove-orphans >/dev/null 2>&1 || fail teardown
    project=""
done

cat > artifacts/candidate-images/qualification.json <<EOF
{"schema":"winebot.candidate-images/1","source_revision":"$source_sha","qualification":"pass","envelope":"single-operator-disposable-linux-oci","hosted_runner":"ubuntu-24.04","run_id":"$GITHUB_RUN_ID","run_attempt":"$GITHUB_RUN_ATTEMPT","images":[{"mode":"runtime","local_image_id":"$runtime_id","bytes":$runtime_bytes},{"mode":"instrumented","local_image_id":"$instrumented_id","bytes":$instrumented_bytes}],"checks":["wine11-version","read-only-uid1000","mode-capabilities","internal-workload-network","host-published-api-viewer","read-only-token-denial","actual-windows-notepad-save","brokered-ahk-input","independent-windows-input-sensor","windows-tracer-stop-restart","post-stop-input-denial","bounded-stop-observer-contention","55-minute-post-stop-observation-per-mode","effective-cgroup-resource-envelope-through-recreation","synthetic-desktop-screenshot","live-dashboard-rfb-pixels","human-cv-viewer-geometry","sigkill-recreate-state-replay","local-image-launcher-start-stop-restart","launcher-persistent-byte-and-volume-retention","launcher-failed-alternate-start-isolation","launcher-previous-image-reopened-retained-state","paired-create-only-copyup-control","resolved-initializer-nocopy","held-initializer-installed-bytes-mode-and-missing-generation-refusal","launcher-wrong-image-mode-source-and-foreign-volume-denial","instrumented-capture-bound-recording-and-independent-frame-decode"],"wininspect_provider_bundled":false,"hostile_actor_containment_qualified":false,"physical_hardware_qualified":false}
EOF
printf 'WINE11_CANDIDATE stage=qualified runtime_bytes=%s instrumented_bytes=%s\n' "$runtime_bytes" "$instrumented_bytes"

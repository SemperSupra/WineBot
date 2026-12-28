#!/usr/bin/env bash
# Focused recorder diagnostic only: no full dual-mode or soak acceptance.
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
[[ "$GITHUB_REPOSITORY" == SemperSupra/WineBot && "$GITHUB_EVENT_NAME" == push && "$GITHUB_REF" == refs/heads/codex/winebot-compose-event-controls ]] || fail diagnostic_not_admitted
work="$(mktemp -d)"
created_volumes=()
copyup_containers=()
project=""
started=0
cleanup() {
    if [ "$started" = 1 ]; then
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
build_date="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
build_failure() {
    python3 scripts/ci/project-candidate-build-log.py "$2" || true
    fail "$1"
}
docker build --file docker/base.Dockerfile --target runtime \
    --tag winebot-base:candidate . >"$work/base-build.log" 2>&1 || build_failure base_build "$work/base-build.log"
mode=instrumented
    docker build --file docker/Dockerfile --target "intent-$mode" \
        --build-arg BASE_IMAGE=winebot-base:candidate \
        --build-arg "VCS_REF=$source_sha" --build-arg "BUILD_DATE=$build_date" \
        --build-arg SOURCE_REPO=https://github.com/SemperSupra/WineBot \
        --tag "winebot:candidate-$mode" . >"$work/$mode-build.log" 2>&1 || build_failure "${mode}_build" "$work/$mode-build.log"
instrumented_id="$(docker image inspect --format '{{.Id}}' winebot:candidate-instrumented)"
[[ "$instrumented_id" =~ ^sha256:[0-9a-f]{64}$ ]] || fail instrumented_identity
[ "$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$instrumented_id")" = "$source_sha" ] || fail source_label_mismatch
printf 'WINE11_RECORDER_DIAGNOSTIC source=%s image=%s\n' "$source_sha" "$instrumented_id"
    project="winebot-recorder-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}-$mode"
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
[ -z "$("${compose[@]}" ps -aq)" ] || fail occupied_project
started=1
if ! "${compose[@]}" up --no-build --pull never --detach --wait --wait-timeout 240 >"$work/start.log" 2>&1; then
    "${compose[@]}" logs --no-color --tail 200 winebot 2>&1 |
      docker run --rm -i --network none --read-only --cap-drop ALL --entrypoint python3 "$instrumented_id" /scripts/ci/classify-startup-logs.py || true
    fail diagnostic_normal_start
fi
cid="$("${compose[@]}" ps -q winebot)"
[ -n "$cid" ] || fail container_missing
[ "$(docker inspect --format '{{.Image}} {{.HostConfig.ReadonlyRootfs}} {{.Config.User}}' "$cid")" = "$instrumented_id true 1000:1000" ] || fail normal_custody
printf 'WINE11_RECORDER_DIAGNOSTIC stage=normal_start result=pass\n'
    resource_snapshot() {
        local values
        values="$(timeout 10 docker exec -i "$1" python3 - \
            < tests/qualification/candidate_resource_probe.py 2>"$work/resource-probe.log")" || return 1
        [[ $values =~ ^[0-9]+\ [0-9]+\ [0-9]+\ [0-9]+\ [0-9]+\ [0-9]+$ ]] || return 1
        printf '%s\n' "$values"
    }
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
            sed -nE '/^WINE11_RECORDER_HEALTH http=(ok|client_error|other_error|unavailable) state=(disabled|idle|recording|paused|stopping|stalled|unknown) enabled=(yes|no|unknown) running=(yes|no|unknown) session=(scoped|unavailable) recorder=(missing_or_invalid|dead|present|absent|unknown) encoder=(missing_or_invalid|dead|present|absent|unknown) producer=(exception|active_marker|encoder_launch_marker|no_known_marker|unknown)$/p' "$work/recording-api.log"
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
printf 'WINE11_RECORDER_DIAGNOSTIC stage=focused_only result=pass\n'

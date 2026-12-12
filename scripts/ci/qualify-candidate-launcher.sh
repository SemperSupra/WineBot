#!/usr/bin/env bash
# Actual launcher test on existing synthetic candidate images, only on the admitted runner.
set -euo pipefail
umask 077
fail() { printf 'WINE11_LAUNCHER mode=%s stage=%s result=fail\n' "$mode" "$1" >&2; exit 1; }
mode=${1:-unknown}; source_sha=${2:-}; image=${3:-}
[[ ${GITHUB_ACTIONS:-} == true && ${GITHUB_REPOSITORY:-} == SemperSupra/WineBot && ${GITHUB_EVENT_NAME:-} == pull_request ]] || fail runner_required
[[ $mode == runtime || $mode == instrumented ]] || fail invalid_mode
[[ $source_sha =~ ^[0-9a-f]{40}$ && $source_sha == "${CANDIDATE_SOURCE_SHA:-}" && $source_sha == "$(git rev-parse HEAD)" ]] || fail source_mismatch
[[ $image =~ ^sha256:[0-9a-f]{64}$ && ${GITHUB_RUN_ID:-} =~ ^[0-9]+$ && ${GITHUB_RUN_ATTEMPT:-} =~ ^[0-9]+$ ]] || fail invalid_identity
# Do not inherit Compose/launcher overrides or secrets from another test.
while IFS= read -r key; do unset "$key"; done < <(compgen -v | grep '^WINEBOT_' || true)
work=$(mktemp -d)
export XDG_STATE_HOME="$work/state"
launcher=scripts/bin/winebot-runtime
name="q-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}-$mode"
project="winebot-$name"
[[ ${#name} -le 39 ]] || fail name_limit
run_launcher() {
    local stage=$1; shift
    if ! "$launcher" "$@" >"$work/launcher.log" 2>&1; then
        grep -E '^WINEBOT_RUNTIME stage=[a-z_]+$' "$work/launcher.log" | tail -n 1 || true
        fail "$stage"
    fi
}
inventory() { docker ps -aq --no-trunc --filter "label=com.docker.compose.project=winebot-$1"; }
require_empty_project() {
    local found
    found=$(inventory "$1") || fail inventory_unavailable
    [[ -z $found ]] || fail unexpected_project
}
unused() {
    local instance=$1 suffix
    local found volumes
    found=$(inventory "$instance") || fail inventory_unavailable
    [[ -z $found ]] || fail occupied_project
    found=$(docker ps -aq --filter "name=^/winebot-$instance-control-") || fail marker_inventory_unavailable
    [[ -z $found ]] || fail occupied_marker
    volumes=$(docker volume ls --format '{{.Name}}') || fail volume_inventory_unavailable
    for suffix in prefix home config userdata artifact shared; do
        if grep -Fxq "winebot-$instance-$suffix" <<<"$volumes"; then fail occupied_volume; fi
    done
}
deny() {
    local stage=$1; shift
    if "$launcher" "$@" >"$work/negative.log" 2>&1; then fail unexpected_admission; fi
    grep -Fxq "WINEBOT_RUNTIME stage=$stage" "$work/negative.log" || fail wrong_denial
}
other=instrumented; [[ $mode == runtime ]] || other=runtime
wrong_source=$(printf '%040d' 0)
[[ $wrong_source != "$source_sha" ]] || fail invalid_source
for suffix in m s i; do unused "$name-$suffix"; done
deny image_mode_mismatch start --name "$name-m" --local-image "$image" --source-revision "$source_sha" --mode "$other"
deny local_image_identity_mismatch start --name "$name-s" --local-image "$image" --source-revision "$wrong_source" --mode "$mode"
missing="sha256:$(printf '%064d' 0)"
images=$(docker image ls --no-trunc --quiet) || fail image_inventory_unavailable
if grep -Fxq "$missing" <<<"$images"; then fail occupied_negative_image; fi
deny local_image_unavailable start --name "$name-i" --local-image "$missing" --source-revision "$source_sha" --mode "$mode"
for suffix in m s i; do unused "$name-$suffix"; done
unused "$name"
# Keep the existing two-start lifecycle budget. Cover human in runtime and CV in
# instrumented; this is not the full mode/profile cross-product.
visual=human; wanted_dpi=0x90; wrong_dpi=0x60
if [[ $mode == instrumented ]]; then visual=cv; wanted_dpi=0x60; wrong_dpi=0x90; fi
run_launcher start start --name "$name" --local-image "$image" --source-revision "$source_sha" --mode "$mode" --visual "$visual"
workload() {
    local cid
    cid=$(docker ps -q --no-trunc --filter "label=com.docker.compose.project=$project" --filter label=com.docker.compose.service=winebot)
    [[ $cid =~ ^[0-9a-f]{64}$ ]] || fail workload_identity
    [[ $(docker inspect --format '{{.Image}} {{.State.Health.Status}}' "$cid") == "$image healthy" ]] || fail workload_image_health
    printf '%s\n' "$cid"
}
volume_receipt() {
    local suffix
    for suffix in prefix home config userdata artifact shared; do
        docker volume inspect --format '{{.Name}} {{.Driver}} {{.Mountpoint}} {{.CreatedAt}}' "$project-$suffix" || return 1
    done
}
# Observe the actual Wine registry and X server, not the launcher environment.
registry_dword() {
    LC_ALL=C awk -v key="$1" -v wanted="$2" '
        { sub(/\r$/, "") }
        $1 == key {
            count++; value=tolower($3); sub(/^0x0+/, "0x", value)
            if (NF != 3 || $2 != "REG_DWORD" || value != wanted) bad=1
        }
        END { exit !(count == 1 && !bad) }'
}
x_dimensions() {
    LC_ALL=C awk -v wanted="$1" '
        $1 == "dimensions:" {
            count++; if ($2 != wanted || $3 != "pixels") bad=1
        }
        END { exit !(count == 1 && !bad) }'
}
verify_visual() {
    local target=$1 stage=$2 logpixels applied geometry
    logpixels=$(timeout -k 2s 15s docker exec "$target" env LC_ALL=C wine reg query 'HKEY_CURRENT_USER\Control Panel\Desktop' /v LogPixels 2>/dev/null) || fail visual_registry_query
    applied=$(timeout -k 2s 15s docker exec "$target" env LC_ALL=C wine reg query 'HKEY_CURRENT_USER\Control Panel\Desktop\WindowMetrics' /v AppliedDPI 2>/dev/null) || fail visual_registry_query
    geometry=$(timeout -k 2s 15s docker exec "$target" env LC_ALL=C xdpyinfo 2>/dev/null) || fail visual_x11_query
    registry_dword LogPixels "$wanted_dpi" <<<"$logpixels" || fail visual_logpixels
    registry_dword AppliedDPI "$wanted_dpi" <<<"$applied" || fail visual_applieddpi
    x_dimensions 1280x720 <<<"$geometry" || fail visual_x11_dimensions
    # A paired wrong-value control must reject the very same actual observation.
    if registry_dword LogPixels "$wrong_dpi" <<<"$logpixels" ||
       registry_dword AppliedDPI "$wrong_dpi" <<<"$applied" ||
       x_dimensions 1024x768 <<<"$geometry"; then fail visual_oracle_negative; fi
    printf 'WINE11_LAUNCHER mode=%s stage=%s visual=%s result=pass\n' "$mode" "$stage" "$visual"
}
cid=$(workload)
verify_visual "$cid" visual_start
before=$(volume_receipt) || fail volume_receipt_unavailable
fixture=winebot-synthetic-launcher-restart-v1
docker exec "$cid" sh -c 'printf "%s" "$1" > /userdata/launcher-qualification.txt && sync /userdata/launcher-qualification.txt' sh "$fixture" >/dev/null 2>&1 || fail write_fixture
run_launcher stop stop --name "$name"
require_empty_project "$name"
after=$(volume_receipt) || fail volume_receipt_unavailable
[[ $after == "$before" ]] || fail stop_retention
# Create only a never-started synthetic foreign volume user. Do not terminate it through the launcher.
foreign=$(docker create --pull never --network none --read-only --cap-drop ALL --security-opt no-new-privileges --mount "type=volume,source=$project-userdata,target=/probe,readonly" --entrypoint /bin/true "$image" 2>"$work/foreign.log") || fail foreign_fixture
[[ $foreign =~ ^[0-9a-f]{64}$ ]] || fail foreign_identity
deny foreign_volume_user start --name "$name"
require_empty_project "$name"
after=$(volume_receipt) || fail volume_receipt_unavailable
[[ $after == "$before" && $(docker inspect --format '{{.State.Running}}' "$foreign") == false ]] || fail foreign_denial_effect
# Remove only the exact disposable test container created above; never a volume.
docker rm "$foreign" >/dev/null 2>&1 || fail foreign_fixture_retirement
run_launcher restart start --name "$name"
next=$(workload)
verify_visual "$next" visual_restart
after=$(volume_receipt) || fail volume_receipt_unavailable
[[ $next != "$cid" && $after == "$before" ]] || fail restart_identity
[[ $(docker exec "$next" cat /userdata/launcher-qualification.txt) == "$fixture" ]] || fail retained_bytes
run_launcher final_stop stop --name "$name"
require_empty_project "$name"
after=$(volume_receipt) || fail volume_receipt_unavailable
[[ $after == "$before" ]] || fail final_retention
# Keep synthetic external volumes and private control receipts until disposable runner retirement.
printf 'WINE11_LAUNCHER mode=%s stage=offline_lifecycle result=pass\n' "$mode"

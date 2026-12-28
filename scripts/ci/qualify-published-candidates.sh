#!/usr/bin/env bash
# Exercise the real host launcher against the published, qualified digests.
# Credentials and raw output remain in a private temporary directory. Only
# fixed result markers are public; cleanup never prunes or force-removes volumes.
set -euo pipefail
umask 077
fail() { printf 'WINE11_PUBLISHED_LAUNCHER stage=%s result=fail\n' "$1" >&2; exit 1; }
[[ ${GITHUB_ACTIONS:-} == true && ${GITHUB_EVENT_NAME:-} == push ]] || fail runner_required
[[ ${GITHUB_REPOSITORY:-} == SemperSupra/WineBot ]] || fail repository_not_admitted
[[ ${GITHUB_REF:-} == refs/heads/rdte/r066-installer-integrated-20261127 ]] || fail branch_not_admitted
[[ ${GITHUB_RUN_ID:-} =~ ^[0-9]{1,20}$ && ${GITHUB_RUN_ATTEMPT:-} =~ ^[0-9]{1,6}$ ]] || fail run_identity
script_dir=$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)
repo_root=$(cd "$script_dir/../.." && pwd)
cd "$repo_root"
source_sha=$(git rev-parse HEAD)
[[ $source_sha =~ ^[0-9a-f]{40}$ && $source_sha == "${GITHUB_SHA:-}" ]] || fail source_identity
git diff --quiet --exit-code || fail modified_source
# Existing receipts must not silently survive a new qualification attempt.
deployment_receipt=artifacts/candidate-images/deployment.json
[[ ! -e $deployment_receipt && ! -L $deployment_receipt ]] || fail deployment_receipt_exists
launcher="$repo_root/scripts/bin/winebot-runtime"
[[ -f $launcher && ! -L $launcher ]] || fail launcher_missing
work=$(mktemp -d)
fixture_owner=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
[[ $fixture_owner =~ ^[0-9a-f]{32}$ ]] || fail fixture_identity
created_volumes=()
claimed_names=()
all_passed=0

docker_capture() {
    timeout -k 5s 60s docker "$@" 2>>"$work/provider.log"
}
docker_quiet() {
    docker_capture "$@" >>"$work/provider.log"
}
launcher_in_state() (
    probe_state_home=$1; shift
    # Ambient deployment settings must not substitute other state or ports.
    for variable in "${!WINEBOT_@}"; do
        [[ -z $variable ]] || unset "$variable"
    done
    export XDG_STATE_HOME="$probe_state_home"
    case "$1" in start) limit=480 ;; stop) limit=100 ;; *) limit=20 ;; esac
    timeout -k 10s "${limit}s" bash "$launcher" "$@"
)
run_launcher() {
    launcher_in_state "$work/state" "$@" >>"$work/launcher.log" 2>&1
}

control_marker_id() {
    local kind=$1 claim_project=$2 claim_owner=$3 claim_image=$4 claim_location=$5 metadata
    local marker_id marker_name marker_project marker_owner marker_kind marker_location marker_status marker_mounts marker_image
    case "$kind" in owner|operation|stop) ;; *) return 1 ;; esac
    metadata=$(docker_capture inspect --format \
        '{{.Id}}|{{.Name}}|{{index .Config.Labels "io.winebot.control.project"}}|{{index .Config.Labels "io.winebot.control.owner"}}|{{index .Config.Labels "io.winebot.control.kind"}}|{{index .Config.Labels "io.winebot.control.location"}}|{{.State.Status}}|{{len .Mounts}}|{{.Config.Image}}' \
        "$claim_project-control-$kind") || return 1
    IFS='|' read -r marker_id marker_name marker_project marker_owner marker_kind marker_location marker_status marker_mounts marker_image <<<"$metadata"
    [[ $marker_id =~ ^[0-9a-f]{64}$ && $marker_name == "/$claim_project-control-$kind" \
        && $marker_project == "$claim_project" && $marker_owner == "$claim_owner" \
        && $marker_kind == "$kind" && $marker_location == "$claim_location" \
        && $marker_status == created && $marker_mounts == 0 \
        && $marker_image == "$claim_image" ]] || return 1
    printf '%s\n' "$marker_id"
}

cleanup_control_markers() {
    local claim_project=$1 claim_file=$2 markers claim_owner claim_image claim_directory claim_location marker kind admitted
    markers=$(docker_capture ps -aq --no-trunc --filter "label=io.winebot.control.project=$claim_project") || return 1
    [[ -n $markers ]] || return 0
    [[ -f $claim_file && ! -L $claim_file ]] || return 1
    claim_owner=$(sed -n 's/^WINEBOT_OWNER_ID=//p' "$claim_file")
    claim_image=$(sed -n 's/^WINEBOT_RUNTIME_IMAGE=//p' "$claim_file")
    claim_directory=$(cd -P "$(dirname "$claim_file")" && pwd) || return 1
    claim_location=$(printf '%s\n' "$claim_directory" | sha256sum | cut -c 1-64)
    [[ $claim_owner =~ ^[0-9a-f]{48}$ && $claim_image =~ ^ghcr\.io/sempersupra/winebot@sha256:[0-9a-f]{64}$ ]] || return 1
    while IFS= read -r marker; do
        [[ $marker =~ ^[0-9a-f]{64}$ ]] || return 1
        kind=$(docker_capture inspect --format '{{index .Config.Labels "io.winebot.control.kind"}}' "$marker") || return 1
        admitted=$(control_marker_id "$kind" "$claim_project" "$claim_owner" "$claim_image" "$claim_location") || return 1
        [[ $admitted == "$marker" ]] || return 1
        # These never-started, mount-free fixture markers are not workloads.
        docker_quiet rm "$marker" || return 1
    done <<<"$markers"
    markers=$(docker_capture ps -aq --filter "label=io.winebot.control.project=$claim_project") || return 1
    [[ -z $markers ]]
}

cleanup() {
    local rc=$? cleanup_failed=0 name project env_file containers volume owner
    trap - EXIT
    set +e
    for name in "${claimed_names[@]}"; do
        project="winebot-$name"
        env_file="$work/state/winebot/$name/runtime.env"
        containers=$(docker_capture ps -aq --filter "label=com.docker.compose.project=$project")
        if [[ $? != 0 ]]; then cleanup_failed=1; continue; fi
        if [[ -n $containers && ! -f $env_file ]]; then cleanup_failed=1; continue; fi
        # Normal cleanup uses the user path. A failed launcher is itself a
        # qualification failure; teardown fallback is limited to a project
        # proven absent before this fixture attempted to create it.
        if [[ -n $containers ]] && ! run_launcher stop --name "$name"; then
            cleanup_failed=1
            (
                for variable in "${!WINEBOT_@}"; do
                    [[ -z $variable ]] || unset "$variable"
                done
                timeout -k 5s 60s docker compose --project-name "$project" \
                    --env-file "$env_file" -f compose/disposable.yml \
                    down --timeout 10
            ) >>"$work/cleanup.log" 2>&1 || true
        fi
        containers=$(docker_capture ps -aq --filter "label=com.docker.compose.project=$project")
        if [[ $? != 0 || -n $containers ]]; then cleanup_failed=1; continue; fi
        cleanup_control_markers "$project" "$env_file" || cleanup_failed=1
    done
    for volume in "${created_volumes[@]}"; do
        owner=$(docker_capture volume inspect --format \
            '{{index .Labels "io.winebot.fixture-owner"}}' "$volume")
        if [[ $? != 0 || $owner != "$fixture_owner" ]]; then
            cleanup_failed=1
            continue
        fi
        containers=$(docker_capture ps -aq --filter "volume=$volume")
        if [[ $? != 0 || -n $containers ]]; then cleanup_failed=1; continue; fi
        docker_quiet volume rm "$volume" || cleanup_failed=1
    done
    rm -rf -- "$work" || cleanup_failed=1
    if [[ $cleanup_failed != 0 ]]; then
        printf 'WINE11_PUBLISHED_LAUNCHER stage=fixture_cleanup result=fail\n' >&2
        rc=1
    fi
    if [[ $rc == 0 && $all_passed == 1 ]]; then
        if python3 -E - "$source_sha" "$publication_sha256" "$runtime_image" "$instrumented_image" "$GITHUB_RUN_ID" "$GITHUB_RUN_ATTEMPT" <<'PY'
import json
import re
import sys
from pathlib import Path

source, receipt_sha256, runtime, instrumented, run_id, run_attempt = sys.argv[1:]
if not (re.fullmatch(r"[0-9a-f]{40}", source)
        and re.fullmatch(r"[0-9a-f]{64}", receipt_sha256)
        and re.fullmatch(r"[0-9]{1,20}", run_id)
        and re.fullmatch(r"[0-9]{1,6}", run_attempt)
        and runtime != instrumented
        and all(re.fullmatch(r"ghcr\.io/sempersupra/winebot@sha256:[0-9a-f]{64}", image)
                for image in (runtime, instrumented))):
    raise ValueError("invalid frozen publication identity")
directory = Path("artifacts/candidate-images")
report = {
    "schema": "winebot.published-deployment/1",
    "source_revision": source,
    "publication_receipt_sha256": receipt_sha256,
    "run_id": run_id,
    "run_attempt": run_attempt,
    "qualification": "pass",
    "runtime": runtime,
    "instrumented": instrumented,
    "checks": ["actual-host-launcher", "custom-loopback-ports", "observer-role-denial",
               "stop-preserves-all-six-volumes", "saved-name-restart", "new-container-identity",
               "unchanged-credentials", "exact-userdata-replay", "cross-controller-refusal",
               "real-prefix-permission-quiesce-failure", "engine-stop-after-quiesce-failure",
               "unclean-stop-blocks-restart", "owned-fixture-cleanup"],
    "envelope": "public-ubuntu-24.04-single-operator-linux-oci",
    "physical_hardware_qualified": False,
}
with (directory / "deployment.json").open("x", encoding="utf-8") as stream:
    stream.write(json.dumps(report, sort_keys=True) + "\n")
PY
        then
            printf 'WINE11_PUBLISHED_LAUNCHER stage=complete result=pass\n'
        else
            printf 'WINE11_PUBLISHED_LAUNCHER stage=receipt result=fail\n' >&2
            rc=1
        fi
    fi
    exit "$rc"
}
trap cleanup EXIT

# Only the source-bound, already verified publication receipt admits subjects.
if ! python3 -E - "$source_sha" >"$work/subjects" 2>"$work/receipt.log" <<'PY'
import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path


def require(condition):
    if not condition:
        raise ValueError("publication receipt not admitted")


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result)
        result[key] = value
    return result


path = Path("artifacts/candidate-images/publication.json")
# Open once and validate the same bounded bytes used for the custody digest.
with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
    require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode))
    raw = stream.read(65537)
require(0 < len(raw) <= 65536)
report = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
require(type(report) is dict)
require(set(report) == {
    "schema", "source_revision", "repository", "runtime", "instrumented",
    "public_pull_verified", "pulled_identity_verified", "signatures_verified",
    "sbom_attestations_verified", "stable_promoted",
})
require(report["schema"] == "winebot.candidate-publication/1")
require(re.fullmatch(r"[0-9a-f]{40}", sys.argv[1]) is not None)
require(report["source_revision"] == sys.argv[1])
require(report["repository"] == "ghcr.io/sempersupra/winebot")
for field in ("pulled_identity_verified", "signatures_verified", "sbom_attestations_verified"):
    require(report[field] is True)
require(report["stable_promoted"] is False)
require(report["runtime"] != report["instrumented"])
pull = report["public_pull_verified"]
require(type(pull) is dict and set(pull) == {"runtime", "instrumented"})
for mode in ("runtime", "instrumented"):
    require(pull[mode] is True or pull[mode] == "not-verified")
    image = report[mode]
    require(type(image) is str and re.fullmatch(r"ghcr\.io/sempersupra/winebot@sha256:[0-9a-f]{64}", image) is not None)
# Emit nothing until every field passes; the caller freezes these exact values.
print(hashlib.sha256(raw).hexdigest())
print(report["runtime"])
print(report["instrumented"])
PY
then
    fail publication_receipt
fi
mapfile -t admitted_subjects <"$work/subjects"
[[ ${#admitted_subjects[@]} == 3 ]] || fail publication_receipt
publication_sha256=${admitted_subjects[0]}
runtime_image=${admitted_subjects[1]}
instrumented_image=${admitted_subjects[2]}
unset admitted_subjects
readonly publication_sha256 runtime_image instrumented_image

probe_ports() {
    # This separate read-only probe selects only the observer credential for
    # HTTP. The workload never receives the host launcher's control directory.
    docker_quiet run --rm -i --network host --read-only --cap-drop ALL \
        --security-opt no-new-privileges --pids-limit 64 --memory 128m \
        --user "$(id -u):$(id -g)" -v "$env_file:/probe.env:ro" \
        --entrypoint python3 "$image" - "$mode" "$source_sha" "$image" \
        "$api_port" "$viewer_port" <<'PY'
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

mode, revision, image, api_port, viewer_port = sys.argv[1:]
raw = Path("/probe.env").read_text()
assert len(raw) <= 8192
entries = [line.split("=", 1) for line in raw.splitlines()]
values = dict(entries)
assert len(entries) == len(values)
assert values["WINEBOT_RUNTIME_IMAGE"] == image
assert values["WINEBOT_RUNTIME_MODE"] == mode
assert values["WINEBOT_API_PORT"] == api_port
assert values["WINEBOT_VIEWER_PORT"] == viewer_port
observer = values["WINEBOT_API_READONLY_TOKEN"]
assert observer and observer != values["WINEBOT_API_TOKEN"]
base = "http://127.0.0.1:" + api_port

def read(path):
    request = urllib.request.Request(base + path, headers={"X-API-Key": observer})
    with urllib.request.urlopen(request, timeout=10) as response:
        assert response.status == 200
        raw = response.read(65537)
    assert len(raw) <= 65536
    return json.loads(raw)

health = read("/health")
assert health["status"] == "ok" and health["invariants_ok"] is True
runtime = read("/health/runtime")
assert runtime["contract"] == "winebot.runtime/1"
assert runtime["mode"] == mode and runtime["source_revision"] == revision
request = urllib.request.Request(
    base + "/input/key", data=b'{"keys":"must-not-be-delivered"}',
    headers={"X-API-Key": observer, "Content-Type": "application/json"},
)
try:
    urllib.request.urlopen(request, timeout=10)
except urllib.error.HTTPError as exc:
    assert exc.code == 403
else:
    raise AssertionError("observer mutation was not refused")
with urllib.request.urlopen("http://127.0.0.1:" + viewer_port + "/vnc.html", timeout=10) as response:
    assert response.status == 200 and b"noVNC" in response.read(1048576)
PY
}

running_container() {
    local current
    current=$(docker_capture ps --no-trunc -q \
        --filter "label=com.docker.compose.project=$project" \
        --filter label=com.docker.compose.service=winebot) || return 1
    [[ $current =~ ^[0-9a-f]{64}$ ]] || return 1
    [[ $(docker_capture inspect --format '{{.Config.Image}}' "$current") == "$image" ]] || return 1
    [[ $(docker_capture inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$current") == "$source_sha" ]] || return 1
    printf '%s\n' "$current"
}

for mode in runtime instrumented; do
    case "$mode" in
        runtime) image=$runtime_image ;;
        instrumented) image=$instrumented_image ;;
    esac
    name="qual-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}-${mode:0:1}"
    project="winebot-$name"
    if [[ $mode == runtime ]]; then
        api_port=28080; viewer_port=26080; visual=human
    else
        api_port=28081; viewer_port=26081; visual=cv
    fi
    # Claim no preexisting project, network, or volume, including stopped users.
    existing=$(docker_capture ps -aq --filter "label=com.docker.compose.project=$project") || fail project_inventory
    [[ -z $existing ]] || fail occupied_project
    existing=$(docker_capture ps -aq --filter "label=io.winebot.control.project=$project") || fail control_inventory
    [[ -z $existing ]] || fail occupied_control
    networks=$(docker_capture network ls --format '{{.Name}}') || fail network_inventory
    while IFS= read -r network; do
        case "$network" in "$project"_*) fail occupied_network ;; esac
    done <<<"$networks"
    inventory=$(docker_capture volume ls --format '{{.Name}}') || fail volume_inventory
    current_volumes=()
    for suffix in prefix home config userdata artifact shared; do
        volume="$project-$suffix"
        [[ $'\n'$inventory$'\n' != *$'\n'"$volume"$'\n'* ]] || fail occupied_volume
        current_volumes+=("$volume")
    done
    for volume in "${current_volumes[@]}"; do
        docker_quiet volume create --label "io.winebot.fixture-owner=$fixture_owner" "$volume" || fail volume_create
        created_volumes+=("$volume")
        owner=$(docker_capture volume inspect --format '{{index .Labels "io.winebot.fixture-owner"}}' "$volume") || fail volume_ownership
        [[ $owner == "$fixture_owner" ]] || fail volume_ownership
    done
    claimed_names+=("$name")
    run_launcher start --name "$name" --image "$image" --mode "$mode" \
        --visual "$visual" --api-port "$api_port" --viewer-port "$viewer_port" || fail "${mode}_start"
    env_file="$work/state/winebot/$name/runtime.env"
    [[ -f $env_file && ! -L $env_file && $(stat -c %a "$env_file") == 600 ]] || fail private_credentials
    cp "$env_file" "$work/saved-$mode.env"
    owner_id=$(sed -n 's/^WINEBOT_OWNER_ID=//p' "$env_file")
    [[ $owner_id =~ ^[0-9a-f]{48}$ ]] || fail controller_identity
    control_directory=$(cd -P "$(dirname "$env_file")" && pwd)
    owner_location=$(printf '%s\n' "$control_directory" | sha256sum | cut -c 1-64)
    owner_marker=$(control_marker_id owner "$project" "$owner_id" "$image" "$owner_location") || fail owner_marker
    run_launcher status --name "$name" || fail "${mode}_status"
    first_container=$(running_container) || fail "${mode}_container_identity"
    probe_ports || fail "${mode}_published_ports"
    fixture="winebot-published-launcher:$source_sha:$mode"
    docker_quiet exec --user 1000:1000 "$first_container" sh -eu -c \
        'test ! -e /userdata/published-launcher-proof.txt; printf "%s\n" "$1" > /userdata/published-launcher-proof.txt; sync /userdata/published-launcher-proof.txt' \
        sh "$fixture" || fail "${mode}_fixture_write"
    # A second host control directory cannot seize this existing instance.
    if launcher_in_state "$work/foreign-state" start --name "$name" --image "$image" \
        --mode "$mode" --visual "$visual" --api-port "$api_port" --viewer-port "$viewer_port" \
        >"$work/foreign-$mode.log" 2>&1; then
        fail "${mode}_foreign_controller_accepted"
    fi
    grep -Fxq 'WINEBOT_RUNTIME stage=owner_mismatch' "$work/foreign-$mode.log" || fail "${mode}_foreign_refusal_reason"
    [[ $(running_container) == "$first_container" ]] || fail "${mode}_foreign_controller_changed_container"
    cmp -s "$env_file" "$work/saved-$mode.env" || fail "${mode}_foreign_controller_changed_credentials"
    [[ $(control_marker_id owner "$project" "$owner_id" "$image" "$owner_location") == "$owner_marker" ]] || fail "${mode}_foreign_controller_changed_owner"
    docker_quiet exec --user 1000:1000 "$first_container" python3 -c \
        'import pathlib,sys; assert pathlib.Path("/userdata/published-launcher-proof.txt").read_bytes() == (sys.argv[1]+"\n").encode()' \
        "$fixture" || fail "${mode}_foreign_controller_changed_state"
    probe_ports || fail "${mode}_foreign_controller_disrupted_ports"
    printf 'WINE11_PUBLISHED_LAUNCHER mode=%s stage=foreign_controller_refused result=pass\n' "$mode"
    run_launcher stop --name "$name" || fail "${mode}_stop"
    existing=$(docker_capture ps -aq --filter "label=com.docker.compose.project=$project") || fail project_inventory
    [[ -z $existing ]] || fail "${mode}_stop_incomplete"
    for volume in "${current_volumes[@]}"; do
        owner=$(docker_capture volume inspect --format '{{index .Labels "io.winebot.fixture-owner"}}' "$volume") || fail "${mode}_state_not_retained"
        [[ $owner == "$fixture_owner" ]] || fail "${mode}_state_ownership_changed"
    done
    # Omit all options except the name: exercise the persisted user path.
    run_launcher start --name "$name" || fail "${mode}_restart"
    cmp -s "$env_file" "$work/saved-$mode.env" || fail "${mode}_credentials_changed"
    run_launcher status --name "$name" || fail "${mode}_restart_status"
    second_container=$(running_container) || fail "${mode}_recreated_identity"
    [[ $first_container != "$second_container" ]] || fail "${mode}_not_recreated"
    probe_ports || fail "${mode}_restart_ports"
    docker_quiet exec --user 1000:1000 "$second_container" python3 -c \
        'import pathlib,sys; assert pathlib.Path("/userdata/published-launcher-proof.txt").read_bytes() == (sys.argv[1]+"\n").encode()' \
        "$fixture" || fail "${mode}_state_replay"
    run_launcher stop --name "$name" || fail "${mode}_final_stop"
    printf 'WINE11_PUBLISHED_LAUNCHER mode=%s stage=recreated_state_verified result=pass\n' "$mode"

    # Preserve the positive journey above, then provoke an actual Wine
    # quiescence failure in only this owned disposable fixture. Wine -k itself
    # resumes SIGSTOP'ed servers, so a process stop alone is not this oracle.
    run_launcher start --name "$name" || fail "${mode}_fault_start"
    fault_container=$(running_container) || fail "${mode}_fault_identity"
    [[ $fault_container != "$second_container" ]] || fail "${mode}_fault_not_recreated"
    [[ -z $(docker_capture inspect --format '{{.HostConfig.PidMode}}' "$fault_container") ]] || fail "${mode}_fault_shared_pid_namespace"
    if ! docker_quiet exec -i --user 1000:1000 "$fault_container" python3 - <<'PY'
import os
import subprocess
from pathlib import Path

assert os.getuid() == 1000
prefix = Path("/wineprefix")
assert prefix.is_dir() and not prefix.is_symlink()
assert prefix.stat().st_uid == 1000 and (prefix / "system.reg").is_file()
servers = []
for directory in Path("/proc").iterdir():
    if not directory.name.isdecimal() or int(directory.name) <= 1:
        continue
    try:
        if directory.stat().st_uid == 1000 and (directory / "comm").read_text().strip() in {"wineserver", "wineserver64"}:
            servers.append(int(directory.name))
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        continue
assert len(servers) == 1
os.chmod(prefix, 0)
# Real Wine must fail to enter its prefix; no command or program is replaced.
result = subprocess.run(["wineserver", "-k"], stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, timeout=3, check=False)
assert result.returncode != 0
os.kill(servers[0], 0)
assert prefix.stat().st_mode & 0o777 == 0
PY
    then
        fail "${mode}_quiesce_fault_not_established"
    fi
    if launcher_in_state "$work/state" stop --name "$name" >"$work/dirty-stop-$mode.log" 2>&1; then
        fail "${mode}_unclean_stop_reported_clean"
    fi
    grep -Fxq 'WINEBOT_RUNTIME stage=stopped_unclean_restart_blocked' "$work/dirty-stop-$mode.log" || fail "${mode}_unclean_stop_reason"
    running=$(docker_capture ps -q --no-trunc --filter "id=$fault_container") || fail "${mode}_fault_termination_inventory"
    [[ -z $running ]] || fail "${mode}_fault_container_still_running"
    existing=$(docker_capture ps -aq --filter "label=com.docker.compose.project=$project") || fail project_inventory
    [[ -z $existing ]] || fail "${mode}_unclean_stop_incomplete"
    cmp -s "$env_file" "$work/saved-$mode.env" || fail "${mode}_unclean_stop_changed_credentials"
    [[ -d $control_directory/admission.blocked && ! -L $control_directory/admission.blocked \
        && -d $control_directory/stop.requested && ! -L $control_directory/stop.requested ]] || fail "${mode}_admission_not_blocked"
    control_marker_id stop "$project" "$owner_id" "$image" "$owner_location" >/dev/null || fail "${mode}_stop_marker_missing"
    for volume in "${current_volumes[@]}"; do
        owner=$(docker_capture volume inspect --format '{{index .Labels "io.winebot.fixture-owner"}}' "$volume") || fail "${mode}_unclean_state_not_retained"
        [[ $owner == "$fixture_owner" ]] || fail "${mode}_unclean_state_ownership_changed"
    done
    if launcher_in_state "$work/state" start --name "$name" >"$work/blocked-start-$mode.log" 2>&1; then
        fail "${mode}_unclean_restart_accepted"
    fi
    grep -Fxq 'WINEBOT_RUNTIME stage=admission_blocked' "$work/blocked-start-$mode.log" || fail "${mode}_blocked_restart_reason"
    existing=$(docker_capture ps -aq --filter "label=com.docker.compose.project=$project") || fail project_inventory
    [[ -z $existing ]] || fail "${mode}_blocked_restart_created_container"
    docker_quiet run --rm --network none --read-only --cap-drop ALL \
        --security-opt no-new-privileges --user 1000:1000 \
        -v "$project-userdata:/userdata:ro" --entrypoint python3 "$image" -c \
        'import pathlib,sys; assert pathlib.Path("/userdata/published-launcher-proof.txt").read_bytes() == (sys.argv[1]+"\n").encode()' \
        "$fixture" || fail "${mode}_unclean_stop_changed_state"
    printf 'WINE11_PUBLISHED_LAUNCHER mode=%s stage=unclean_stop_terminated_and_blocked result=pass\n' "$mode"
done
all_passed=1

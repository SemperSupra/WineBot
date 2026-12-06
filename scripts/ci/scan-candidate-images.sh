#!/usr/bin/env bash
# Scan an exported image archive, without lending the scanner a Docker socket.
# The amd64 scanner digest is from the publisher's official package inventory:
# https://github.com/aquasecurity/trivy/pkgs/container/trivy/474947940?tag=0.65.0
set -euo pipefail
bash scripts/ci/validate-candidate-custody.sh
mkdir -p artifacts/candidate-images .cache/candidate-trivy
scanner=ghcr.io/aquasecurity/trivy@sha256:16f1ee8462d0ba07dd69239150d60ba7b591c55e02dfc33a3fc19710b861d180
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
for mode in runtime instrumented; do
    bash scripts/ci/validate-candidate-custody.sh
    image_id="$(docker image inspect --format '{{.Id}}' "winebot:candidate-$mode")"
    docker image save "$image_id" --output "$work/image.tar"
    scan_status=0
    docker run --rm --read-only --cap-drop ALL --security-opt no-new-privileges \
        --user "$(id -u):$(id -g)" --tmpfs /tmp:rw,nosuid,nodev,size=512m \
        -v "$work/image.tar:/image.tar:ro" -v "$work:/out" \
        -v "$PWD/.cache/candidate-trivy:/cache" \
        "$scanner" image --cache-dir /cache --quiet --scanners vuln \
        --input /image.tar --list-all-pkgs --format json --output /out/scan.json \
        --exit-code 1 --ignore-unfixed --severity CRITICAL,HIGH \
        >"$work/scanner.log" 2>&1 || scan_status=$?
    if [ ! -s "$work/scan.json" ]; then
        printf 'WINE11_CANDIDATE mode=%s stage=scanner_unavailable result=fail\n' "$mode" >&2
        exit 1
    fi
    docker run --rm -i --network none --read-only --cap-drop ALL \
        --user "$(id -u):$(id -g)" -v "$work:/scan:ro" \
        --entrypoint python3 "$image_id" - /scan/scan.json "$image_id" \
        < scripts/ci/project-candidate-cves.py
    # Independent installed Python witness from the exact image that was
    # actually exercised. Do not equate runner wheel resolution with the
    # Debian runtime or treat an aggregate scanner package count as coverage.
    docker run --rm -i --network none --read-only --cap-drop ALL \
        --security-opt no-new-privileges --user 1000:1000 \
        -v "$work/scan.json:/scan.json:ro" \
        -v "$PWD/requirements/requirements-rel.txt:/pins.txt:ro" \
        --entrypoint python3 "$image_id" -I - "$mode" "$image_id" <<'PY'
import importlib.metadata as md
import json
import re
import sys
from pathlib import Path

mode, image_id = sys.argv[1:]
def fail(stage):
    sys.exit(f"WINE11_INSTALLED_PYTHON mode={mode} stage={stage} result=fail")

def canonical(name):
    return re.sub(r"[-_.]+", "-", name).lower()

try:
    pins = {}
    for raw in Path("/pins.txt").read_text().splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)==([A-Za-z0-9_.+!-]+)", line)
        if not match or canonical(match[1]) in pins:
            fail("manifest_contract")
        pins[canonical(match[1])] = match[2]
    installed = {}
    for dist in md.distributions():
        if (dist.read_text("INSTALLER") or "").strip() != "pip":
            continue
        name, version = canonical(dist.metadata["Name"]), dist.version
        if not re.fullmatch(r"[a-z0-9-]+", name) or not re.fullmatch(r"[A-Za-z0-9_.+!-]+", version):
            fail("installed_record")
        if name in installed:
            fail("duplicate_pip_distribution")
        installed[name] = version
    if not pins or len(installed) <= len(pins):
        fail("inventory_empty")
    for name, version in pins.items():
        if installed.get(name) != version or md.version(name) != version:
            fail("direct_pin_mismatch")
    report = json.loads(Path("/scan.json").read_text())
    if report["Metadata"]["ImageID"] != image_id:
        fail("scan_identity")
    observed = set()
    for result in report["Results"]:
        if result.get("Type") not in {"python-pkg", "pip"}:
            continue
        for pkg in result.get("Packages") or []:
            name, version = canonical(pkg["Name"]), pkg["Version"]
            if not name or not isinstance(version, str) or not version:
                fail("scanner_record")
            observed.add((name, version))
    expected = set(installed.items())
    matched = len(expected & observed)
    print(f"WINE11_INSTALLED_PYTHON mode={mode} interpreter={sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
          f" direct={len(pins)} pip_installed={len(expected)} matched={matched}")
    if matched != len(expected):
        fail("scanner_coverage")
    print(f"WINE11_INSTALLED_PYTHON mode={mode} stage=qualified result=pass")
except (OSError, ValueError, KeyError, TypeError, AttributeError):
    fail("report_validation")
PY
    # Check metadata-level dependency consistency in the actual runtime,
    # including dependencies provided by the distro. Raw output stays private.
    if ! docker run --rm --network none --read-only --cap-drop ALL \
        --security-opt no-new-privileges --user 1000:1000 \
        --entrypoint python3 "$image_id" -I -m pip --disable-pip-version-check check \
        >"$work/pip-check.log" 2>&1; then
        printf 'WINE11_INSTALLED_PYTHON mode=%s stage=pip_check result=fail\n' "$mode" >&2
        exit 1
    fi
    printf 'WINE11_INSTALLED_PYTHON mode=%s stage=pip_check result=pass\n' "$mode"
    # Independent visibility of vulnerabilities excluded by --ignore-unfixed.
    # Reuse the exact saved image and freshly populated DB/cache, but prohibit
    # network and DB updates on this second pass. Do not change the existing
    # fixed-vulnerability policy; excluded findings require separate review.
    all_status=0
    docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
        --user "$(id -u):$(id -g)" --tmpfs /tmp:rw,nosuid,nodev,size=512m \
        -v "$work/image.tar:/image.tar:ro" -v "$work:/out" \
        -v "$PWD/.cache/candidate-trivy:/cache" \
        "$scanner" image --cache-dir /cache --quiet --scanners vuln \
        --skip-db-update --skip-java-db-update --offline-scan \
        --input /image.tar --list-all-pkgs --format json --output /out/all-status.json \
        --exit-code 1 --severity CRITICAL,HIGH \
        >"$work/all-status.log" 2>&1 || all_status=$?
    docker run --rm -i --network none --read-only --cap-drop ALL \
        --security-opt no-new-privileges --user "$(id -u):$(id -g)" \
        -v "$work:/scan:ro" --entrypoint python3 "$image_id" -I - \
        "$mode" "$image_id" "$scan_status" "$all_status" <<'PY'
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
import subprocess

mode, image_id, fixed_status, all_status = sys.argv[1:]

def fail(stage):
    sys.exit(f"WINE11_IMAGE_ALL_STATUS mode={mode} stage={stage} result=fail")

def required(record, key):
    value = record[key]
    if not isinstance(value, str) or not value:
        fail("record_contract")
    return value

# Independent dpkg metadata is read from the exact image executing this
# verifier, not from scanner-provided source package annotations. No names
# or advisory IDs leave this temporary, network-disabled process.
def installed_sources():
    fmt = r"${db:Status-Status}\t${Package}\t${Version}\t${source:Package}\t${source:Version}\n"
    try:
        result = subprocess.run(["dpkg-query", "-W", "-f=" + fmt],
                                capture_output=True, text=True, check=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        fail("dpkg_inventory")
    sources = defaultdict(set)
    for line in result.stdout.splitlines():
        fields = line.split("\t")
        if len(fields) != 5:
            fail("dpkg_record_contract")
        status, package, version, source, source_version = fields
        if status != "installed":
            continue
        if not all((package, version, source, source_version)):
            fail("dpkg_record_contract")
        sources[(package, version)].add((source, source_version))
    if not sources:
        fail("dpkg_inventory_empty")
    return sources

# Bounded removal DOE: simulate on the exact immutable instrumented image.
# No package changes, no network, no raw apt output, no promotion. Count
# scanner records only when every installed architecture of name/version
# would be removed. This is a conservative screening estimate, not a rescan.
def removal_screen(excluded_findings):
    import re
    def run(args):
        try:
            return subprocess.run(args, capture_output=True, text=True,
                                  check=True, timeout=60,
                                  env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}).stdout
        except (OSError, subprocess.SubprocessError):
            fail("removal_screen_command")
    native = run(["dpkg", "--print-architecture"]).strip()
    fmt = r"${db:Status-Status}\t${Package}\t${Version}\t${Architecture}\n"
    inventory = defaultdict(set)
    for line in run(["dpkg-query", "-W", "-f=" + fmt]).splitlines():
        fields = line.split("\t")
        if len(fields) != 4:
            fail("removal_inventory_contract")
        status, name, version, arch = fields
        if status == "installed":
            if not all((name, version, arch)):
                fail("removal_inventory_contract")
            inventory[(name, version)].add(arch)
    if not inventory or not native:
        fail("removal_inventory_empty")
    factors = {
        "ffmpeg": ["ffmpeg"],
        "gdb": ["gdb"],
        "strace": ["strace"],
        "all_diagnostics": ["ffmpeg", "gdb", "strace"],
    }
    protected = {"winehq-stable", "wine-stable", "wine-stable-amd64",
                 "wine-stable-i386", "python3", "python3-pip", "openbox",
                 "x11vnc", "novnc", "websockify", "tint2", "xvfb", "bash",
                 "coreutils", "libc6", "dpkg", "apt"}
    for label, roots in factors.items():
        for auto in (False, True):
            args = ["apt-get", "--simulate", "-o", "Debug::NoLocking=true"]
            if auto:
                args.append("--autoremove")
            output = run(args + ["remove", "--", *roots])
            removed = defaultdict(set)
            for line in output.splitlines():
                if line.startswith(("Inst ", "Conf ", "Purg ")):
                    fail("removal_screen_nonremoval")
                if not line.startswith("Remv "):
                    continue
                match = re.match(r"^Remv (\S+) \[([^\]]+)\]", line)
                if not match:
                    fail("removal_screen_record")
                name, sep, arch = match[1].partition(":")
                key = (name, match[2])
                arches = inventory.get(key, set())
                if not sep:
                    # apt may omit the native/all architecture.
                    choices = arches & {native, "all"}
                    if len(choices) != 1:
                        fail("removal_screen_architecture")
                    arch = next(iter(choices))
                if arch not in arches or arch in removed[key]:
                    fail("removal_screen_identity")
                removed[key].add(arch)
            if not all(any(name == root for name, _ in removed) for root in roots):
                fail("removal_screen_missing_root")
            fully_removed = {key for key, arches in removed.items() if arches == inventory[key]}
            projected = Counter()
            for key, count in excluded_findings.items():
                if key[1] == "os-pkgs" and (key[4].split(":", 1)[0], key[5]) in fully_removed:
                    projected[key[6]] += count
            protected_count = len({name for name, _ in removed} & protected)
            print(f"WINE11_REMOVAL_SCREEN mode={mode} factor={label} autoremove={int(auto)}"
                  f" removed_instances={sum(map(len, removed.values()))}"
                  f" fully_removed_name_versions={len(fully_removed)}"
                  f" protected_root_names={protected_count}"
                  f" projected_high={projected['HIGH']} projected_critical={projected['CRITICAL']}")
    print(f"WINE11_REMOVAL_SCREEN mode={mode} stage=qualified cases=8 result=pass"
          " disposition=simulation_only")

def read_report(path, status):
    report = json.loads(Path(path).read_text())
    if report["Metadata"]["ImageID"] != image_id:
        fail("image_identity")
    results = report["Results"]
    if not isinstance(results, list) or not results:
        fail("empty_results")
    packages, findings, triage, attribution = Counter(), Counter(), Counter(), Counter()
    for result in results:
        scope = tuple(required(result, field) for field in ("Target", "Class", "Type"))
        for pkg in result.get("Packages") or []:
            packages[scope + (required(pkg, "Name"), required(pkg, "Version"),
                              pkg.get("ID", ""))] += 1
        for vuln in result.get("Vulnerabilities") or []:
            severity = required(vuln, "Severity")
            if severity not in {"HIGH", "CRITICAL"}:
                fail("severity_contract")
            # Keep raw package names and advisory identifiers out of public logs.
            # Classification is descriptive only; unknowns remain review-required.
            ecosystem = ("os" if scope[1] == "os-pkgs" else
                         "python" if scope[2] in {"python-pkg", "pip"} else
                         "other")
            fixed = vuln.get("FixedVersion") or ""
            status_value = vuln.get("Status") or "unknown"
            if not isinstance(fixed, str) or not isinstance(status_value, str):
                fail("triage_record_contract")
            status_bucket = status_value.lower()
            if status_bucket not in {"affected", "fixed", "not_affected", "under_investigation",
                                      "will_not_fix", "fix_deferred", "end_of_life", "unknown"}:
                status_bucket = "other"
            triage[(ecosystem, severity, "listed" if fixed.strip() else "not_listed", status_bucket)] += 1
            if ecosystem == "os":
                package = required(vuln, "PkgName").split(":", 1)[0]
                version = required(vuln, "InstalledVersion")
                matches = sources.get((package, version), set())
                if len(matches) != 1:
                    fail("dpkg_source_attribution")
                source, source_version = next(iter(matches))
                attribution[(severity, source, source_version)] += 1
            findings[scope + tuple(required(vuln, field) for field in
                                    ("VulnerabilityID", "PkgName", "InstalledVersion"))
                     + (severity, vuln.get("PkgID", ""))] += 1
    if not packages or status not in {"0", "1"} or (status == "1") != bool(findings):
        fail("exit_or_inventory_contract")
    return packages, findings, triage, attribution

try:
    sources = installed_sources()
    fixed_packages, fixed_findings, fixed_triage, fixed_attribution = read_report("/scan/scan.json", fixed_status)
    all_packages, all_findings, all_triage, all_attribution = read_report("/scan/all-status.json", all_status)
    if fixed_packages != all_packages:
        fail("inventory_mismatch")
    if fixed_findings - all_findings:
        fail("filtered_not_subset")
    excluded = sum((all_findings - fixed_findings).values())
    if mode == "instrumented":
        removal_screen(all_findings - fixed_findings)
    if fixed_triage - all_triage:
        fail("triage_not_subset")
    excluded_triage = all_triage - fixed_triage
    if sum(excluded_triage.values()) != excluded:
        fail("triage_count_mismatch")
    if fixed_attribution - all_attribution:
        fail("source_attribution_not_subset")
    excluded_attribution = all_attribution - fixed_attribution
    for severity in ("CRITICAL", "HIGH"):
        expected = sum(count for (ecosystem, sev, _, _), count in excluded_triage.items()
                       if ecosystem == "os" and sev == severity)
        by_source = Counter()
        for (sev, source, _version), count in excluded_attribution.items():
            if sev == severity:
                by_source[source] += count
        if sum(by_source.values()) != expected:
            fail("source_attribution_count")
        counts = sorted(by_source.values(), reverse=True)
        print(f"WINE11_OS_SOURCE_ATTRIBUTION mode={mode} severity={severity}"
              f" findings={expected} source_families={len(counts)}"
              f" largest_family={sum(counts[:1])} largest_five={sum(counts[:5])}")
    print(f"WINE11_OS_SOURCE_ATTRIBUTION mode={mode} stage=qualified result=pass")
    for (ecosystem, severity, fix, status_bucket), count in sorted(excluded_triage.items()):
        print(f"WINE11_IMAGE_EXCLUDED_TRIAGE mode={mode} ecosystem={ecosystem}"
              f" severity={severity} fixed_version={fix} status={status_bucket} count={count}")
    print(f"WINE11_IMAGE_EXCLUDED_TRIAGE mode={mode} stage=qualified count={excluded} result=pass")
    print(f"WINE11_IMAGE_ALL_STATUS mode={mode} packages={sum(all_packages.values())}"
          f" filtered_high_critical={sum(fixed_findings.values())}"
          f" all_high_critical={sum(all_findings.values())} excluded={excluded}")
    print(f"WINE11_IMAGE_ALL_STATUS mode={mode} stage=visibility result=pass"
          f" disposition={'review_required' if excluded else 'no_excluded_findings'}")
except (OSError, ValueError, KeyError, TypeError, AttributeError):
    fail("report_validation")
PY
    # R104: clean-layer experiment, not an installed-package deletion layer.
    # Preserve the full instrumented baseline and use the exact same source
    # recipe with one explicit factor: never install FFmpeg in this variant.
    if [ "$mode" = instrumented ] && [ "$scan_status" = 0 ]; then
        (
            set -euo pipefail
            tag="winebot:rdte-ffmpeg-clean-$GITHUB_RUN_ID"
            context="$(mktemp -d)"
            recorder_tag="winebot:rdte-recorder-minimal-$GITHUB_RUN_ID"
            own_recorder=0
            cleanup_variant() {
                if [ "$own_recorder" = 1 ]; then docker image rm "$recorder_tag" >/dev/null 2>&1 || true; fi
                docker image rm "$tag" >/dev/null 2>&1 || true
                rm -rf "$context"
                rm -f "$work/variant.tar" "$work/variant.json" "$work/variant.log" \
                    "$work/baseline-dpkg.tsv" "$work/variant-dpkg.tsv" \
                    "$work/recorder.tar" "$work/recorder.json" "$work/recorder-dpkg.tsv"
            }
            trap cleanup_variant EXIT
            fail_variant() {
                printf 'WINE11_REMOVAL_CLEAN stage=%s result=fail\n' "$1" >&2
                exit 1
            }
            [ "$(docker image inspect --format '{{.Id}}' winebot:candidate-instrumented)" = "$image_id" ] || fail_variant base_identity
            if docker image inspect "$tag" >/dev/null 2>&1; then
                fail_variant unexpected_existing_tag
            fi
            source_sha="$(git rev-parse HEAD)"
            [ "$source_sha" = "$CANDIDATE_SOURCE_SHA" ] || fail_variant source_identity
            build_date="$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.created"}}' "$image_id")"
            [ "$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image_id")" = "$source_sha" ] || fail_variant source_label
            git show "$source_sha:docker/Dockerfile" >"$context/original"
            cmp -s "$context/original" docker/Dockerfile || fail_variant recipe_identity
            # One exact substitution in the final diagnostic stage only.
            python3 - "$context/original" "$context/Dockerfile" <<'PY'
from pathlib import Path
import sys
source = Path(sys.argv[1]).read_text()
needle = "RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg gdb strace"
stage = "FROM candidate-common AS intent-instrumented"
if source.count(needle) != 1 or source.count(stage) != 1 or needle not in source.split(stage)[1]:
    sys.exit("WINE11_REMOVAL_CLEAN stage=recipe_contract result=fail")
Path(sys.argv[2]).write_text(source.replace(needle, needle.replace("ffmpeg ", "")) +
    '\nLABEL io.winebot.release_channel="rdte-only"\nENV WINEBOT_RELEASE_CHANNEL=rdte-only\n')
PY
            if ! docker build --pull=false --file "$context/Dockerfile" --target intent-instrumented \
                --build-arg BASE_IMAGE=winebot-base:candidate \
                --build-arg "VCS_REF=$source_sha" --build-arg "BUILD_DATE=$build_date" \
                --build-arg SOURCE_REPO=https://github.com/SemperSupra/WineBot \
                --tag "$tag" . >"$work/variant.log" 2>&1; then
                fail_variant clean_build
            fi
            variant_id="$(docker image inspect --format '{{.Id}}' "$tag")"
            [ "$variant_id" != "$image_id" ] || fail_variant derivative_identity
            [ "$(docker image inspect --format '{{.Id}}' winebot:candidate-instrumented)" = "$image_id" ] || fail_variant base_changed
            [ "$(docker image inspect --format '{{index .Config.Labels "io.winebot.release_channel"}}' "$variant_id")" = rdte-only ] || fail_variant quarantine_label
            # Require the exact common runtime layer chain; the full diagnostic
            # install layer must not be inherited. This is a layer-ancestry
            # witness, not a byte-level archive audit of every base layer.
            docker image inspect --format '{{json .RootFS.Layers}}' winebot:candidate-runtime >"$context/runtime.json"
            docker image inspect --format '{{json .RootFS.Layers}}' "$image_id" >"$context/full.json"
            docker image inspect --format '{{json .RootFS.Layers}}' "$variant_id" >"$context/clean.json"
            python3 - "$context" <<'PY'
import json
from pathlib import Path
import sys
root = Path(sys.argv[1])
runtime, full, clean = [json.loads((root / (name + ".json")).read_text()) for name in ("runtime", "full", "clean")]
n = len(runtime)
if not n or len(full) <= n or len(clean) <= n or full[:n] != runtime or clean[:n] != runtime or full[n] in clean:
    sys.exit("WINE11_REMOVAL_CLEAN stage=layer_ancestry result=fail")
print("WINE11_REMOVAL_CLEAN stage=layer_ancestry result=pass")
PY
            for which in baseline variant; do
                selected="$image_id"
                if [ "$which" = variant ]; then selected="$variant_id"; fi
                docker run --rm --network none --read-only --cap-drop ALL \
                    --security-opt no-new-privileges --user 1000:1000 \
                    --entrypoint dpkg-query "$selected" -W \
                    '-f=${db:Status-Status}\t${Package}\t${Version}\t${Architecture}\n' \
                    >"$work/$which-dpkg.tsv" || fail_variant inventory
            done
            # Explicitly limited capability witness: no recording is claimed.
            # Neither debugger invocation nor service-level replay is implied.
            if ! docker run --rm --network none --read-only --cap-drop ALL \
                --security-opt no-new-privileges --user 1000:1000 \
                --entrypoint bash "$variant_id" -ec \
                'if command -v ffmpeg; then exit 1; fi; wine --version; gdb --version; strace -V; python3 -I -m pip --disable-pip-version-check check; python3 -I -c "import fastapi"' \
                >"$work/variant.log" 2>&1; then
                fail_variant retained_tool_smoke
            fi
            printf 'WINE11_REMOVAL_CLEAN stage=retained_tool_smoke result=pass recording=not_qualified\n'
            # R105: The current instrumented contract requires FFmpeg. Do not
            # weaken its health checks or pretend this is a compatible runtime.
            # Independently test the transport for a separated recorder using
            # a synthetic X server, not a WineBot session or user display.
            if ! docker run --rm --network none --read-only --cap-drop ALL \
                --security-opt no-new-privileges --user 1000:1000 \
                --entrypoint python3 "$variant_id" -I -c \
                'import sys,shutil; sys.path.insert(0,"/"); from api.core.runtime_modes import required_tools; assert "ffmpeg" in required_tools() and shutil.which("ffmpeg") is None' \
                >"$work/variant.log" 2>&1; then
                fail_variant required_tool_contract
            fi
            printf 'WINE11_RECORDER_ISOLATION stage=required_tool_contract result=pass disposition=service_replay_blocked\n'
            # R106: compare a standalone recorder with the full comparator,
            # using the already pinned Debian tool-builder base and an empty
            # build context. No WineBot source, Wine prefix or host display.
            if docker image inspect "$recorder_tag" >/dev/null 2>&1; then fail_variant recorder_tag_occupied; fi
            mkdir "$context/recorder"
            recorder_base="$(sed -n 's/^ARG TOOL_BUILDER_BASE_IMAGE=//p' "$context/original")"
            [[ "$recorder_base" =~ ^debian@sha256:[0-9a-f]{64}$ ]] || fail_variant recorder_base_contract
            cat >"$context/recorder/Dockerfile" <<EOF
FROM $recorder_base
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && apt-get clean && rm -rf /var/lib/apt/lists/*
LABEL io.winebot.release_channel="rdte-only"
LABEL org.opencontainers.image.revision="$source_sha"
USER 1000:1000
ENTRYPOINT ["ffmpeg"]
EOF
            if ! docker build --pull=false --tag "$recorder_tag" "$context/recorder" >"$work/variant.log" 2>&1; then
                fail_variant recorder_build
            fi
            own_recorder=1
            recorder_id="$(docker image inspect --format '{{.Id}}' "$recorder_tag")"
            [ "$recorder_id" != "$image_id" ] && [ "$recorder_id" != "$variant_id" ] || fail_variant recorder_identity
            [ "$(docker image inspect --format '{{index .Config.Labels "io.winebot.release_channel"}}' "$recorder_id")" = rdte-only ] || fail_variant recorder_label
            docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
                --user 1000:1000 --entrypoint dpkg-query "$recorder_id" -W \
                '-f=${db:Status-Status}\t${Package}\t${Version}\t${Architecture}\n' >"$work/recorder-dpkg.tsv" || fail_variant recorder_inventory
            python3 - "$work/recorder-dpkg.tsv" <<'PY'
from pathlib import Path
import sys
rows = [line.split("\t") for line in Path(sys.argv[1]).read_text().splitlines()]
names = {row[1] for row in rows if row[0] == "installed"}
if "ffmpeg" not in names or names & {"wine", "wine64", "wine32", "gdb", "strace", "xvfb", "x11vnc"}:
    sys.exit("WINE11_RECORDER_MINIMAL stage=package_roots result=fail")
print("WINE11_RECORDER_MINIMAL stage=package_roots result=pass")
PY
            (
                set -euo pipefail
                server="winebot-rdte-x11-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
                scratch="$(mktemp -d)"
                own_server=0
                negative_id=""
                cleanup_recorder() {
                    if [ -n "$negative_id" ]; then docker rm -f "$negative_id" >/dev/null 2>&1 || true; fi
                    if [ "$own_server" = 1 ]; then docker rm -f "$server" >/dev/null 2>&1 || true; fi
                    rm -rf "$scratch"
                }
                trap cleanup_recorder EXIT
                fail_recorder() {
                    printf 'WINE11_RECORDER_ISOLATION stage=%s result=fail\n' "$1" >&2
                    exit 1
                }
                if docker container inspect "$server" >/dev/null 2>&1; then fail_recorder occupied_name; fi
                mkdir "$scratch/socket" "$scratch/auth" "$scratch/output"
                chmod 1777 "$scratch/socket"
                touch "$scratch/auth/Xauthority" "$scratch/auth/empty"
                chmod 600 "$scratch/auth/"*
                sandbox=(--network none --read-only --cap-drop ALL --security-opt no-new-privileges
                    --user "$(id -u):$(id -g)" --pids-limit 64 --memory 256m --cpus 1
                    --tmpfs /tmp:rw,nosuid,nodev,size=32m --hostname rdte-x11
                    -e HOME=/tmp -e DISPLAY=:97 -e XAUTHORITY=/auth/Xauthority)
                cookie="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
                docker run --rm "${sandbox[@]}" -v "$scratch/auth:/auth" \
                    --entrypoint xauth "$variant_id" -f /auth/Xauthority add :97 . "$cookie" \
                    >"$scratch/private.log" 2>&1 || fail_recorder authority
                unset cookie
                [ -s "$scratch/auth/Xauthority" ] || fail_recorder empty_authority
                shared=(-v "$scratch/socket:/tmp/.X11-unix" -v "$scratch/auth:/auth:ro")
                docker run -d --name "$server" "${sandbox[@]}" "${shared[@]}" \
                    --entrypoint Xvfb "$variant_id" :97 -screen 0 320x240x24 \
                    -noreset -nolisten tcp -auth /auth/Xauthority >"$scratch/private.log" 2>&1 || fail_recorder server_start
                own_server=1
                [ "$(docker inspect --format '{{.HostConfig.NetworkMode}} {{.HostConfig.ReadonlyRootfs}} {{.Config.Image}}' "$server")" = "none true $variant_id" ] || fail_recorder server_identity
                [ -z "$(docker port "$server")" ] || fail_recorder port_exposure
                ready=0
                for attempt in $(seq 1 15); do
                    if timeout 5 docker exec "$server" xdpyinfo >"$scratch/private.log" 2>&1; then ready=1; break; fi
                    sleep 1
                done
                [ "$ready" = 1 ] || fail_recorder display_unready
                # A client with no cookie must fail while an authenticated
                # client can subsequently capture pixels over only the socket.
                if timeout 15 docker run --rm "${sandbox[@]}" -v "$scratch/socket:/tmp/.X11-unix" \
                    -v "$scratch/auth/empty:/auth/empty:ro" -e XAUTHORITY=/auth/empty --entrypoint xdpyinfo "$image_id" \
                    >"$scratch/private.log" 2>&1; then
                    fail_recorder unauthorized_display
                else
                    status=$?
                    [ "$status" = 1 ] || fail_recorder negative_infrastructure
                fi
                printf 'WINE11_RECORDER_ISOLATION stage=no_cookie_denied result=pass\n'
                for recorder in full minimal; do
                    selected_recorder="$image_id"
                    if [ "$recorder" = minimal ]; then selected_recorder="$recorder_id"; fi
                for color in red blue; do
                    timeout 10 docker exec "$server" xsetroot -solid "$color" \
                        >"$scratch/private.log" 2>&1 || fail_recorder synthetic_frame
                    timeout 30 docker run --rm "${sandbox[@]}" "${shared[@]}" \
                        -v "$scratch/output:/out" --entrypoint ffmpeg "$selected_recorder" \
                        -nostdin -loglevel error -f x11grab -draw_mouse 0 \
                        -video_size 320x240 -framerate 5 -i :97.0 -frames:v 5 \
                        -threads 1 -c:v ffv1 -y "/out/$recorder-$color.mkv" \
                        >"$scratch/private.log" 2>&1 || fail_recorder capture
                    timeout 20 docker run --rm "${sandbox[@]}" \
                        -v "$scratch/output:/out:ro" --entrypoint ffmpeg "$image_id" \
                        -nostdin -loglevel error -i "/out/$recorder-$color.mkv" \
                        -f rawvideo -pix_fmt rgb24 - \
                        >"$scratch/$recorder-$color.rgb" 2>"$scratch/private.log" || fail_recorder decode
                done
                done
                # R107: recorder receives only a bounded byte stream, never
                # the display socket, Xauthority, host directory or output mount.
                # This is a trusted producer experiment, not a production broker.
                stream_sandbox=(--network none --read-only --cap-drop ALL --security-opt no-new-privileges
                    --user "$(id -u):$(id -g)" --pids-limit 64 --memory 256m --cpus 1
                    --tmpfs /tmp:rw,nosuid,nodev,size=32m --hostname rdte-x11 -e HOME=/tmp -e DISPLAY=:97
                    -e XAUTHORITY=/nonexistent)
                # Use the same display spelling that already passed the full
                # and minimal capture loops above. The unix: spelling failed
                # even with valid authentication in R109. Establish the paired
                # positive before interpreting any negative as access denial.
                timeout 30 docker run --rm "${sandbox[@]}" "${shared[@]}" \
                    --entrypoint ffmpeg "$recorder_id" -nostdin -loglevel error \
                    -f x11grab -draw_mouse 0 -video_size 320x240 -framerate 5 -i :97.0 -frames:v 1 -f null - \
                    >"$scratch/private.log" 2>&1 || fail_recorder stream_local_positive
                printf 'WINE11_RECORDER_STREAM stage=local_transport_positive result=pass\n'
                # Keep startup/timeout distinct from an observed display-open
                # failure; use identical FFmpeg grab arguments in both arms.
                negative_id="$(docker create "${stream_sandbox[@]}" --entrypoint /bin/sh "$recorder_id" -ec '
                    test ! -e /tmp/.X11-unix/X97 && test ! -e /nonexistent || exit 42
                    exec ffmpeg -nostdin -loglevel error -f x11grab -draw_mouse 0 -video_size 320x240 -framerate 5 -i :97.0 -frames:v 1 -f null -
                ')" || fail_recorder stream_negative_create
                [ "$(docker inspect --format '{{.HostConfig.NetworkMode}} {{.HostConfig.ReadonlyRootfs}} {{len .HostConfig.Binds}} {{len .HostConfig.Mounts}}' "$negative_id")" = "none true 0 0" ] || fail_recorder stream_negative_boundary
                status=0
                timeout 45 docker start -a "$negative_id" >"$scratch/private.log" 2>&1 || status=$?
                state="$(docker inspect --format '{{.State.Status}} {{.State.ExitCode}}' "$negative_id")" || fail_recorder stream_negative_inspect
                printf 'WINE11_RECORDER_STREAM stage=negative_observed command_status=%s container_state=%s\n' "$status" "$state"
                if [ "$status" = 0 ]; then fail_recorder stream_direct_display; fi
                # FFmpeg may return AVERROR(EIO) (-5, shell exit 251).
                # Require the attached command and actual container exit to
                # agree; neither an arbitrary exit nor a timeout proves denial.
                case "$status" in
                    1|251) [ "$state" = "exited $status" ] || fail_recorder stream_negative_infrastructure ;;
                    *) fail_recorder stream_negative_infrastructure ;;
                esac
                grep -Eiq 'cannot open display :97[.]0(,|[[:space:]]|$)' "$scratch/private.log" || fail_recorder stream_negative_unclassified
                printf 'WINE11_RECORDER_STREAM stage=negative_classified reason=display_open_denied result=pass\n'
                docker rm "$negative_id" >/dev/null || fail_recorder stream_negative_cleanup
                negative_id=""
                # R111: capture each changing synthetic frame independently.
                # Opposite alternating sequences distinguish dropped, repeated,
                # reordered and stale frames; no live user display or media custody.
                for color in red blue; do
                    if [ "$color" = red ]; then
                        sequence=(red blue red blue red)
                    else
                        sequence=(blue red blue red blue)
                    fi
                    : >"$scratch/input.rgb"
                    for frame_color in "${sequence[@]}"; do
                        timeout 10 docker exec "$server" xsetroot -solid "$frame_color" \
                            >"$scratch/private.log" 2>&1 || fail_recorder stream_synthetic_frame
                        timeout 15 docker exec "$server" import -window root -depth 8 rgb:- \
                            >"$scratch/producer.rgb" 2>"$scratch/private.log" || fail_recorder stream_producer
                        python3 - "$scratch/producer.rgb" "$frame_color" >>"$scratch/input.rgb" <<'PY'
from pathlib import Path
import sys
frame = Path(sys.argv[1]).read_bytes()
primary = {"red": 0, "blue": 2}[sys.argv[2]]
if len(frame) != 320 * 240 * 3:
    sys.exit("WINE11_RECORDER_STREAM stage=producer_size result=fail")
means = [sum(frame[i::3]) / (320 * 240) for i in range(3)]
if means[primary] < 220 or any(means[i] > 30 for i in range(3) if i != primary):
    sys.exit("WINE11_RECORDER_STREAM stage=producer_pixels result=fail")
sys.stdout.buffer.write(frame)
PY
                    done
                    [ "$(wc -c <"$scratch/input.rgb")" -eq 1152000 ] || fail_recorder stream_input_size
                    timeout 30 docker run --rm -i "${stream_sandbox[@]}" --entrypoint ffmpeg "$recorder_id" \
                        -nostdin -loglevel error -f rawvideo -pixel_format rgb24 -video_size 320x240 \
                        -framerate 5 -i pipe:0 -frames:v 5 -threads 1 -c:v ffv1 -f matroska pipe:1 \
                        <"$scratch/input.rgb" >"$scratch/output/stream-$color.mkv" 2>"$scratch/private.log" \
                        || fail_recorder stream_encode
                    timeout 20 docker run --rm "${sandbox[@]}" \
                        -v "$scratch/output:/out:ro" --entrypoint ffmpeg "$image_id" \
                        -nostdin -loglevel error -i "/out/stream-$color.mkv" -f rawvideo -pix_fmt rgb24 - \
                        >"$scratch/stream-$color.rgb" 2>"$scratch/private.log" || fail_recorder stream_decode
                    cmp -s "$scratch/input.rgb" "$scratch/stream-$color.rgb" || fail_recorder stream_exact_pixels
                done
                printf 'WINE11_RECORDER_STREAM stage=qualified clips=2 frames=10 transitions=8 direct_display=denied exact_pixels=pass disposition=transport_only\n'
                python3 - "$scratch" <<'PY'
from pathlib import Path
import sys
root = Path(sys.argv[1])
frame_size = 320 * 240 * 3
for recorder in ("full", "minimal"):
    for color, primary in (("red", 0), ("blue", 2)):
        raw = (root / f"{recorder}-{color}.rgb").read_bytes()
        if len(raw) != 5 * frame_size:
            sys.exit("WINE11_RECORDER_ISOLATION stage=frame_count result=fail")
        for start in range(0, len(raw), frame_size):
            frame = raw[start:start + frame_size]
            means = [sum(frame[channel::3]) / (320 * 240) for channel in range(3)]
            if means[primary] < 220 or any(means[i] > 30 for i in range(3) if i != primary):
                sys.exit("WINE11_RECORDER_ISOLATION stage=pixel_oracle result=fail")
    print(f"WINE11_RECORDER_ISOLATION recorder={recorder} stage=qualified clips=2 frames=10 result=pass disposition=transport_only")
PY
            )
            docker image save "$variant_id" --output "$work/variant.tar" || fail_variant archive
            variant_status=0
            docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
                --user "$(id -u):$(id -g)" --tmpfs /tmp:rw,nosuid,nodev,size=512m \
                -v "$work/variant.tar:/image.tar:ro" -v "$work:/out" \
                -v "$PWD/.cache/candidate-trivy:/cache" \
                "$scanner" image --cache-dir /cache --quiet --scanners vuln \
                --skip-db-update --skip-java-db-update --offline-scan \
                --input /image.tar --list-all-pkgs --format json --output /out/variant.json \
                --exit-code 1 --severity CRITICAL,HIGH \
                >"$work/variant.log" 2>&1 || variant_status=$?
            docker image save "$recorder_id" --output "$work/recorder.tar" || fail_variant recorder_archive
            recorder_status=0
            docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
                --user "$(id -u):$(id -g)" --tmpfs /tmp:rw,nosuid,nodev,size=512m \
                -v "$work/recorder.tar:/image.tar:ro" -v "$work:/out" \
                -v "$PWD/.cache/candidate-trivy:/cache" \
                "$scanner" image --cache-dir /cache --quiet --scanners vuln \
                --skip-db-update --skip-java-db-update --offline-scan \
                --input /image.tar --list-all-pkgs --format json --output /out/recorder.json \
                --exit-code 1 --severity CRITICAL,HIGH \
                >"$work/variant.log" 2>&1 || recorder_status=$?
            docker run --rm -i --network none --read-only --cap-drop ALL \
                --security-opt no-new-privileges --user "$(id -u):$(id -g)" \
                -v "$work:/scan:ro" --entrypoint python3 "$image_id" -I - \
                "$image_id" "$variant_id" "$all_status" "$variant_status" "$recorder_id" "$recorder_status" <<'PY'
from collections import Counter
import json
from pathlib import Path
import sys

base_id, variant_id, base_status, variant_status, recorder_id, recorder_status = sys.argv[1:]
def fail(stage):
    sys.exit(f"WINE11_REMOVAL_CLEAN stage={stage} result=fail")

def installed(which):
    records = set()
    for line in Path(f"/scan/{which}-dpkg.tsv").read_text().splitlines():
        status, name, version, arch = line.split("\t")
        if status != "installed":
            continue
        key = (name, version, arch)
        if not all(key) or key in records:
            fail("inventory_contract")
        records.add(key)
    if not records:
        fail("inventory_empty")
    return records

def findings(filename, identity, status):
    report = json.loads(Path(filename).read_text())
    if report["Metadata"]["ImageID"] != identity:
        fail("scan_identity")
    results = report["Results"]
    if not results or not any(r.get("Packages") for r in results):
        fail("scan_inventory")
    counts = Counter()
    for result in results:
        for record in result.get("Vulnerabilities") or []:
            key = (result["Class"], result["Type"], record["VulnerabilityID"],
                   record["PkgName"], record["InstalledVersion"], record["Severity"])
            if not all(isinstance(v, str) and v for v in key) or key[-1] not in {"HIGH", "CRITICAL"}:
                fail("finding_contract")
            counts[key] += 1
    if status not in {"0", "1"} or (status == "1") != bool(counts):
        fail("scan_status")
    return counts

try:
    before, after = installed("baseline"), installed("variant")
    removed = before - after
    protected = {"wine", "wine64", "wine32", "python3", "openbox", "x11vnc",
                 "novnc", "websockify", "tint2", "xvfb", "bash", "coreutils",
                 "libc6", "dpkg", "apt", "gdb", "strace"}
    names = {p[0] for p in after}
    if after - before or "ffmpeg" in names or not any(p[0] == "ffmpeg" for p in removed):
        fail("package_delta")
    if {p[0] for p in removed} & protected or not {"gdb", "strace"} <= names:
        fail("protected_roots")
    old = findings("/scan/all-status.json", base_id, base_status)
    new = findings("/scan/variant.json", variant_id, variant_status)
    if new - old:
        fail("new_finding_records")
    removed_counts = Counter()
    for key, count in (old - new).items():
        removed_counts[key[-1]] += count
        package = key[3].split(":", 1)[0]
        if key[0] != "os-pkgs" or not any(p[:2] == (package, key[4]) for p in removed) or any(p[:2] == (package, key[4]) for p in after):
            fail("unexplained_finding_delta")
    if not removed_counts["HIGH"]:
        fail("no_measured_benefit")
    print(f"WINE11_REMOVAL_CLEAN factor=ffmpeg build_omission=1 removed_instances={len(removed)}"
          f" removed_high={removed_counts['HIGH']} removed_critical={removed_counts['CRITICAL']}"
          f" remaining_findings={sum(new.values())} new_findings=0")
    print("WINE11_REMOVAL_CLEAN stage=qualified result=pass disposition=rdte_only")
    recorder = findings("/scan/recorder.json", recorder_id, recorder_status)
    recorder_packages = installed("recorder")
    for record in recorder:
        if record[0] != "os-pkgs" or not any(p[:2] == (record[3].split(":", 1)[0], record[4]) for p in recorder_packages):
            fail("recorder_finding_inventory")
    # Count both per-image exposure instances and distinct finding keys.
    # Do not equate either measure with exploitability or security clearance.
    pair = new + recorder
    print(f"WINE11_RECORDER_MINIMAL packages={len(recorder_packages)} baseline_findings={sum(old.values())}"
          f" recorder_findings={sum(recorder.values())} split_findings={sum(pair.values())}"
          f" split_distinct_keys={len(pair)} baseline_distinct_keys={len(old)}"
          f" split_new_keys={len(pair.keys() - old.keys())}"
          f" split_critical={sum(v for k, v in pair.items() if k[-1] == 'CRITICAL')}"
          " disposition=review_required")
    print("WINE11_RECORDER_MINIMAL stage=measured result=pass disposition=rdte_only")
except (OSError, ValueError, KeyError, TypeError, AttributeError):
    fail("report_contract")
PY
        )
    fi
    rm -f "$work/all-status.json" "$work/all-status.log"
    docker run --rm --network none --read-only --cap-drop ALL \
        --security-opt no-new-privileges --user "$(id -u):$(id -g)" \
        --tmpfs /tmp:rw,nosuid,nodev,size=64m \
        -v "$work/scan.json:/scan.json:ro" \
        -v "$PWD/artifacts/candidate-images:/out" \
        "$scanner" convert --format cyclonedx --output "/out/$mode.cdx.json" /scan.json
    rm -f "$work/image.tar" "$work/scan.json"
    if [ "$scan_status" != 0 ]; then
        printf 'WINE11_CANDIDATE mode=%s stage=security_scan result=fail\n' "$mode" >&2
        exit 1
    fi
    printf 'WINE11_CANDIDATE mode=%s stage=security_scan result=pass\n' "$mode"
done

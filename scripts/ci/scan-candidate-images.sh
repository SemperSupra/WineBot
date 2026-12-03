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

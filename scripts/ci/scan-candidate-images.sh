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
mkdir -m 0700 "$work/inventory"
for mode in runtime instrumented; do
    bash scripts/ci/validate-candidate-custody.sh
    image_id="$(docker image inspect --format '{{.Id}}' "winebot:candidate-$mode")"
    docker image save "$image_id" --output "$work/image.tar"
    scan_dir="$work/scan-$mode"
    inventory_dir="$work/inventory/$mode"
    mkdir -m 0700 "$scan_dir" "$inventory_dir"
    scan_status=0
    docker run --rm --read-only --cap-drop ALL --security-opt no-new-privileges \
        --user "$(id -u):$(id -g)" --tmpfs /tmp:rw,nosuid,nodev,size=512m \
        -v "$work/image.tar:/image.tar:ro" -v "$scan_dir:/out" \
        -v "$PWD/.cache/candidate-trivy:/cache" \
        "$scanner" image --cache-dir /cache --quiet --scanners vuln \
        --input /image.tar --list-all-pkgs --format json --output /out/scan.json \
        --exit-code 1 --ignore-unfixed --severity CRITICAL,HIGH \
        >"$work/scanner.log" 2>&1 || scan_status=$?
    if [[ ! -f "$scan_dir/scan.json" || -L "$scan_dir/scan.json" || ! -s "$scan_dir/scan.json" ]]; then
        printf 'WINE11_CANDIDATE mode=%s stage=scanner_unavailable result=fail\n' "$mode" >&2
        exit 1
    fi
    docker run --rm -i --network none --read-only --cap-drop ALL \
        --user "$(id -u):$(id -g)" -v "$scan_dir/scan.json:/scan.json:ro" \
        --entrypoint python3 "$image_id" -I - /scan.json "$image_id" \
        < scripts/ci/project-candidate-cves.py
    docker run --rm --network none --read-only --cap-drop ALL \
        --security-opt no-new-privileges --user "$(id -u):$(id -g)" \
        --tmpfs /tmp:rw,nosuid,nodev,size=64m \
        -v "$scan_dir/scan.json:/scan.json:ro" \
        -v "$inventory_dir:/out" \
        "$scanner" convert --format cyclonedx --output "/out/$mode.cdx.json" /scan.json
    python3 -I scripts/ci/check-candidate-archive.py "$work/image.tar" "$image_id" \
        "$(git rev-parse HEAD)" "$mode" "$inventory_dir/$mode.cdx.json" \
        "$work/$mode.local.json" || exit 1
    rm -f "$work/image.tar" "$scan_dir/scan.json"
    if [ "$scan_status" != 0 ]; then
        printf 'WINE11_CANDIDATE mode=%s stage=security_scan result=fail\n' "$mode" >&2
        exit 1
    fi
    printf 'WINE11_CANDIDATE mode=%s stage=security_scan result=pass\n' "$mode"
done
for mode in runtime instrumented; do
    inventory="$work/inventory/$mode/$mode.cdx.json"
    [[ -f "$inventory" && ! -L "$inventory" && -s "$inventory" ]] || exit 1
    python3 -I - "$inventory" <<'PY'
import json
import sys
with open(sys.argv[1], encoding="utf-8") as stream:
    document = json.load(stream)
if (document.get("bomFormat") != "CycloneDX"
        or not isinstance(document.get("components"), list)
        or not document["components"]):
    sys.exit("WINE11_CANDIDATE stage=inventory result=fail")
PY
done
for mode in runtime instrumented; do
    install -m 0600 "$work/inventory/$mode/$mode.cdx.json" "artifacts/candidate-images/$mode.cdx.json"
done
bash scripts/ci/validate-candidate-custody.sh

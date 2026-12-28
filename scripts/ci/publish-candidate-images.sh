#!/usr/bin/env bash
# Publish the tested local image objects, then independently pull by registry
# digest and verify the exact config identity, signatures and SBOM attestations.
set -euo pipefail
fail() { printf 'WINE11_CANDIDATE stage=%s result=fail\n' "$1" >&2; exit 1; }
# Publication is intentionally closed while mandatory source/digest-bound
# pre-hardware receipts and independent clearance are not enforced.
# Restore this path only together with an independently reviewed admission
# verifier; no environment flag or manual dispatch may waive the hold.
fail pre_hardware_admission_required
[ "${GITHUB_ACTIONS:-}" = true ] || fail runner_required
[ "${GITHUB_EVENT_NAME:-}" = push ] || fail event_not_admitted
[ "${GITHUB_REPOSITORY:-}" = SemperSupra/WineBot ] || fail repository_not_admitted
[ "${GITHUB_REF:-}" = refs/heads/rdte/r066-installer-integrated-20261127 ] || fail branch_not_admitted
source_sha="$(git rev-parse HEAD)"
[[ "$source_sha" =~ ^[0-9a-f]{40}$ ]] || fail source_identity
[ "$source_sha" = "${GITHUB_SHA:-}" ] || fail source_event_mismatch
bash scripts/ci/validate-candidate-custody.sh || fail qualification_custody
repo=ghcr.io/sempersupra/winebot
identity="https://github.com/${GITHUB_WORKFLOW_REF}"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
runtime_digest=""
instrumented_digest=""
runtime_public_pull='"not-verified"'
instrumented_public_pull='"not-verified"'
mkdir -m 0700 "$work/anonymous-docker"
printf '{}\n' > "$work/anonymous-docker/config.json"
for mode in runtime instrumented; do
    bash scripts/ci/validate-candidate-custody.sh || fail qualification_custody
    local_image="winebot:candidate-$mode"
    tag="sha-$source_sha-$mode"
    tested_id="$(docker image inspect --format '{{.Id}}' "$local_image")"
    [[ "$tested_id" =~ ^sha256:[0-9a-f]{64}$ ]] || fail image_identity
    [ "$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$tested_id")" = "$source_sha" ] || fail source_label_mismatch
    test -s "artifacts/candidate-images/$mode.cdx.json" || fail sbom_missing
    docker tag "$tested_id" "$repo:$tag"
    docker push "$repo:$tag" >"$work/push-$mode.log" 2>&1 || fail "${mode}_push"
    digest="$(docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$repo:$tag" |
        sed -n 's|^ghcr.io/sempersupra/winebot@\(sha256:[0-9a-f]\{64\}\)$|\1|p' | head -n 1)"
    [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || fail registry_digest_missing
    docker pull "$repo@$digest" >"$work/pull-$mode.log" 2>&1 || fail registry_pull
    [ "$(docker image inspect --format '{{.Id}}' "$repo@$digest")" = "$tested_id" ] || fail pulled_identity_mismatch
    public_pull='"not-verified"'
    if env -u DOCKER_AUTH_CONFIG DOCKER_CONFIG="$work/anonymous-docker" \
        docker pull "$repo@$digest" >"$work/public-pull-$mode.log" 2>&1; then
        [ "$(docker image inspect --format '{{.Id}}' "$repo@$digest")" = "$tested_id" ] || fail public_pulled_identity_mismatch
        public_pull=true
        printf 'WINE11_CANDIDATE mode=%s stage=anonymous_pull result=pass\n' "$mode"
    else
        # Observe access without changing a package's visibility or policy.
        printf 'WINE11_CANDIDATE mode=%s stage=anonymous_pull result=not-verified\n' "$mode"
    fi
    cosign sign --yes "$repo@$digest" >"$work/sign-$mode.log" 2>&1 || fail image_signing
    cosign verify --certificate-oidc-issuer https://token.actions.githubusercontent.com \
        --certificate-identity "$identity" "$repo@$digest" >"$work/verify-$mode.log" 2>&1 || fail image_signature_verification
    cosign attest --yes --type cyclonedx --predicate "artifacts/candidate-images/$mode.cdx.json" \
        "$repo@$digest" >"$work/attest-$mode.log" 2>&1 || fail sbom_attestation
    cosign verify-attestation --type cyclonedx \
        --certificate-oidc-issuer https://token.actions.githubusercontent.com \
        --certificate-identity "$identity" "$repo@$digest" >"$work/verify-sbom-$mode.log" 2>&1 || fail sbom_verification
    if [ "$mode" = runtime ]; then
        runtime_digest="$digest"
        runtime_public_pull="$public_pull"
    else
        instrumented_digest="$digest"
        instrumented_public_pull="$public_pull"
    fi
    printf 'WINE11_CANDIDATE mode=%s stage=published digest=%s result=pass\n' "$mode" "$digest"
done
cat > artifacts/candidate-images/publication.json <<EOF
{"schema":"winebot.candidate-publication/1","source_revision":"$source_sha","repository":"$repo","runtime":"$repo@$runtime_digest","instrumented":"$repo@$instrumented_digest","public_pull_verified":{"runtime":$runtime_public_pull,"instrumented":$instrumented_public_pull},"pulled_identity_verified":true,"signatures_verified":true,"sbom_attestations_verified":true,"stable_promoted":false}
EOF
{
    printf '## Wine 11 disposable candidates\n\n'
    printf -- '- Runtime: `%s@%s`\n' "$repo" "$runtime_digest"
    printf -- '- Instrumented: `%s@%s`\n' "$repo" "$instrumented_digest"
    printf '\nBoth registry images match the local objects exercised by the GUI and recreation tests.\n'
    printf 'Candidate envelope: one operator on a Linux OCI host; WinInspect provider and physical hardware qualification remain separate.\n'
} >> "$GITHUB_STEP_SUMMARY"

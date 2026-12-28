#!/usr/bin/env bash
set -euo pipefail
source_sha="$(git rev-parse HEAD)"
if [ "${GITHUB_EVENT_NAME:-}" = push ]; then
    [ "$source_sha" = "${GITHUB_SHA:-}" ] || exit 1
elif [ "${GITHUB_EVENT_NAME:-}" = pull_request ]; then
    [ "$source_sha" = "${CANDIDATE_SOURCE_SHA:-}" ] || exit 1
else
    exit 1
fi
runtime_id="$(docker image inspect --format '{{.Id}}' winebot:candidate-runtime)"
instrumented_id="$(docker image inspect --format '{{.Id}}' winebot:candidate-instrumented)"
runtime_bytes="$(docker image inspect --format '{{.Size}}' winebot:candidate-runtime)"
instrumented_bytes="$(docker image inspect --format '{{.Size}}' winebot:candidate-instrumented)"
for mode in runtime instrumented; do
    [ "$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "winebot:candidate-$mode")" = "$source_sha" ] || exit 1
done
docker run --rm -i --network none --read-only --cap-drop ALL \
    --security-opt no-new-privileges --user "$(id -u):$(id -g)" \
    -v "$PWD/artifacts/candidate-images:/evidence:ro" \
    --entrypoint python3 "$runtime_id" - \
    "$source_sha" "$runtime_id" "$instrumented_id" "$runtime_bytes" "$instrumented_bytes" \
    "${GITHUB_RUN_ID:-}" "${GITHUB_RUN_ATTEMPT:-}" \
    < scripts/ci/validate-candidate-receipt.py

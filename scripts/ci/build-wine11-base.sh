#!/usr/bin/env bash
# Shared Wine 11 dependency for all Linux runtime CI. The qualified source
# recipe, signing key and WineHQ package version are checked in together.
set -euo pipefail
image=winebot-base:wine11-ci
docker build --file docker/base.Dockerfile --target diagnostic-system --tag "$image" .
docker run --rm --network none --read-only --cap-drop ALL --entrypoint /bin/bash "$image" -ec \
    'wine --version | grep -Eq "^wine-(1[1-9]|[2-9][0-9]|[1-9][0-9]{2})[.]"'
if [ -n "${GITHUB_ENV:-}" ]; then printf 'BASE_IMAGE=%s\n' "$image" >> "$GITHUB_ENV"; fi
printf 'WINE11_CI_BASE stage=ready\n'

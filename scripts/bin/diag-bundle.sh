#!/usr/bin/env bash
set -euo pipefail

# Resolve compatibility entrypoint symlinks before locating repository assets.
SCRIPT_PATH="${BASH_SOURCE[0]}"
for _ in {1..40}; do
  [ -L "$SCRIPT_PATH" ] || break
  SCRIPT_DIR="$(cd -P "$(dirname "$SCRIPT_PATH")" && pwd)"
  SCRIPT_PATH="$(readlink "$SCRIPT_PATH")"
  case "$SCRIPT_PATH" in /*) ;; *) SCRIPT_PATH="$SCRIPT_DIR/$SCRIPT_PATH" ;; esac
done
[ ! -L "$SCRIPT_PATH" ] || { echo "ERROR: cyclic CLI entrypoint" >&2; exit 2; }
SCRIPT_DIR="$(cd -P "$(dirname "$SCRIPT_PATH")" && pwd)"
exec python3 "${SCRIPT_DIR}/../diagnostics/diag_bundle.py" "$@"

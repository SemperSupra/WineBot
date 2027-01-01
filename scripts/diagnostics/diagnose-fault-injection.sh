#!/usr/bin/env bash
# EXECUTION: IN_CONTAINER — injects faults into running Wine processes
# Opt-in disposable interactive CI fixture only. No app broker changes.
set -euo pipefail

API_URL="${API_URL:-http://localhost:8000}"
API_TOKEN="${API_TOKEN:-}"
RECOVERY_TIMEOUT_SECONDS="${RECOVERY_TIMEOUT_SECONDS:-30}"

if [ -z "$API_TOKEN" ]; then
  for token_file in /tmp/winebot_api_token /winebot-shared/winebot_api_token; do
    if [ -f "$token_file" ]; then
      token_value="$(tr -d '[:space:]' < "$token_file" || true)"
      if [ -n "$token_value" ]; then
        API_TOKEN="$token_value"
        break
      fi
    fi
  done
fi

api_curl() {
  local headers=()
  if [ -n "$API_TOKEN" ]; then
    headers+=(-H "X-API-Key: $API_TOKEN")
  fi
  local remaining=$((deadline - SECONDS))
  (( remaining > 0 )) || return 1
  curl --connect-timeout 2 --max-time "$remaining" -fsS "${headers[@]}" "$@"
}

wait_openbox_ok() {
  while (( SECONDS < deadline )); do
    if api_curl "${API_URL}/lifecycle/status" | python3 -c '
import json,sys
status=json.load(sys.stdin).get("processes",{}).get("openbox",{})
sys.exit(0 if status.get("ok") is True and status.get("degraded") is False else 1)
' 2>/dev/null; then
      (( SECONDS < deadline )) && return 0
    fi
    sleep 1
  done
  return 1
}

if [[ "${WINEBOT_DISPOSABLE_SUPERVISOR_TEST:-}" != 1 || "${MODE:-}" != interactive ||
      "${WINEBOT_SUPERVISE_EXPLORER:-1}" != 1 || ! -f /.dockerenv ||
      "$(id -un)" != winebot || "$API_URL" != http://localhost:8000 ]]; then
  echo "[fault] disposable local supervisor fixture required" >&2
  exit 2
fi
[[ "$RECOVERY_TIMEOUT_SECONDS" =~ ^[1-9][0-9]{0,2}$ ]] || exit 2
deadline=$((SECONDS + RECOVERY_TIMEOUT_SECONDS))
wait_openbox_ok
before="$(pgrep -u "$(id -u)" -x openbox)"
[[ "$before" =~ ^[1-9][0-9]+$ && "$(cat "/proc/$before/comm")" == openbox ]] || exit 1
echo "[fault] requesting termination of the fixture window manager"
(( SECONDS + 2 < deadline )) || exit 1
kill -TERM "$before"
while (( SECONDS < deadline )); do
  after="$(pgrep -u "$(id -u)" -x openbox || true)"
  if [[ ! -d "/proc/$before" && "$after" =~ ^[1-9][0-9]+$ && "$after" != "$before" ]]; then
    echo "[fault] original process exited and replacement observed"
    (( SECONDS + 2 < deadline )) || exit 1
    sleep 2
    wait_openbox_ok
    [[ "$(pgrep -u "$(id -u)" -x openbox)" == "$after" ]] || exit 1
    (( SECONDS < deadline )) || exit 1
    echo "[fault] PASS: supervisor replaced Openbox and lifecycle reports it running"
    exit 0
  fi
  sleep 1
done
echo "[fault] FAIL: supervisor replacement not observed" >&2
exit 1

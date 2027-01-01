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
  curl -fsS "${headers[@]}" "$@"
}

wait_openbox_ok() {
  local deadline
  deadline=$(( $(date +%s) + RECOVERY_TIMEOUT_SECONDS ))
  while [ "$(date +%s)" -lt "$deadline" ]; do
    if api_curl "${API_URL}/lifecycle/status" | python3 -c 'import sys,json; d=json.load(sys.stdin); print("1" if d.get("processes",{}).get("openbox",{}).get("ok") else "0")' | grep -q "^1$"; then
      return 0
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
wait_openbox_ok
before="$(pgrep -u "$(id -u)" -x openbox)"
[[ "$before" =~ ^[1-9][0-9]+$ && "$(cat "/proc/$before/comm")" == openbox ]] || exit 1
echo "[fault] requesting termination of the fixture window manager"
kill -TERM "$before"
deadline=$((SECONDS + RECOVERY_TIMEOUT_SECONDS))
while (( SECONDS < deadline )); do
  after="$(pgrep -u "$(id -u)" -x openbox || true)"
  if [[ ! -d "/proc/$before" && "$after" =~ ^[1-9][0-9]+$ && "$after" != "$before" ]]; then
    echo "[fault] original process exited and replacement observed"
    wait_openbox_ok
    sleep 2
    [[ "$(pgrep -u "$(id -u)" -x openbox)" == "$after" ]] || exit 1
    echo "[fault] PASS: supervisor replaced Openbox and lifecycle reports it running"
    exit 0
  fi
  sleep 1
done
echo "[fault] FAIL: supervisor replacement not observed" >&2
exit 1

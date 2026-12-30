#!/usr/bin/env bash
# EXECUTION: IN_CONTAINER — injects faults into running Wine processes
# STATUS: LEGACY — manually invoked for resilience testing; not part of CI pipeline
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

# A healthy response alone cannot establish that the original process exited.
wait_openbox_ok
before="$(pgrep -x openbox)"
[[ "$before" =~ ^[0-9]+$ ]] || exit 1
echo "[fault] injecting openbox termination..."
api_curl -X POST "${API_URL}/apps/run" \
  -H "Content-Type: application/json" \
  -d '{"path":"pkill","args":"-f openbox","detach":false}' >/dev/null
for _ in {1..20}; do
  [ -d "/proc/$before" ] || break
  sleep 0.25
done
if [ -d "/proc/$before" ]; then
  echo "[fault] FAIL: original process still present" >&2
  exit 1
fi
echo "[fault] original process exited"

echo "[fault] requesting openbox restart..."
api_curl -X POST "${API_URL}/openbox/restart" >/dev/null

echo "[fault] verifying recovery..."
if ! wait_openbox_ok; then
  echo "[fault] FAIL: openbox did not recover within ${RECOVERY_TIMEOUT_SECONDS}s" >&2
  exit 1
fi

after="$(pgrep -x openbox)"
[[ "$after" =~ ^[0-9]+$ && "$after" != "$before" ]] || exit 1
echo "[fault] PASS: openbox recovery validated"

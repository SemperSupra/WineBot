#!/usr/bin/env bash
# EXECUTION: IN_CONTAINER — long-running trace stress test; requires Wine+X11+trace layers
# Also called by the nightly resource bounds wrapper.
set -euo pipefail

API_URL="${API_URL:-http://localhost:8000}"
API_TOKEN="${API_TOKEN:-}"
DURATION_SECONDS="${DURATION_SECONDS:-600}"
INTERVAL_SECONDS="${INTERVAL_SECONDS:-15}"
MAX_LOG_MB="${MAX_LOG_MB:-512}"
MAX_SESSION_MB="${MAX_SESSION_MB:-4096}"
MAX_PID1_RSS_MB="${MAX_PID1_RSS_MB:-2048}"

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

api_get() {
  local path="$1"
  if [ -n "$API_TOKEN" ]; then
    curl --connect-timeout 2 --max-time 5 -fsS -H "X-API-Key: $API_TOKEN" "${API_URL}${path}"
  else
    curl --connect-timeout 2 --max-time 5 -fsS "${API_URL}${path}"
  fi
}

to_bytes() {
  local mb="$1"
  echo $((mb * 1024 * 1024))
}

echo "[soak] starting trace/recording soak checks"
for value in "$DURATION_SECONDS" "$INTERVAL_SECONDS" "$MAX_LOG_MB" "$MAX_SESSION_MB" "$MAX_PID1_RSS_MB"; do
  [[ "$value" =~ ^[1-9][0-9]{0,8}$ ]] || { echo "[soak] FAIL: invalid bounds" >&2; exit 1; }
done
samples=0
echo "[soak] duration=${DURATION_SECONDS}s interval=${INTERVAL_SECONDS}s"
echo "[soak] thresholds: logs<=${MAX_LOG_MB}MB session<=${MAX_SESSION_MB}MB pid1_rss<=${MAX_PID1_RSS_MB}MB"

started_at=$SECONDS
session_pin=""
expected=$(((DURATION_SECONDS + INTERVAL_SECONDS - 1) / INTERVAL_SECONDS))
deadline=$((started_at + DURATION_SECONDS))
max_log_bytes="$(to_bytes "$MAX_LOG_MB")"
max_session_bytes="$(to_bytes "$MAX_SESSION_MB")"
max_pid1_rss_kb=$((MAX_PID1_RSS_MB * 1024))

while (( SECONDS < deadline )); do
  api_get "/health" >/dev/null
  api_get "/health/system" >/dev/null
  recording_json="$(api_get "/health/recording")"
  session_dir="$(python3 -c '
import json,sys
data=json.load(sys.stdin)
path=data.get("session_dir")
if not (type(path) is str and path.startswith("/") and path != "/" and
        path.isprintable() and data.get("session_dir_exists") is True
        and data.get("enabled") is True and data.get("recorder_running") is True
        and data.get("state") == "recording"):
    sys.exit(1)
print(path)' <<<"$recording_json" 2>/dev/null)" || {
    reason="$(python3 -c '
import json,sys
data=json.load(sys.stdin)
state=data.get("state")
print(state if state in ("idle","paused","disabled","stalled","stopping") else "invalid")
' <<<"$recording_json" 2>/dev/null || echo invalid)"
    echo "[soak] FAIL: missing recording evidence reason=$reason" >&2
    exit 1
  }
  identity="$(stat -Lc '%d:%i' -- "$session_dir" 2>/dev/null)" || exit 1
  if [[ -z "$session_pin" ]]; then session_pin="$identity:$session_dir"; fi
  [[ "$session_pin" == "$identity:$session_dir" ]] || {
    echo "[soak] FAIL: session changed" >&2
    exit 1
  }
  if [ -d "$session_dir/logs" ]; then
    log_bytes="$(du -sb -- "$session_dir/logs" 2>/dev/null | awk '{print $1}')"
    session_bytes="$(du -sb -- "$session_dir" 2>/dev/null | awk '{print $1}')"
    [[ "$log_bytes" =~ ^[0-9]+$ && "$session_bytes" =~ ^[0-9]+$ ]] || exit 1
    if [ "$log_bytes" -gt "$max_log_bytes" ]; then
      echo "[soak] FAIL: log size ${log_bytes} exceeds ${max_log_bytes}" >&2
      exit 1
    fi
    if [ "$session_bytes" -gt "$max_session_bytes" ]; then
      echo "[soak] FAIL: session size ${session_bytes} exceeds ${max_session_bytes}" >&2
      exit 1
    fi
  else
    echo "[soak] FAIL: session logs missing" >&2
    exit 1
  fi

  pid1_rss_kb="$(awk '/VmRSS:/ {print $2}' /proc/1/status 2>/dev/null)"
  [[ "$pid1_rss_kb" =~ ^[1-9][0-9]*$ ]] || { echo "[soak] FAIL: RSS missing" >&2; exit 1; }
  if [ "${pid1_rss_kb:-0}" -gt "$max_pid1_rss_kb" ]; then
    echo "[soak] FAIL: pid1 VmRSS ${pid1_rss_kb}kB exceeds ${max_pid1_rss_kb}kB" >&2
    exit 1
  fi

  cgroup_bytes=unavailable
  if [[ -r /sys/fs/cgroup/memory.current ]]; then
    read -r cgroup_bytes < /sys/fs/cgroup/memory.current
    [[ "$cgroup_bytes" =~ ^[0-9]+$ ]] || exit 1
  fi
  now=$SECONDS
  elapsed=$((now - started_at))
  samples=$((samples + 1))
  echo "[soak] ok elapsed=${elapsed}s sample=$samples log_bytes=$log_bytes session_bytes=$session_bytes pid1_rss_kb=${pid1_rss_kb:-0} cgroup_bytes=$cgroup_bytes"
  next=$((started_at + samples * INTERVAL_SECONDS))
  (( next <= deadline )) || next=$deadline
  delay=$((next - SECONDS))
  if (( delay < 0 )); then
    echo "[soak] FAIL: missed sampling deadline" >&2
    exit 1
  fi
  sleep "$delay"
done

[ "$samples" -eq "$expected" ] || exit 1
echo "[soak] PASS: no threshold violations detected"

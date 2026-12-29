#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/smoke-test.sh [options]

Run a basic smoke test against the WineBot services.

Options:
  --include-interactive  Also verify VNC/noVNC services.
  --include-debug        Run a winedbg smoke check.
  --include-lint         Run containerized linting (ruff, mypy).
  --include-tests        Run containerized unit and E2E tests.
  --phase NAME           Run a specific diagnostic phase (health, smoke, cv, trace, recording).
  --skip-base-checks     Skip base desktop/prefix/screenshot checks (for phased CI runs).
  --full                 Run all internal diagnostic phases (including lint/tests).
  --no-build             Skip building the image.
  --cleanup              Stop services started by this script.
  -h, --help             Show this help.
EOF
}

include_interactive="0"
include_debug="0"
include_lint="0"
include_tests="0"
phase=""
full="0"
build="1"
cleanup="0"
skip_base_checks="0"

while [ $# -gt 0 ]; do
  case "$1" in
    --include-interactive)
      include_interactive="1"
      ;;
    --include-debug)
      include_debug="1"
      ;;
    --include-lint)
      include_lint="1"
      ;;
    --include-tests)
      include_tests="1"
      ;;
    --phase)
      phase="$2"
      shift
      ;;
    --skip-base-checks)
      skip_base_checks="1"
      ;;
    --full)
      full="1"
      ;;
    --no-build)
      build="0"
      ;;
    --cleanup)
      cleanup="1"
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage
      exit 1
      ;;
  esac
  shift
done

# Find repo root by looking for VERSION file
find_root() {
  local dir
  dir="$(cd "$(dirname "${BASH_SOURCE[0]}")"; pwd)"
  while [ "$dir" != "/" ]; do
    if [ -f "$dir/VERSION" ]; then
      echo "$dir"
      return 0
    fi
    dir="$(dirname "$dir")"
  done
  return 1
}

repo_root="$(find_root)" || {
  echo "ERROR: Could not find repo root (VERSION file missing)" >&2
  exit 1
}
compose_file="$repo_root/compose/docker-compose.yml"
export BUILD_INTENT="${BUILD_INTENT:-rel}"
if [ "$BUILD_INTENT" = "test" ]; then
    export WINEBOT_IMAGE_VERSION="${WINEBOT_IMAGE_VERSION:-verify-test-final}"
fi

# Stabilize auth across headless/interactive/test-runner during a smoke run.
# Reuse previously generated local token when available.
if [ -z "${API_TOKEN:-}" ] && [ -f /tmp/winebot_api_token ]; then
  API_TOKEN="$(tr -d '[:space:]' < /tmp/winebot_api_token)"
  export API_TOKEN
  echo "Using cached API_TOKEN from /tmp/winebot_api_token."
fi
if [ -z "${API_TOKEN:-}" ]; then
  API_TOKEN="$(python3 - <<'PY'
import secrets
import string
alphabet = string.ascii_letters + string.digits
print(''.join(secrets.choice(alphabet) for _ in range(24)))
PY
)"
  export API_TOKEN
  printf '%s\n' "$API_TOKEN" > /tmp/winebot_api_token
  echo "Using generated API_TOKEN for this smoke-test run."
fi

if docker compose version >/dev/null 2>&1; then
  compose_cmd=(docker compose)
elif command -v docker-compose >/dev/null 2>&1; then
  compose_cmd=(docker-compose)
else
  echo "Docker Compose not found." >&2
  exit 1
fi

log() {
  printf '%s\n' "$*"
}

fail() {
  echo "ERROR: $*" >&2
  exit 1
}

service_running() {
  local profile="$1"
  local service="$2"
  set +e
  "${compose_cmd[@]}" -f "$compose_file" --profile "$profile" exec -T --user winebot "$service" true >/dev/null 2>&1
  rc=$?
  set -e
  [ "$rc" -eq 0 ]
}

compose_up() {
  local profile="$1"
  local service="$2"
  # Docker Compose v1 sometimes fails with ContainerConfig errors if stale containers exist.
  # Proactively clear any leftovers before starting.
  "${compose_cmd[@]}" -f "$compose_file" down --volumes --remove-orphans >/dev/null 2>&1 || true
  local args=("${compose_cmd[@]}" -f "$compose_file" --profile "$profile" up -d --force-recreate)
  if [ "$build" = "1" ]; then
    args+=(--build)
  fi
  args+=("$service")
  "${args[@]}"
}

compose_recreate_service() {
  local profile="$1"
  local service="$2"
  local args=("${compose_cmd[@]}" -f "$compose_file" --profile "$profile" up -d --force-recreate)
  if [ "$build" = "1" ]; then
    args+=(--build)
  fi
  args+=("$service")
  "${args[@]}"
}

compose_exec() {
  local profile="$1"
  local service="$2"
  local cmd="$3"
  "${compose_cmd[@]}" -f "$compose_file" --profile "$profile" exec -T -e DISPLAY=:99 --user winebot "$service" bash -lc "$cmd"
}

wait_for_windows() {
  local profile="$1"
  local service="$2"
  local attempts="${WINEBOT_WAIT_FOR_WINDOWS_ATTEMPTS:-360}"
  local delay_s="${WINEBOT_WAIT_FOR_WINDOWS_DELAY_S:-1}"
  local attempt
  log "Waiting for windows on DISPLAY=:99 for $service..."
  for attempt in $(seq 1 "$attempts"); do
    set +e
    # Use -e to pass DISPLAY environment variable correctly to docker compose exec
    windows="$("${compose_cmd[@]}" -f "$compose_file" --profile "$profile" exec -T -e DISPLAY=:99 --user winebot "$service" xdotool search --name '.*' 2>/dev/null)"
    rc=$?
    set -e
    if [ "$rc" -eq 0 ] && [ -n "${windows:-}" ]; then
      log "Detected windows after ${attempt} attempts."
      return 0
    fi
    if [ $((attempt % 30)) -eq 0 ]; then
      log "Still waiting for windows on DISPLAY=:99 for $service (attempt ${attempt}/${attempts}, rc=${rc})..."
    fi
    sleep "$delay_s"
  done
  log "Timed out waiting for windows on DISPLAY=:99 for $service; showing recent service logs."
  "${compose_cmd[@]}" -f "$compose_file" --profile "$profile" logs --tail 200 "$service" || true
  fail "No windows detected on DISPLAY=:99 for $service after ${attempts} attempts"
}

wait_for_api_ready() {
  local profile="$1"
  local service="$2"
  local attempts="${WINEBOT_WAIT_FOR_API_ATTEMPTS:-120}"
  local delay_s="${WINEBOT_WAIT_FOR_API_DELAY_S:-1}"
  local attempt
  log "Waiting for API readiness on $service..."
  for attempt in $(seq 1 "$attempts"); do
    set +e
    "${compose_cmd[@]}" -f "$compose_file" --profile "$profile" exec -T --user winebot "$service" bash -lc '
      set -euo pipefail
      TOKEN="$(tr -d "[:space:]" < /tmp/winebot_api_token 2>/dev/null || true)"
      if [ -n "${TOKEN:-}" ]; then
        curl -fsS -H "X-API-Key: ${TOKEN}" http://127.0.0.1:8000/health >/dev/null
      else
        curl -fsS http://127.0.0.1:8000/health >/dev/null
      fi
    ' >/dev/null 2>&1
    rc=$?
    set -e
    if [ "$rc" -eq 0 ]; then
      log "API ready after ${attempt} attempts."
      return 0
    fi
    if [ $((attempt % 20)) -eq 0 ]; then
      log "Still waiting for API readiness on $service (attempt ${attempt}/${attempts})..."
    fi
    sleep "$delay_s"
  done
  log "Timed out waiting for API readiness on $service; showing recent service logs."
  "${compose_cmd[@]}" -f "$compose_file" --profile "$profile" logs --tail 200 "$service" || true
  fail "API did not become ready on $service after ${attempts} attempts"
}

started_headless="0"
started_interactive="0"
debug_proxy_container=""

cleanup_services() {
  if [ -n "$debug_proxy_container" ]; then
    docker rm -f "$debug_proxy_container" >/dev/null 2>&1 || true
    debug_proxy_container=""
  fi
  if [ "$cleanup" = "1" ]; then
    log "Stopping services started by smoke test..."
    if [ "$started_interactive" = "1" ]; then
      "${compose_cmd[@]}" -f "$compose_file" --profile interactive stop winebot-interactive
    fi
    if [ "$started_headless" = "1" ]; then
      "${compose_cmd[@]}" -f "$compose_file" --profile headless stop winebot
    fi
  fi
}

if [ "$cleanup" = "1" ]; then
  trap cleanup_services EXIT
fi

# If interactive service is already running, prefer its configured API token
# to avoid auth mismatches during E2E.
if service_running interactive winebot-interactive; then
  running_token="$(compose_exec interactive winebot-interactive "printf '%s' \"\${API_TOKEN:-}\"" 2>/dev/null || true)"
  running_token="$(printf '%s' "${running_token:-}" | tr -d '[:space:]')"
  if [ -z "$running_token" ]; then
    running_token="$(compose_exec interactive winebot-interactive "tr -d '[:space:]' < /tmp/winebot_api_token 2>/dev/null || true" 2>/dev/null || true)"
    running_token="$(printf '%s' "${running_token:-}" | tr -d '[:space:]')"
  fi
  if [ -n "$running_token" ] && [ "${API_TOKEN:-}" != "$running_token" ]; then
    API_TOKEN="$running_token"
    export API_TOKEN
    printf '%s\n' "$API_TOKEN" > /tmp/winebot_api_token
    log "Using API_TOKEN from running interactive service."
  fi
fi

if service_running headless winebot; then
  log "Headless service already running."
else
  log "Starting headless service..."
  compose_up headless winebot
  started_headless="1"
fi

log "Waiting for headless service health..."
attempts=120
while [ $attempts -gt 0 ]; do
  container_id=$("${compose_cmd[@]}" -f "$compose_file" --profile headless ps -q winebot || true)
  if [ -n "$container_id" ]; then
    status=$(docker inspect --format='{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$container_id" 2>/dev/null || echo "starting")
    if [ "$status" = "healthy" ]; then
      log "Headless service is healthy."
      break
    fi
    log "Current status: $status"
  fi
  attempts=$((attempts - 1))
  if [ $attempts -eq 0 ]; then
    log "Headless service timed out. Dumping container logs:"
    "${compose_cmd[@]}" -f "$compose_file" --profile headless logs winebot || true
    fail "Headless service timed out waiting for health"
  fi
  sleep 2
done

if [ "$skip_base_checks" != "1" ]; then
  log "Waiting for headless desktop..."
  wait_for_windows headless winebot

  log "Checking Xvfb and openbox..."
  if ! compose_exec headless winebot "pgrep -x Xvfb >/dev/null"; then
    fail "Xvfb process not found"
  fi
  # Exact process-name matching cannot match the shell running this probe.
  if ! compose_exec headless winebot "pgrep -x openbox >/dev/null"; then
    fail "openbox process not found"
  fi
  if ! compose_exec headless winebot "pgrep -x tint2 >/dev/null"; then
    fail "tint2 process not found"
  fi

  log "Validating Openbox menu commands..."
  compose_exec headless winebot "/scripts/internal/openbox-menu-test.sh --run-x11 --run-wine"

  log "Checking window list..."
  window_list="$(compose_exec headless winebot "/automation/bin/x11.sh list-windows")"
  window_count="$(echo "$window_list" | grep -c -v "^$")"
  window_count="$(echo "$window_count" | tr -d ' ')"
  log "Found $window_count window(s):"
  log "$window_list"
  if [ "${window_count:-0}" -lt 1 ]; then
    fail "Expected at least one window, found ${window_count:-0}"
  fi

  log "Capturing screenshot..."
  screenshot_path="$(compose_exec headless winebot "/automation/bin/screenshot.sh" | tail -n 1 | tr -d '\r')"
  compose_exec headless winebot "test -s '$screenshot_path'"

  log "Validating prefix persistence..."
  marker="/wineprefix/drive_c/winebot_smoke_$(date +%s).txt"
  compose_exec headless winebot "echo 'winebot smoke' > '$marker'"
  "${compose_cmd[@]}" -f "$compose_file" --profile headless run --rm --user winebot --entrypoint bash winebot -lc "test -f '$marker'"
  compose_exec headless winebot "rm -f '$marker'"

  if [ "$full" = "1" ]; then
    log "Running Notepad automation..."
    notepad_output="/tmp/winebot_smoke_test_$(date +%s).txt"
    compose_exec headless winebot "pkill -f '[n]otepad.exe' >/dev/null 2>&1 || true"
    compose_exec headless winebot "python3 automation/notepad_create_and_verify.py --text 'WineBot smoke test' --output '$notepad_output' --launch --timeout 120 --save-timeout 60 --retry-interval 2 --delay 100"
  fi
else
  log "Skipping base checks by request (--skip-base-checks)."
fi

if [ "$include_debug" = "1" ]; then
  log "Running winedbg smoke check..."
  winedbg_env=(ENABLE_WINEDBG=1 WINEDBG_MODE=default "WINEDBG_COMMAND=info proc" APP_EXE=cmd.exe "APP_ARGS=/c exit")
  env "${winedbg_env[@]}" "${compose_cmd[@]}" -f "$compose_file" --profile headless run --rm winebot
fi

if [ "$include_lint" = "1" ] || [ "$full" = "1" ]; then
  log "Running containerized linting..."
  "${compose_cmd[@]}" -f "$compose_file" --profile lint run --rm lint-runner
fi

if [ "$include_tests" = "1" ] || [ "$full" = "1" ]; then
  log "Running containerized unit and E2E tests..."
  # Ensure a clean interactive baseline for deterministic E2E behavior.
  interactive_was_running="0"
  if service_running interactive winebot-interactive; then
    interactive_was_running="1"
    log "Recreating interactive service for clean E2E baseline..."
  else
    log "Starting interactive service for E2E..."
  fi
  compose_recreate_service interactive winebot-interactive
  if [ "$interactive_was_running" = "0" ]; then
    started_interactive="1"
  fi
  wait_for_api_ready interactive winebot-interactive
  wait_for_windows interactive winebot-interactive
  # Sync API token from the active interactive container (entrypoint may generate one).
  interactive_token="$(compose_exec interactive winebot-interactive "tr -d '[:space:]' < /tmp/winebot_api_token 2>/dev/null || printf '%s' \"\${API_TOKEN:-}\"" 2>/dev/null || true)"
  interactive_token="$(printf '%s' "${interactive_token:-}" | tr -d '[:space:]')"
  if [ -n "$interactive_token" ]; then
    API_TOKEN="$interactive_token"
    export API_TOKEN
    printf '%s\n' "$API_TOKEN" > /tmp/winebot_api_token
    log "Synced API_TOKEN from active interactive service."
  fi
  # Run unit/integration tests without forcing API_TOKEN into process env.
  "${compose_cmd[@]}" -f "$compose_file" --profile test --profile interactive run --rm --no-deps test-runner bash -lc "/work/scripts/ci/test.sh"
  # Run E2E with explicit API token so browser/API auth is deterministic.
  if [ -n "${API_TOKEN:-}" ]; then
    "${compose_cmd[@]}" -f "$compose_file" --profile test --profile interactive run --rm --no-deps -e "API_TOKEN=$API_TOKEN" test-runner bash -lc "pytest -v -s /work/tests/e2e"
  else
    "${compose_cmd[@]}" -f "$compose_file" --profile test --profile interactive run --rm --no-deps test-runner bash -lc "pytest -v -s /work/tests/e2e"
  fi
fi

if [ "$full" = "1" ] || [ -n "$phase" ]; then
  target_phase="${phase:-all}"
  log "Running internal diagnostics (Phase: $target_phase)..."
  # Auto-discover token if generated
  token_logic='if [ -z "${API_TOKEN:-}" ] && [ -f /tmp/winebot_api_token ]; then export API_TOKEN=$(cat /tmp/winebot_api_token | tr -d "[:space:]"); fi'
  if ! compose_exec headless winebot "${token_logic} && /scripts/diagnostics/diagnose-master.sh $target_phase"; then
      log "Internal diagnostics failed. Showing container logs:"
      "${compose_cmd[@]}" -f "$compose_file" --profile headless logs winebot
      exit 1
  fi
fi

if [ "$include_interactive" = "1" ]; then
  if service_running interactive winebot-interactive; then
    log "Interactive service already running."
  else
    log "Starting interactive service..."
    compose_up interactive winebot-interactive
    started_interactive="1"
  fi

  log "Waiting for interactive desktop..."
  wait_for_windows interactive winebot-interactive

  log "Checking VNC/noVNC processes..."
  compose_exec interactive winebot-interactive "pgrep -x x11vnc >/dev/null"
  compose_exec interactive winebot-interactive "pgrep -f novnc_proxy >/dev/null || pgrep -f websockify >/dev/null"

  log "Checking VNC/noVNC ports..."
  compose_exec interactive winebot-interactive "python3 - <<'PY'
import socket
for port in (5900, 6080):
    sock = socket.socket()
    sock.settimeout(1)
    try:
        sock.connect(('127.0.0.1', port))
    except OSError as exc:
        raise SystemExit(f'Port {port} not accepting connections: {exc}') from exc
    finally:
        sock.close()
PY"
fi

log "Smoke test complete."

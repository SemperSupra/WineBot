#!/usr/bin/env bash
# Run from a reviewed repository root. No live service or fault required.
set -euo pipefail
tmp="$(mktemp -d)"
trap 'rm -rf -- "$tmp"' EXIT
export PATH="$tmp:$PATH" API_TOKEN=fixture DURATION_SECONDS=4 INTERVAL_SECONDS=2
export FIXTURE_ROOT="$tmp"
mkdir -p "$tmp/one/logs" "$tmp/two/logs"
cat > "$tmp/curl" <<'STUB'
#!/usr/bin/env bash
set -eu
[[ "$*" == *--max-time* ]] || exit 2
if [[ "${!#}" == */health/recording ]]; then
  root="$FIXTURE_ROOT/one"
  if [[ "$SWITCH" == yes && -e "$FIXTURE_ROOT/seen" ]]; then root="$FIXTURE_ROOT/two"; fi
  if [[ "$SWITCH" == replaced && -e "$FIXTURE_ROOT/seen" ]]; then
    mv "$root" "$FIXTURE_ROOT/old"
    mkdir -p "$root/logs"
  fi
  if [[ "$SWITCH" == late ]]; then sleep 4; fi
  touch "$FIXTURE_ROOT/seen"
  printf '{"enabled":true,"recorder_running":true,"session_dir_exists":true,"session_dir":"%s","state":"%s"}\n' "$root" "$STATE"
fi
STUB
chmod +x "$tmp/curl"
trial() {
  rm -f "$tmp/seen"
  STATE=$1 SWITCH=$2 bash scripts/diagnostics/diagnose-trace-soak.sh >"$tmp/out" 2>&1
}
trial recording no
grep -q 'sample=2 ' "$tmp/out"
grep -q 'PASS:' "$tmp/out"
for state in stalled stopping paused idle disabled unknown ""; do
  if trial "$state" no; then exit 1; fi
  grep -q 'missing recording evidence' "$tmp/out"
done
if trial recording yes; then exit 1; fi
grep -q 'session changed' "$tmp/out"
if trial recording replaced; then exit 1; fi
grep -q 'session changed' "$tmp/out"
if trial recording late; then exit 1; fi
grep -q 'missed sampling deadline' "$tmp/out"
if grep -Fq "$tmp" "$tmp/out"; then exit 1; fi
echo 'PASS: recording, seven refused states, session change, replacement and missed deadline'

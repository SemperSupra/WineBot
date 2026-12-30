#!/usr/bin/env bash
# Convert one Linux path for Wine input tracing, retrying transient Wine startup.
# No fallback path and no sensitive Wine stderr are admitted to caller logs.
set -euo pipefail
if [ "$#" -ne 1 ] || [ -z "$1" ]; then
  exit 2
fi
# Preserve fast retries and allow one slow cold start. At most 75s per
# translation including TERM grace and retry sleeps, within the 240s probe.
limits=(8 8 16 32)
for attempt in 1 2 3 4; do
  if translated="$(timeout -k 2s "${limits[attempt-1]}s" winepath -w "$1" 2>/dev/null)"; then
    if [ -n "$translated" ] &&
        [[ "$translated" != *$'\n'* ]] &&
        [[ "$translated" != *$'\r'* ]]; then
      printf '%s\n' "$translated"
      exit 0
    fi
    reason=invalid_output
  else
    case $? in
      124|137) reason=timeout_or_killed ;;
      126|127) reason=unavailable ;;
      *) reason=command_failed ;;
    esac
  fi
  if [ "$attempt" -lt 4 ]; then sleep 1; fi
done
printf 'WINEBOT_WINEPATH_ERROR reason=%s\n' "$reason" >&2
exit 1

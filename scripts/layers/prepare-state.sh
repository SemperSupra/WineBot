#!/bin/sh
# Run once per deployment before a non-root WineBot runtime starts.
# Only adjust top-level volume ownership: never traverse, wipe, or migrate
# user files. This is a disposable, network-off bootstrap process.
set -eu
fail() {
  printf 'STATE_LAYER_DIAGNOSTIC stage=%s\n' "$1" >&2
  exit 1
}
[ "$(id -u)" = 0 ] || fail invalid_identity
inspect_dir() {
  [ -d "$1" ] && [ ! -L "$1" ] || fail mount_unavailable
  owner="$(stat -c '%u:%g' "$1" 2>/dev/null)" || fail mount_unavailable
  case "$owner" in
    1000:1000)
      mode="$(stat -c '%A' "$1" 2>/dev/null)" || fail mount_unavailable
      case "$mode" in
        drwx*) ;;
        *) fail permissions_failed ;;
      esac
      ;;
    0:0) ;;
    *) fail unexpected_ownership ;;
  esac
}
# Complete read-only preflight before changing any volume metadata.
for dir in /state/prefix /state/home /state/config /state/userdata /state/artifacts /state/shared; do
  inspect_dir "$dir"
done
# Recheck each target before applying its bounded change. This is not a
# transaction or a substitute for protected generation-bound authority.
for dir in /state/prefix /state/home /state/config /state/userdata /state/artifacts /state/shared; do
  inspect_dir "$dir"
  if [ "$owner" = 0:0 ]; then
    chmod u+rwx "$dir" >/dev/null 2>&1 || fail permissions_failed
    chown 1000:1000 "$dir" >/dev/null 2>&1 || fail ownership_failed
  fi
done
echo 'STATE_LAYER_DIAGNOSTIC stage=ready'

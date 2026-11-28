#!/usr/bin/env bash
# Runtime and instrumentation are independent of headless/interactive display.
# Source after configuration, before any recorder, observer or Wine process.
export WINEBOT_RUNTIME_MODE
: "${WINEBOT_RUNTIME_MODE:?entrypoint must admit runtime mode}"
case "$WINEBOT_RUNTIME_MODE" in
  runtime)
    for flag in WINEBOT_RECORD WINEBOT_INPUT_TRACE WINEBOT_INPUT_TRACE_WINDOWS WINEBOT_INPUT_TRACE_NETWORK ENABLE_WINEDBG; do
      value="${!flag:-0}"
      case "${value,,}" in
        ''|0|false|no|off) export "$flag=0" ;;
        *) echo 'RUNTIME_MODE_DIAGNOSTIC stage=capture_requires_instrumented' >&2; exit 2 ;;
      esac
    done
    case "${WINEDEBUG:--all}" in
      ''|-all) export WINEDEBUG=-all ;;
      *) echo 'RUNTIME_MODE_DIAGNOSTIC stage=debug_requires_instrumented' >&2; exit 2 ;;
    esac
    export WINEBOT_WININSPECT_ENABLED=0
    ;;
  instrumented) ;;
  *) echo 'RUNTIME_MODE_DIAGNOSTIC stage=invalid_mode' >&2; exit 2 ;;
esac

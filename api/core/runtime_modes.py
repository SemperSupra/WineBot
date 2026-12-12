"""Runtime variants describe installed effects; they do not grant control."""

import os
import re
import shutil
from typing import Any

RUNTIME_MODES = frozenset({"runtime", "instrumented"})
RUNTIME_CONTRACT = "winebot.runtime/1"


def mode() -> str:
    value = os.getenv("WINEBOT_RUNTIME_MODE", "runtime").strip().lower()
    if value not in RUNTIME_MODES:
        raise ValueError("WINEBOT_RUNTIME_MODE must be runtime or instrumented")
    return value


def instrumented() -> bool:
    return mode() == "instrumented"


def validation_errors() -> list[str]:
    try:
        selected = mode()
    except ValueError as exc:
        return [str(exc)]
    errors = []
    if selected == "runtime":
        for name in ("WINEBOT_RECORD", "WINEBOT_INPUT_TRACE", "WINEBOT_INPUT_TRACE_WINDOWS",
                     "WINEBOT_INPUT_TRACE_NETWORK", "ENABLE_WINEDBG"):
            if os.getenv(name, "").strip().lower() not in {"", "0", "false", "no", "off"}:
                errors.append(f"{name} requires WINEBOT_RUNTIME_MODE=instrumented")
        if os.getenv("WINEDEBUG", "").strip() not in {"", "-all"}:
            errors.append("Wine debug capture requires WINEBOT_RUNTIME_MODE=instrumented")
    return errors


def requires_instrumentation(path: str, method: str) -> bool:
    """Keep ordinary input available; only extra capture start needs this mode.

    Stop and status remain available for recovery. WinInspect additionally
    enforces the mode in its adapter, before any process or socket operation.
    """
    if method != "POST":
        return False
    return path in {"/recording/start", "/recording/resume"} or (
        path.startswith("/input/trace/") and path.endswith("/start")
    )


def required_tools() -> list[str]:
    tools = ["wine", "wineserver", "xdotool", "xdpyinfo", "Xvfb"]
    if instrumented():
        tools += ["winedbg", "gdb", "ffmpeg"]
    return tools


def describe(provider: dict[str, Any]) -> dict[str, Any]:
    """Passive discovery: installed/configured is distinct from live proof.

    This WineBot contract may be consumed by a CRE adapter. It is not the
    closed cre.products/1 schema or a claim of an attached full-stack session.
    """
    selected = mode()
    revision = os.getenv("WINEBOT_SOURCE_REVISION", "unknown")
    if not re.fullmatch(r"[a-fA-F0-9]{40}", revision):
        revision = "unknown"
    channel = os.getenv("WINEBOT_RELEASE_CHANNEL", "unknown")
    if channel not in {"candidate", "release", "development"}:
        channel = "unknown"
    instrumentation = "enabled-not-observed" if selected == "instrumented" else "disabled"
    return {
        "contract": RUNTIME_CONTRACT,
        "mode": selected,
        "display_mode": os.getenv("MODE", "headless"),
        "source_revision": revision,
        "release_channel": channel,
        "provenance": "build-declared; verify OCI digest separately",
        "wininspect": provider,
        "sensors": {
            "x11_window_inventory": "installed" if shutil.which("xdotool") else "not-installed",
            "wininspect": provider["state"],
            "window_events": "delivery-unverified" if provider["wire_compatible"] else provider["state"],
            "input_trace": instrumentation,
            "recording": instrumentation,
            "syscalls": "tool-installed-not-connected" if selected == "instrumented" and shutil.which("strace") else "not-connected",
            "guest_kernel": "not-connected",
            "hypervisor": "not-connected",
            "physical_hardware": "not-connected",
        },
        "actuators": {
            "ordinary_input": "existing-input-broker",
            "wininspect_input": "broker-and-compatible-provider-required" if selected == "instrumented" else "disabled",
            "debugger_step": "not-connected",
            "memory_write": "not-exposed",
            "checkpoint_restore": "not-connected",
        },
        "observation_api": {
            "capabilities": "/observation/capabilities",
            "open": "/observation/open",
            "poll": "/observation/poll",
            "requires": ["instrumented-mode", "configured-api-token", "active-session", "compatible-provider"],
            "coverage": "window-lifecycle-subset",
        },
        "authority": "Mode selection grants no input lease or additional OS permissions.",
        "qualification": "Capabilities require live qualification in the selected deployment.",
    }

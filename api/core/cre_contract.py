"""Read-only, bounded WineBot sensors/actuators/protectors projection for CRE.

This is not CRE's closed cre.products/1 schema or a second control plane.
It never dispatches, starts instrumentation, enumerates private targets, or
asserts guest/host security from the guest's own self-report.
"""

import contextlib
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from api.core import runtime_modes
from api.core.broker import broker
from api.utils.files import input_trace_windows_running, read_session_dir

CONTRACT = "winebot.cre.sap/1"
SOURCE = "winebot-api-process"
EVENT_SEMANTICS = "no-durable-sequence-or-loss-accounting"


def _item(identifier: str, state: str, source: str, scope: str, **extra: Any) -> dict[str, Any]:
    return {"id": identifier, "state": state, "source": source, "scope": scope, **extra}


def _pin() -> str:
    raw = os.getenv("WINEBOT_SOURCE_REVISION", "")
    return raw.lower() if re.fullmatch(r"[a-fA-F0-9]{40}", raw) else "unknown"


def _session_state() -> tuple[bool, Any, str | None]:
    state = broker.get_state()  # detached snapshot; no policy transition
    path = read_session_dir()
    present = bool(
        path and os.path.isdir(path) and state.session_id != "unknown"
        and Path(path).name == state.session_id
    )
    return present, state, path if present else None


def _resource_events(root: Path = Path("/sys/fs/cgroup")) -> dict[str, Any]:
    """Only bounded numeric cgroup-v2 counter readings; not a host attestation."""
    result: dict[str, Any] = {
        "state": "unavailable", "vantage": "current-process-cgroup-namespace",
        "memory_max_events": None, "memory_oom_events": None,
        "memory_oom_kill_events": None, "pids_max_events": None,
        "external_corroboration": "not-established",
    }
    try:
        readings: dict[str, dict[str, int]] = {}
        for file in ("memory.events", "pids.events"):
            with (root / file).open("rb") as handle:
                data = handle.read(4097)
            if len(data) > 4096:
                return result
            entries: dict[str, int] = {}
            for line in data.decode("ascii").splitlines():
                parts = line.split()
                if len(parts) != 2 or not re.fullmatch(r"[a-z_]+", parts[0]) or not parts[1].isdigit():
                    return result
                value = int(parts[1])
                if value > 2**63 - 1 or parts[0] in entries:
                    return result
                entries[parts[0]] = value
            readings[file] = entries
        m, p = readings["memory.events"], readings["pids.events"]
        for name in ("max", "oom", "oom_kill"):
            if name not in m:
                return result
        if "max" not in p:
            return result
    except (OSError, UnicodeError, ValueError):
        return result
    result.update(
        state="sampled",
        memory_max_events=m["max"],
        memory_oom_events=m["oom"],
        memory_oom_kill_events=m["oom_kill"],
        pids_max_events=p["max"],
    )
    return result


def capabilities(provider: dict[str, Any]) -> dict[str, Any]:
    """Finite versioned CRE-facing inventory; no actuation or mutable state."""
    selected = runtime_modes.mode()
    installed = selected == "instrumented"
    wire = provider.get("wire_compatible") is True
    pstate = provider.get("state")
    provider_state = pstate if pstate in {
        "disabled", "not-installed", "not-running", "incompatible",
        "wire-compatible", "unavailable",
    } else "unverified"
    return {
        "contract": CONTRACT,
        "source_revision": _pin(),
        "mode": selected,
        "authority": "observation-only; use existing authenticated WineBot brokered APIs",
        "evidence_model": {
            "requested": "not-proof-of-effect",
            "api_acknowledged": "not-proof-of-target-effect",
            "environment_observed": "vantage-and-loss-bounded",
            "validator_confirmed": "external-independent-verifier-required",
        },
        "sensors": [
            _item("runtime.mode-and-build", "configured", SOURCE, "winebot-instance",
                  endpoint="GET /health/runtime", freshness="on-request"),
            _item("broker.control", "available", SOURCE, "current-session",
                  endpoint="GET /cre/snapshot", freshness="on-request"),
            _item("cgroup.limit-events", "conditional", "linux-cgroup-v2", "current-process",
                  endpoint="GET /cre/snapshot", freshness="on-request",
                  attestation="not-host-independent"),
            _item("x11.window-inventory", "configured", "winebot-x11", "wine-desktop",
                  endpoint="GET /windows", identity="title-and-xid-not-stable-target-binding"),
            _item("input.windows-hook", "configured-not-delivery-qualified" if installed else "disabled",
                  "winebot-ahk", "wine-desktop",
                  endpoint="GET /input/trace/windows/status", loss="not-measured"),
            _item("wininspect.window-events", "provider-wire-unverified" if wire else provider_state,
                  "wininspect", "wine-desktop",
                  endpoint="GET /observation/capabilities",
                  provider_attestation="not-established", event_delivery="unverified"),
            _item("syscall.trace", "tool-only-no-connected-vantage" if installed else "not-connected",
                  "host-or-debugger", "wine-process", admission="not-granted"),
            _item("guest-kernel", "not-connected", "host-or-hypervisor", "guest-kernel"),
            _item("gpu-device", "not-connected", "vhe-or-host", "gpu"),
            _item("physical-hardware", "not-connected", "external-hil", "device"),
        ],
        "actuators": [
            _item("input.key", "broker-gated-conditional", "winebot-api", "wine-desktop",
                  endpoint="POST /input/key", verified_effect="not-guaranteed",
                  target_binding="not-established"),
            _item("input.mouse-click", "broker-gated-conditional", "winebot-api", "wine-desktop",
                  endpoint="POST /input/mouse/click", verified_effect="not-guaranteed",
                  target_binding="not-established"),
            _item("control.stop-now", "existing-session-API", "winebot-broker", "current-session",
                  endpoint="POST /sessions/{session_id}/user_intent",
                  retirement_attestation="not-established"),
            _item("input.windows-hook-toggle", "operator-gated-conditional" if installed else "disabled",
                  "winebot-api", "wine-desktop",
                  endpoint="POST /input/trace/windows/start|stop"),
            _item("debugger.step", "not-connected", "CRE-runtime", "wine-process"),
            _item("memory.write", "not-connected", "CRE-runtime", "wine-process"),
            _item("checkpoint.restore", "not-connected", "external-state-controller", "wine-prefix"),
        ],
        "protectors": [
            _item("http.api-token", "implemented", "winebot-api", "http-request",
                  verification="negative-role-test-required"),
            _item("http.read-only-role", "implemented", "winebot-api", "http-mutation",
                  verification="negative-role-test-required"),
            _item("runtime.instrumentation-gate", "implemented", "winebot-api", "capture-start",
                  verification="negative-mode-test-required"),
            _item("broker.human-priority-stop", "implemented-cooperative", "winebot-broker",
                  "queued-input", guarantees="no-retroactive-undo"),
            _item("input.exact-target-identity", "known-gap", "winebot-input", "target-window",
                  consequence="wrong-target-actuation-can-acknowledge-success"),
            _item("input.independent-postcondition", "external-verifier-required",
                  "independent-observer", "target-effect"),
            _item("oci.resource-and-filesystem", "external-attestation-required",
                  "container-host", "winebot-container"),
            _item("lifecycle.trusted-writer-and-stop", "not-integrated", "host-controller",
                  "winebot-instance"),
            _item("kernel-vm-device-protection", "not-connected", "vhe-or-host", "guest-and-device"),
        ],
        "limitations": [
            "projection-is-not-an-execution-grant",
            "no-raw-target-or-credential-export",
            "no-independent-host-containment-attestation",
            "no-stable-windows-target-identity-or-effect-proof",
            "no-admitted-wininspect-provider-or-arbitrary-vhe-vantage",
        ],
    }


def snapshot(provider: dict[str, Any]) -> dict[str, Any]:
    """Low-cost, side-effect-free read of current process-scoped observations."""
    present, state, session_dir = _session_state()
    stop = state.user_intent.value == "STOP_NOW"
    selected = runtime_modes.mode()
    trace_running = False
    if present and selected == "instrumented":
        with contextlib.suppress(OSError, ValueError):
            trace_running = bool(input_trace_windows_running(session_dir))
    return {
        "contract": CONTRACT,
        "source_revision": _pin(),
        "mode": selected,
        "observed_at": datetime.now(UTC).isoformat(),
        "producer": SOURCE,
        "freshness": "on-request-not-transactionally-atomic",
        "sequence": None,
        "event_loss": "unmeasured",
        "independent_attestation": False,
        "session": {"present": present, "incarnation": "not-attested"},
        "broker": {
            "control_mode": state.control_mode.value,
            "effective_control_mode": state.effective_control_mode.value,
            "user_intent": state.user_intent.value,
            "stop_requested": stop,
            "lease_admission": "denied-by-stop" if stop else "evaluate-through-original-broker",
            "target_identity_verified": False,
        },
        "input_hook": {
            "state": "process-observed" if trace_running else (
                "not-observed" if selected == "instrumented" else "disabled"
            ),
            "event_delivery": "not-proven-by-process-status",
            "event_loss": "unmeasured",
        },
        "wininspect": {
            "state": capabilities(provider)["sensors"][5]["state"],
            "event_delivery": "unverified",
            "identity_attestation": "not-established",
        },
        "resources": _resource_events(),
        "protection": {
            "stop_gate": "requested-not-retirement-proof" if stop else "available-not-invoked",
            "exact_target_binding": "known-gap",
            "independent_postcondition": "not-established",
            "host_protection": "not-attested-from-api",
        },
    }

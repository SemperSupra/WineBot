import asyncio
import contextlib
import json
import logging
import os
import signal
import subprocess
import threading
import time
from contextvars import copy_context
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from api.core.broker import broker
from api.core.constants import (
    LIFECYCLE_MODE_ONESHOT,
    SESSION_STATE_ACTIVE,
    SESSION_STATE_COMPLETED,
    SESSION_STATE_SUSPENDED,
)
from api.core.models import ControlPolicyMode, SessionResumeModel, SessionSuspendModel
from api.core.operations import (
    bind_operation_session,
    complete_operation,
    correlation_id,
    create_operation,
    current_operation_id,
    defer_request_operation,
    fail_operation,
    get_operation,
    get_operation_events,
    heartbeat_operation,
    list_operations,
    operation_step,
)
from api.core.recorder import stop_recording
from api.core.telemetry import emit_operation_timing
from api.core.versioning import ARTIFACT_SCHEMA_VERSION
from api.utils.config import config
from api.utils.files import (
    append_lifecycle_event,
    ensure_session_subdirs,
    ensure_user_profile,
    lifecycle_log_path,
    link_wine_user_dir,
    read_instance_state,
    read_session_control_mode,
    read_session_dir,
    read_session_mode,
    read_session_state,
    recorder_running,
    resolve_session_dir,
    session_transaction_fence,
    validate_path,
    write_instance_state,
    write_session_control_mode,
    write_session_dir,
    write_session_manifest,
    write_session_state,
)
from api.utils.process import find_processes, safe_command
from api.utils.session_transaction import is_startup_stage
from api.utils.session_transaction import pending as session_handover_pending

router = APIRouter(tags=["lifecycle"])
session_transition_lock = asyncio.Lock()


@contextlib.asynccontextmanager
async def _session_transition_fence():
    async with session_transition_lock:
        with session_transaction_fence() as acquired:
            if not acquired:
                raise HTTPException(status_code=409, detail="Session transaction busy")
            yield


shutdown_transition_lock = asyncio.Lock()
_shutdown_in_progress = False
_shutdown_mode = ""
_shutdown_started_at = 0.0
_shutdown_due_at = 0.0
_shutdown_requested_delay = 0.0
_shutdown_generation = 0
_pending_shutdown_task: asyncio.Task[None] | None = None
_pending_shutdown_operation: str | None = None
_TRANSITION_MARKER_FILE = "session.transition.json"
_process_state_lock = threading.Lock()
_process_pid_snapshot: dict[str, set[int]] = {}
_process_incident_until: dict[str, float] = {}
_process_incident_reason: dict[str, str] = {}
_PROCESS_INCIDENT_WINDOW_SECONDS = float(
    os.getenv("WINEBOT_PROCESS_INCIDENT_WINDOW_SECONDS", "6")
)


# --- Lifecycle Logic ---
def _validate_session_transition(
    current_state: str | None, target: str, session_mode: str
) -> None:
    state = (current_state or SESSION_STATE_ACTIVE).strip().lower()
    if target == "suspend":
        if state in {SESSION_STATE_COMPLETED}:
            raise HTTPException(
                status_code=409,
                detail="Cannot suspend a completed session",
            )
    elif target == "resume":
        if session_mode == LIFECYCLE_MODE_ONESHOT and state == SESSION_STATE_COMPLETED:
            raise HTTPException(
                status_code=409,
                detail="One-shot session is completed and cannot be resumed",
            )
    else:
        raise HTTPException(status_code=400, detail=f"Unknown transition target: {target}")


def _require_active_session_or_conflict(target_dir: str) -> None:
    active_dir = read_session_dir()
    if active_dir != target_dir:
        raise HTTPException(
            status_code=409,
            detail="Target session is not active",
        )


def graceful_wine_shutdown(session_dir: str | None) -> dict[str, Any]:
    results = {}
    append_lifecycle_event(
        session_dir, "wine_shutdown_requested", "Requesting Wine shutdown", source="api"
    )
    wineboot = safe_command(
        ["wineboot", "--shutdown"], timeout=config.WINEBOT_TIMEOUT_LIFECYCLE_WINEBOOT_SECONDS
    )
    results["wineboot"] = wineboot
    if wineboot.get("ok"):
        append_lifecycle_event(
            session_dir,
            "wine_shutdown_complete",
            "Wine shutdown complete",
            source="api",
        )
    else:
        append_lifecycle_event(
            session_dir,
            "wine_shutdown_failed",
            "Wine shutdown failed",
            source="api",
            extra=wineboot,
        )
    timeout = config.WINEBOT_TIMEOUT_LIFECYCLE_WINESERVER_SECONDS
    deadline = time.monotonic() + timeout
    wineserver = safe_command(["wineserver", "-k"], timeout=timeout)
    already_stopped = (
        wineserver.get("exit_code") == 1
        and wineserver.get("stdout") == wineserver.get("stderr") == ""
    )
    results["wineserver"] = wineserver
    if not (wineserver.get("ok") or already_stopped):
        append_lifecycle_event(
            session_dir,
            "wineserver_kill_failed",
            "wineserver -k failed",
            source="api",
            extra=wineserver,
        )
        return results

    # Exit 1 can mean the server lock was already absent. Waiting also confirms
    # the lock was released after a successful signal, including escalation.
    remaining = deadline - time.monotonic()
    wait = (
        safe_command(["wineserver", "-w"], timeout=remaining)
        if remaining > 0
        else {"ok": False, "error": "timeout"}
    )
    if not (wait.get("ok") and wait.get("stdout") == wait.get("stderr") == ""):
        result = {
            "ok": False,
            "error": "timeout" if wait.get("error") == "timeout" else "unexpected wait result",
        }
        results["wineserver"] = result
        append_lifecycle_event(
            session_dir,
            "wineserver_wait_failed",
            "Wine server exit was not confirmed",
            source="api",
            extra=result,
        )
    elif already_stopped:
        results["wineserver"] = {**wait, "already_stopped": True}
        append_lifecycle_event(
            session_dir, "wineserver_already_stopped", "Wine server already stopped", source="api"
        )
    else:
        append_lifecycle_event(
            session_dir,
            "wineserver_killed",
            "Wine server exit confirmed",
            source="api",
        )
    return results


def graceful_component_shutdown(session_dir: str | None) -> dict[str, Any]:
    results = {}
    append_lifecycle_event(
        session_dir,
        "component_shutdown_requested",
        "Stopping UI/VNC components",
        source="api",
    )
    components = [
        ("novnc_proxy", ["pkill", "-TERM", "-f", "novnc_proxy"]),
        ("websockify", ["pkill", "-TERM", "-f", "websockify"]),
        ("x11vnc", ["pkill", "-TERM", "-x", "x11vnc"]),
        ("winedbg", ["pkill", "-TERM", "-x", "winedbg"]),
        ("gdb", ["pkill", "-TERM", "-x", "gdb"]),
        ("openbox", ["pkill", "-TERM", "-x", "openbox"]),
        ("wine_explorer", ["pkill", "-TERM", "-f", "explorer.exe"]),
        ("xvfb", ["pkill", "-TERM", "-x", "Xvfb"]),
    ]
    timeout = config.WINEBOT_TIMEOUT_LIFECYCLE_COMPONENT_SECONDS
    for name, cmd in components:
        result = safe_command(cmd, timeout=timeout)
        if result.get("exit_code") == 1 and not result.get("stderr"):
            # pkill uses status 1 for both no match and no signal delivered.
            # Only a separate no-match result makes this an idempotent stop.
            lookup = safe_command(["pgrep", *cmd[2:]], timeout=timeout)
            if lookup.get("exit_code") == 1 and not (lookup.get("stdout") or lookup.get("stderr")):
                results[name] = {"ok": True, "stdout": "", "stderr": "", "already_stopped": True}
                append_lifecycle_event(
                    session_dir, f"{name}_already_stopped", f"{name} already stopped", source="api"
                )
                continue
        results[name] = result
        if result.get("ok"):
            append_lifecycle_event(
                session_dir, f"{name}_stopped", f"{name} stopped", source="api"
            )
        else:
            append_lifecycle_event(
                session_dir,
                f"{name}_stop_failed",
                f"{name} stop failed",
                source="api",
                extra=result,
            )
    return results


def _tracked_process_status(name: str, pattern: str, exact: bool = True) -> dict[str, Any]:
    """Track process PID transitions to surface recent instability after auto-restarts."""
    now = time.time()
    current_pids = set(find_processes(pattern, exact=exact))
    with _process_state_lock:
        previous_pids = _process_pid_snapshot.get(name, set())
        incident_until = _process_incident_until.get(name, 0.0)
        incident_active = incident_until > now
        if previous_pids and not current_pids and not incident_active:
            _process_incident_until[name] = now + _PROCESS_INCIDENT_WINDOW_SECONDS
            _process_incident_reason[name] = "missing"
        elif previous_pids and current_pids and previous_pids != current_pids and not incident_active:
            _process_incident_until[name] = now + _PROCESS_INCIDENT_WINDOW_SECONDS
            _process_incident_reason[name] = "restarted"
        _process_pid_snapshot[name] = current_pids
        incident_until = _process_incident_until.get(name, 0.0)
        degraded = incident_until > now
        if not degraded:
            _process_incident_reason.pop(name, None)
        incident_reason = _process_incident_reason.get(name, "")
    return {
        "ok": len(current_pids) > 0,
        "degraded": degraded,
        "incident_reason": incident_reason if degraded else "",
    }


async def _mark_power_off_dispatched(operation_id: str, delay: float) -> None:
    await heartbeat_operation(operation_id, "signal_dispatch", "dispatching power off", 95,
                              event="reconciled")
    await complete_operation(operation_id, result={"status": "powering_off", "delay_seconds": delay})


def _shutdown_process(session_dir: str | None, delay: float, sig: int = signal.SIGTERM,
                      loop: asyncio.AbstractEventLoop | None = None) -> None:
    time.sleep(delay)
    if loop and (operation_id := current_operation_id()):
        commit = _mark_power_off_dispatched(operation_id, delay)
        try:
            receipt = asyncio.run_coroutine_threadsafe(commit, loop)
        except RuntimeError:
            commit.close()
        else:
            # A stalled API loop or journal must not prevent an explicit power-off.
            with contextlib.suppress(Exception):
                receipt.result(timeout=0.5)
    append_lifecycle_event(
        session_dir,
        "shutdown_signal",
        f"Sending signal {sig} to pid 1",
        source="api",
        extra={"signal": sig, "delay": delay},
    )
    try:
        os.kill(1, sig)
    except Exception as exc:
        append_lifecycle_event(
            session_dir,
            "shutdown_signal_failed",
            "Failed to signal pid 1",
            source="api",
            extra={"signal": sig, "error": str(exc)},
        )
        os._exit(0)


def schedule_shutdown(session_dir: str | None, delay: float, sig: int) -> None:
    append_lifecycle_event(
        session_dir,
        "shutdown_scheduled",
        "Shutdown scheduled",
        source="api",
        extra={"signal": sig, "delay": delay},
    )
    loop = None
    if sig == getattr(signal, "SIGKILL", None) and current_operation_id():
        with contextlib.suppress(RuntimeError):
            loop = asyncio.get_running_loop()
    thread = threading.Thread(target=copy_context().run,
                              args=(_shutdown_process, session_dir, delay, sig, loop), daemon=True)
    thread.start()


@router.get("/lifecycle/status")
async def lifecycle_status():
    """Detailed lifecycle status including process checks."""
    op_started = time.perf_counter()
    from api.routers.health import health_check

    # Base health
    status = health_check()

    # Process details
    processes = {
        "xvfb": _tracked_process_status("xvfb", "Xvfb", exact=True),
        "openbox": _tracked_process_status("openbox", "openbox", exact=True),
        "x11vnc": _tracked_process_status("x11vnc", "x11vnc", exact=True),
        "novnc": _tracked_process_status("novnc", "websockify", exact=True),
        "wine_explorer": _tracked_process_status(
            "wine_explorer", "explorer.exe", exact=False
        ),
        # Wine 10+ commonly runs `wineserver64`; use non-exact matching.
        "wineserver": _tracked_process_status("wineserver", "wineserver", exact=False),
    }

    session_dir = read_session_dir()
    session_state = read_session_state(session_dir) if session_dir else None
    session_mode = read_session_mode(session_dir) if session_dir else None
    session_control_mode = read_session_control_mode(session_dir) if session_dir else None
    instance_state = read_instance_state()
    control_state = broker.get_state()
    instance_state["control_mode"] = control_state.instance_control_mode.value

    payload = {
        **status,
        "session_id": os.path.basename(session_dir) if session_dir else None,
        "session_dir": session_dir,
        "session_state": session_state,
        "session_mode": session_mode,
        "session_control_mode": session_control_mode,
        "instance": instance_state,
        "control": {
            "active_controller": control_state.control_mode.value,
            "instance_mode": control_state.instance_control_mode.value,
            "session_mode": control_state.session_control_mode.value,
            "effective_mode": control_state.effective_control_mode.value,
        },
        "user_dir": os.getenv("WINEBOT_USER_DIR"),
        "processes": processes,
        # Contract-required fields (override health status with lifecycle status)
        "status": "pending" if _shutdown_in_progress else "idle",
        "pending_action": "shutdown" if _shutdown_in_progress else None,
        "remaining_seconds": max(0, int(_shutdown_due_at - time.time())) if _shutdown_in_progress else None,
    }
    emit_operation_timing(
        session_dir,
        feature="lifecycle",
        capability="status",
        feature_set="session_lifecycle_management",
        operation="lifecycle_status",
        duration_ms=(time.perf_counter() - op_started) * 1000.0,
        result="ok",
        source="api",
        metric_name="lifecycle.status.latency",
    )
    return payload


@router.post("/lifecycle/openbox/menu")
async def lifecycle_openbox_menu():
    """Open the Openbox root menu via keyboard shortcut fallback."""
    session_dir = read_session_dir()
    result = safe_command(["xdotool", "key", "ctrl+alt+m"], timeout=2)
    if not result.get("ok"):
        raise HTTPException(
            status_code=500,
            detail=(result.get("stderr") or result.get("error") or "Failed to open Openbox menu"),
        )
    append_lifecycle_event(
        session_dir,
        "openbox_menu_requested",
        "Openbox menu requested via API fallback",
        source="api",
    )
    return {"status": "ok", "method": "ctrl+alt+m"}


@router.post("/openbox/reconfigure")
async def openbox_reconfigure():
    """Reload Openbox configuration."""
    safe_command(["openbox", "--reconfigure"])
    return {"status": "reconfigured"}


@router.post("/openbox/restart")
async def openbox_restart():
    """Restart Openbox."""
    safe_command(["openbox", "--restart"])
    return {"status": "restarted"}


@router.get("/lifecycle/events")
def lifecycle_events(limit: int = 100):
    """Return recent lifecycle events."""
    if limit < 1:
        raise HTTPException(status_code=400, detail="limit must be >= 1")
    if limit > config.WINEBOT_MAX_EVENTS_QUERY:
        raise HTTPException(
            status_code=400,
            detail=f"limit must be <= {config.WINEBOT_MAX_EVENTS_QUERY}",
        )
    session_dir = read_session_dir()
    if not session_dir:
        return {"events": []}
    path = lifecycle_log_path(session_dir)
    if not os.path.exists(path):
        return {"events": []}

    from api.utils.files import decode_lifecycle_record, read_lifecycle_tail

    raw_lines = read_lifecycle_tail(path, limit=limit)
    events = []
    rejected = 0
    for line in raw_lines:
        try:
            event = decode_lifecycle_record(line)
            # Isolate corrupt records at the framework encoding boundary too.
            encoded = jsonable_encoder({"events": [event]})["events"][0]
            JSONResponse({"events": [encoded]})
        except (ValueError, RecursionError):
            rejected += 1
            continue
        events.append(encoded)
    if rejected:
        logging.getLogger("winebot").warning("Lifecycle journal rejected records: %d", rejected)
    return JSONResponse({"events": events})


async def _run_teardown_step(step, session_dir):
    # Keep health queries and heartbeat ticks live while preserving teardown ownership
    # until any bounded child command has returned, including after cancellation.
    task = asyncio.create_task(asyncio.to_thread(step, session_dir))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with contextlib.suppress(Exception):
            await task
        raise


async def atomic_shutdown(session_dir: str | None, wine_shutdown: bool = True) -> dict[str, Any]:
    """Coordinated shutdown ensuring data persistence."""
    results: dict[str, Any] = {}

    # 1. Stop Recorder first (most critical for data)
    if session_dir and recorder_running(session_dir):
        await operation_step("recorder_shutdown", 45)
        append_lifecycle_event(session_dir, "shutdown_recorder_start", "Stopping recorder for cleanup")
        try:
            await stop_recording()
            results["recorder"] = "ok"
        except Exception as e:
            results["recorder"] = f"error: {str(e)}"

    # 2. Shutdown Wine
    if wine_shutdown:
        await operation_step("wine_shutdown", 50)
        results["wine"] = await _run_teardown_step(graceful_wine_shutdown, session_dir)

    # 3. Shutdown UI Components
    await operation_step("component_shutdown", 65)
    results["components"] = await _run_teardown_step(graceful_component_shutdown, session_dir)
    failed_steps = []
    for group_name in ("wine", "components"):
        group = results.get(group_name)
        if isinstance(group, dict):
            for name, value in group.items():
                if isinstance(value, dict) and not bool(value.get("ok")):
                    failed_steps.append(f"{group_name}.{name}")
    if isinstance(results.get("recorder"), str) and results["recorder"].startswith("error:"):
        failed_steps.append("recorder")
    results["ok"] = len(failed_steps) == 0
    if failed_steps:
        results["failed_steps"] = failed_steps
    return results


def _restore_resume_state(
    previous_session_dir: str | None,
    target_dir: str,
    previous_target_state: str | None,
    previous_current_state: str | None,
) -> None:
    if previous_target_state:
        write_session_state(target_dir, previous_target_state)
    if previous_session_dir:
        write_session_dir(previous_session_dir)
        os.environ["WINEBOT_SESSION_DIR"] = previous_session_dir
        os.environ["WINEBOT_SESSION_ID"] = os.path.basename(previous_session_dir)
        if previous_current_state:
            write_session_state(previous_session_dir, previous_current_state)
        # Restore and verify the Wine profile link after a failed activation.
        _link_profile_checked(os.path.join(previous_session_dir, "user"))


def _link_profile_checked(user_dir: str) -> None:
    link_wine_user_dir(user_dir)
    profile_link = os.path.join(
        os.getenv("WINEPREFIX", "/wineprefix"), "drive_c", "users", "winebot"
    )
    if not os.path.islink(profile_link) or os.path.realpath(profile_link) != os.path.realpath(user_dir):
        raise RuntimeError("Session profile link verification failed")


def _transition_marker_path(session_dir: str) -> str:
    return os.path.join(session_dir, _TRANSITION_MARKER_FILE)


def _write_transition_marker(session_dir: str, phase: str, extra: dict[str, Any] | None = None) -> None:
    payload: dict[str, Any] = {
        "phase": phase,
        "timestamp_epoch_ms": int(time.time() * 1000),
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if extra:
        payload["extra"] = extra
    tmp_path = f"{_transition_marker_path(session_dir)}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, _transition_marker_path(session_dir))
    # fsync directory so the intent rename survives a process crash/reboot.
    directory_fd = os.open(session_dir, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _clear_transition_marker(session_dir: str | None) -> None:
    if not session_dir:
        return
    path = _transition_marker_path(session_dir)
    if os.path.islink(path):
        raise RuntimeError("Refusing symlink transition marker")
    if os.path.exists(path):
        os.unlink(path)
        directory_fd = os.open(session_dir, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)


@router.get("/operations/{operation_id}")
async def operation_status(operation_id: str):
    item = await get_operation(operation_id)
    if not item:
        raise HTTPException(status_code=404, detail="Operation not found")
    return item


@router.get("/operations")
async def operations_list(limit: int = 50, work_id: str | None = None):
    if limit < 1:
        raise HTTPException(status_code=400, detail="limit must be >= 1")
    if limit > config.WINEBOT_MAX_SESSIONS_QUERY:
        raise HTTPException(
            status_code=400,
            detail=f"limit must be <= {config.WINEBOT_MAX_SESSIONS_QUERY}",
        )
    if work_id is not None and correlation_id(work_id) is None:
        raise HTTPException(status_code=422, detail="Invalid work correlation ID")
    items = await list_operations(limit=limit, work_id=work_id)
    return {"operations": items}


@router.get("/operations/{operation_id}/events")
async def operation_events(operation_id: str, after: int = Query(0, ge=0),
                           limit: int = Query(100, ge=1, le=200)):
    events = await get_operation_events(operation_id, after, limit)
    if events is None:
        raise HTTPException(status_code=404, detail="Operation not found")
    return events


async def _reset_failed_shutdown(generation: int) -> None:
    global _shutdown_in_progress, _shutdown_mode
    async with shutdown_transition_lock:
        if generation != _shutdown_generation:
            return
        if _shutdown_mode == "committing" and read_instance_state()["state"] == "shutting_down":
            # Teardown may have stopped components. Release the commit marker without
            # claiming the instance is running normally.
            with contextlib.suppress(OSError):
                write_instance_state("failed", reason="api_lifecycle_shutdown_failed")
        _shutdown_in_progress = False
        _shutdown_mode = ""


async def _commit_graceful_shutdown(
    operation_id: str,
    session_dir: str | None,
    delay: float,
    wine_shutdown: bool,
    generation: int,
) -> None:
    """Wait for the cancellable grace period before touching running components."""
    global _shutdown_mode, _pending_shutdown_task
    try:
        await asyncio.sleep(delay)
        # The cancellation decision and transition to non-cancellable teardown
        # share a lock. A cancelled generation can never later kill PID 1.
        async with shutdown_transition_lock:
            if not _shutdown_in_progress or _shutdown_mode != "graceful" or generation != _shutdown_generation:
                return
            _shutdown_mode = "committing"
        write_instance_state("shutting_down", reason="api_lifecycle_shutdown")
        await heartbeat_operation(
            operation_id,
            phase="atomic_shutdown",
            message="grace period expired; stopping components",
            progress=40,
        )
        results = await atomic_shutdown(session_dir, wine_shutdown=wine_shutdown)
        if not bool(results.get("ok", True)):
            await heartbeat_operation(operation_id, "reconciliation", "teardown failed", 90,
                                      event="reconciliation_started")
            await _reset_failed_shutdown(generation)
            await fail_operation(operation_id, error="atomic shutdown failed", result=results)
            return
        await heartbeat_operation(operation_id, "signal_dispatch", "teardown verified", 95,
                                  event="reconciled")
        await complete_operation(operation_id, result={"status": "shutting_down", "results": results})
        schedule_shutdown(session_dir, 0.0, signal.SIGTERM)
    except asyncio.CancelledError:
        # Cancel was accepted before the teardown commit. No signal is sent.
        return
    except Exception:
        await _reset_failed_shutdown(generation)
        await fail_operation(operation_id, error="deferred shutdown failed")
    finally:
        if generation == _shutdown_generation:
            _pending_shutdown_task = None


@router.post("/lifecycle/shutdown")
async def lifecycle_shutdown(
    delay: float = 10.0,
    wine_shutdown: bool = True,
    power_off: bool = False,
):
    """Gracefully stop components and terminate the container process."""
    if delay < 0:
        raise HTTPException(status_code=422, detail="delay must be non-negative")
    if delay > 300:
        raise HTTPException(status_code=422, detail="delay must not exceed 300 seconds")
    global _shutdown_in_progress, _shutdown_mode, _shutdown_started_at
    global _shutdown_due_at, _shutdown_requested_delay, _shutdown_generation
    global _pending_shutdown_task, _pending_shutdown_operation
    op_started = time.perf_counter()
    session_dir = read_session_dir()
    operation_id = await create_operation(
        "lifecycle_shutdown",
        session_dir=session_dir,
        metadata={"power_off": bool(power_off), "wine_shutdown": bool(wine_shutdown)},
    )
    async with shutdown_transition_lock:
        now = time.time()
        if _shutdown_in_progress:
            if _shutdown_mode == "graceful":
                # Frozen v1 clients expect the original pending shutdown
                # envelope on repeated requests, not a new shutdown. Return
                # the actual pending deadline and action identity unchanged.
                # Never restart the grace timer, schedule another task, or
                # claim teardown already happened.
                payload = {
                    "status": "shutting_down",
                    "delay_seconds": _shutdown_requested_delay,
                    "cancel_before": int(_shutdown_due_at),
                    "cancel_command": "POST /lifecycle/cancel",
                    "human_present": False,
                    "operation_id": _pending_shutdown_operation,
                    "reused_pending": True,
                }
                await complete_operation(
                    operation_id,
                    result={
                        "status": "already_shutting_down",
                        "pending_operation_id": _pending_shutdown_operation,
                    },
                )
                return payload
            payload = {
                "status": "already_shutting_down",
                "mode": _shutdown_mode or "unknown",
                "operation_id": operation_id,
            }
            await complete_operation(operation_id, result=payload)
            return payload
        _shutdown_in_progress = True
        _shutdown_mode = "power_off" if power_off else "graceful"
        _shutdown_started_at = now
        _shutdown_due_at = now + delay
        _shutdown_requested_delay = delay
        _shutdown_generation += 1
        generation = _shutdown_generation
        _pending_shutdown_operation = operation_id
    append_lifecycle_event(
        session_dir, "shutdown_requested", "Shutdown requested via API", source="api"
    )
    if power_off:
        await heartbeat_operation(
            operation_id,
            phase="power_off_prepare",
            message="preparing immediate power off",
            progress=50,
            event="dispatched",
        )
        write_instance_state("powering_off", reason="api_lifecycle_shutdown_power_off")
        append_lifecycle_event(
            session_dir, "power_off", "Immediate shutdown requested", source="api"
        )
        tail_kill = safe_command(["pkill", "-9", "-f", "tail -f /dev/null"])
        append_lifecycle_event(
            session_dir,
            "power_off_keepalive_kill",
            "Attempted to stop keepalive process",
            source="api",
            extra=tail_kill,
        )
        await heartbeat_operation(operation_id, "power_off_wait", "power off signal scheduled", 75)
        schedule_shutdown(session_dir, max(0.0, delay), signal.SIGKILL)
        if current_operation_id() == operation_id:
            defer_request_operation(operation_id)
        else:
            await complete_operation(operation_id, result={"status": "powering_off", "delay_seconds": delay})
        emit_operation_timing(
            session_dir,
            feature="lifecycle",
            capability="shutdown",
            feature_set="session_lifecycle_management",
            operation="shutdown_power_off",
            duration_ms=(time.perf_counter() - op_started) * 1000.0,
            result="ok",
            source="api",
            metric_name="lifecycle.shutdown.latency",
        )
        return {"status": "powering_off", "delay_seconds": delay, "operation_id": operation_id}

    # Return before teardown: /lifecycle/cancel must be able to keep all
    # running components alive throughout the advertised grace window.
    defer_request_operation(operation_id)
    async with shutdown_transition_lock:
        if generation == _shutdown_generation:
            await heartbeat_operation(
                operation_id,
                phase="grace_period",
                message="cancellable shutdown pending",
                progress=10,
                event="dispatched",
            )
            _pending_shutdown_task = asyncio.create_task(
                _commit_graceful_shutdown(operation_id, session_dir, delay, wine_shutdown, generation)
            )

    shutdown_payload: dict[str, Any] = {
        "status": "shutting_down",
        "delay_seconds": delay,
        "cancel_before": int(_shutdown_due_at),
        "cancel_command": "POST /lifecycle/cancel",
        "human_present": False,
    }
    emit_operation_timing(
        session_dir,
        feature="lifecycle",
        capability="shutdown",
        feature_set="session_lifecycle_management",
        operation="shutdown_graceful",
        duration_ms=(time.perf_counter() - op_started) * 1000.0,
        result="ok",
        source="api",
        metric_name="lifecycle.shutdown.latency",
    )
    shutdown_payload["operation_id"] = operation_id
    return shutdown_payload


@router.post("/lifecycle/cancel")
async def lifecycle_cancel():
    """Cancel only a pending graceful transition, never committed teardown."""
    global _shutdown_in_progress, _shutdown_mode, _shutdown_started_at
    global _shutdown_due_at, _shutdown_requested_delay, _shutdown_generation
    global _pending_shutdown_task, _pending_shutdown_operation
    async with shutdown_transition_lock:
        if not _shutdown_in_progress or _shutdown_mode != "graceful":
            return {"status": "no_pending"}
        _shutdown_generation += 1
        task = _pending_shutdown_task
        operation_id = _pending_shutdown_operation
        _shutdown_in_progress = False
        _shutdown_mode = ""
        _shutdown_started_at = 0.0
        _shutdown_due_at = 0.0
        _shutdown_requested_delay = 0.0
        _pending_shutdown_task = None
        _pending_shutdown_operation = None
        if task is not None:
            task.cancel()
    if operation_id is not None:
        await operation_step("cancel_pending_shutdown", 80, event="dispatched")
        await complete_operation(operation_id, result={"status": "cancelled"})
    return {"status": "cancelled"}


@router.post("/lifecycle/reset_workspace")
async def reset_workspace():
    """Force Wine desktop to be maximized and undecorated."""
    await operation_step("reset_workspace", 25, event="dispatched")
    # Start explorer if missing
    if not find_processes("explorer"):
        subprocess.Popen(
            ["wine", "explorer.exe"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        await asyncio.sleep(3)

    # Force geometry update (mostly for windowed mode now)
    await asyncio.to_thread(
        safe_command,
        ["xdotool", "search", "--class", "explorer", "windowmove", "0", "0"],
        timeout=config.WINEBOT_TIMEOUT_LIFECYCLE_COMPONENT_SECONDS,
    )

    return {"status": "ok", "message": "Workspace reset requested"}


@router.get("/sessions")
def list_sessions(root: str | None = None, limit: int = 100):
    """List available sessions on disk."""
    if limit < 1:
        raise HTTPException(status_code=400, detail="limit must be >= 1")
    if limit > config.WINEBOT_MAX_SESSIONS_QUERY:
        raise HTTPException(
            status_code=400,
            detail=f"limit must be <= {config.WINEBOT_MAX_SESSIONS_QUERY}",
        )
    root_dir = root or os.getenv("WINEBOT_SESSION_ROOT") or "/artifacts/sessions"
    try:
        root_dir = validate_path(root_dir)
        if is_startup_stage(Path(root_dir)):
            raise ValueError("Startup stage is not a session root")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not os.path.exists(root_dir):
        return {"root": root_dir, "sessions": []}

    current_session = read_session_dir()
    entries = []
    for name in os.listdir(root_dir):
        session_dir = os.path.join(root_dir, name)
        if not os.path.isdir(session_dir):
            continue
        if is_startup_stage(Path(session_dir)) or is_startup_stage(Path(session_dir).resolve()):
            continue
        session_json = os.path.join(session_dir, "session.json")
        data = {
            "session_id": name,
            "session_dir": session_dir,
            "active": session_dir == current_session,
            "state": read_session_state(session_dir),
            "mode": read_session_mode(session_dir),
            "control_mode": read_session_control_mode(session_dir),
            "has_session_json": os.path.exists(session_json),
            "last_modified_epoch": int(os.path.getmtime(session_dir)),
        }
        if data["has_session_json"]:
            try:
                with open(session_json) as f:
                    data["manifest"] = json.load(f)
            except Exception:
                data["manifest"] = None
        entries.append(data)
    entries.sort(key=lambda item: item.get("last_modified_epoch", 0), reverse=True)
    return {"root": root_dir, "sessions": entries[:limit]}


@router.post("/sessions/suspend")
async def suspend_session(
    data: SessionSuspendModel | None = Body(default=None),
    allow_inactive: bool = False,
):
    """Suspend a session without terminating the container."""
    op_started = time.perf_counter()
    if data is None:
        data = SessionSuspendModel()
    async with _session_transition_fence():
        current_session = read_session_dir()
        try:
            session_id_part = data.session_id or data.session_dir
            session_dir = (
                resolve_session_dir(data.session_id, data.session_dir, data.session_root)
                if session_id_part
                else current_session
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if not session_dir:
            raise HTTPException(status_code=404, detail="No active session to suspend")
        if not os.path.isdir(session_dir):
            raise HTTPException(status_code=404, detail="Session directory not found")
        if not allow_inactive:
            _require_active_session_or_conflict(session_dir)

        session_mode = read_session_mode(session_dir)
        _validate_session_transition(
            read_session_state(session_dir),
            "suspend",
            session_mode,
        )
        await operation_step("suspend_session", 20, event="dispatched")

        if (
            data.stop_recording
            and session_dir == current_session
            and recorder_running(session_dir)
        ):
            try:
                await stop_recording()
            except Exception as exc:
                raise HTTPException(
                    status_code=500,
                    detail=f"Failed to stop recording before suspend: {exc}",
                )
        wine_shutdown_result: dict[str, Any] | None = None
        if data.shutdown_wine:
            await operation_step("wine_shutdown", 50)
            wine_shutdown_result = await _run_teardown_step(graceful_wine_shutdown, session_dir)
            failing_steps = [
                name for name, result in wine_shutdown_result.items() if not result.get("ok")
            ]
            if failing_steps:
                raise HTTPException(
                    status_code=500,
                    detail=(
                        "Session suspend aborted due to Wine shutdown failure. "
                        f"Failed steps: {', '.join(failing_steps)}"
                    ),
                )
        new_state = (
            SESSION_STATE_COMPLETED
            if session_mode == LIFECYCLE_MODE_ONESHOT
            else SESSION_STATE_SUSPENDED
        )
        write_session_state(session_dir, new_state)
        append_lifecycle_event(
            session_dir,
            "session_suspended" if new_state == SESSION_STATE_SUSPENDED else "session_completed",
            "Session suspended via API"
            if new_state == SESSION_STATE_SUSPENDED
            else "One-shot session completed",
            source="api",
        )
        payload: dict[str, Any] = {
            "status": new_state,
            "session_dir": session_dir,
            "session_id": os.path.basename(session_dir),
            "session_mode": session_mode,
        }
        if wine_shutdown_result is not None:
            payload["wine_shutdown"] = wine_shutdown_result
        emit_operation_timing(
            session_dir,
            feature="lifecycle",
            capability="session_transition",
            feature_set="session_lifecycle_management",
            operation="session_suspend",
            duration_ms=(time.perf_counter() - op_started) * 1000.0,
            result="ok",
            source="api",
            metric_name="lifecycle.session_suspend.latency",
            tags={"session_mode": session_mode, "status": new_state},
        )
        return payload


@router.post("/sessions/resume")
async def resume_session(data: SessionResumeModel | None = Body(default=None)):
    """Resume an existing session directory."""
    op_started = time.perf_counter()
    if data is None:
        data = SessionResumeModel()
    async with _session_transition_fence():
        current_session = read_session_dir()
        operation_id = await create_operation(
            "session_resume",
            session_dir=current_session,
            metadata={
                "restart_wine": bool(data.restart_wine),
                "target_session_id": data.session_id,
                "target_session_dir": data.session_dir,
            },
        )
        try:
            target_dir = resolve_session_dir(
                data.session_id, data.session_dir, data.session_root
            )
        except Exception as exc:
            await fail_operation(operation_id, error=str(exc))
            raise HTTPException(status_code=400, detail=str(exc))
        if not os.path.isdir(target_dir):
            await fail_operation(operation_id, error="Session directory not found")
            raise HTTPException(status_code=404, detail="Session directory not found")
        if (current_session and session_handover_pending(Path(current_session))) or session_handover_pending(Path(target_dir)):
            await fail_operation(operation_id, error="Pending handover requires reconciliation")
            raise HTTPException(status_code=409, detail="Pending handover requires reconciliation")
        await heartbeat_operation(
            operation_id,
            phase="validate_target",
            message="target session validated",
            progress=15,
            extra={"target_dir": target_dir},
        )
        session_mode = read_session_mode(target_dir)
        try:
            _validate_session_transition(
                read_session_state(target_dir),
                "resume",
                session_mode,
            )
        except HTTPException as exc:
            await fail_operation(operation_id, error=str(exc.detail))
            raise

        # HARDENING: Verify artifact schema version compatibility
        session_json = os.path.join(target_dir, "session.json")
        if os.path.exists(session_json):
            try:
                with open(session_json) as f:
                    manifest = json.load(f)
                    old_ver = manifest.get("schema_version", "1.0")
                    if float(old_ver) < float(ARTIFACT_SCHEMA_VERSION):
                        # We could implement migrations here, but for now we just warn or fail
                        pass
                    elif float(old_ver) > float(ARTIFACT_SCHEMA_VERSION):
                        err = HTTPException(
                            status_code=409,
                            detail=f"Session version {old_ver} is newer than current build ({ARTIFACT_SCHEMA_VERSION})."
                        )
                        await fail_operation(operation_id, error=str(err.detail))
                        raise err
            except (ValueError, json.JSONDecodeError):
                pass

        # HARDENING: Force shutdown of current session before resume
        await heartbeat_operation(operation_id, "prepare_handover", "session handover dispatched", 25,
                                  event="dispatched")
        if current_session and current_session != target_dir:
            append_lifecycle_event(current_session, "handover_start", f"Handing over to {target_dir}")
            await heartbeat_operation(
                operation_id,
                phase="handover_shutdown",
                message="shutting down current session before handover",
                progress=35,
                extra={"current_session": current_session},
            )
            try:
                shutdown_results = await asyncio.wait_for(
                    atomic_shutdown(current_session, wine_shutdown=bool(data.restart_wine)),
                    timeout=config.WINEBOT_TIMEOUT_LIFECYCLE_SESSION_HANDOVER_SECONDS,
                )
            except TimeoutError:
                await fail_operation(
                    operation_id, error="handover shutdown timed out"
                )
                raise HTTPException(
                    status_code=504,
                    detail="Session handover timed out while stopping current session",
                )
            if not bool(shutdown_results.get("ok", True)):
                await fail_operation(
                    operation_id,
                    error="handover shutdown failed",
                    result=shutdown_results,
                )
                raise HTTPException(
                    status_code=500,
                    detail=(
                        "Session handover aborted due to shutdown failure: "
                        + ", ".join(shutdown_results.get("failed_steps", []))
                    ),
                )

        session_json = os.path.join(target_dir, "session.json")
        if not os.path.exists(session_json):
            write_session_manifest(target_dir, os.path.basename(target_dir))
        ensure_session_subdirs(target_dir)
        write_session_control_mode(target_dir, read_session_control_mode(target_dir))
        user_dir = os.path.join(target_dir, "user")
        os.makedirs(user_dir, exist_ok=True)
        ensure_user_profile(user_dir)

        previous_target_state = read_session_state(target_dir)
        previous_current_state = (
            read_session_state(current_session) if current_session else None
        )
        _write_transition_marker(
            target_dir,
            "resume_target_prepare",
            extra={"operation_id": operation_id, "previous_session": current_session},
        )
        if current_session and current_session != target_dir:
            _write_transition_marker(
                current_session,
                "resume_handover_out",
                extra={"operation_id": operation_id, "target_session": target_dir},
            )
        try:
            await heartbeat_operation(
                operation_id,
                phase="activate_target",
                message="activating target session context",
                progress=70,
            )
            write_session_dir(target_dir)
            os.environ["WINEBOT_SESSION_DIR"] = target_dir
            os.environ["WINEBOT_SESSION_ID"] = os.path.basename(target_dir)
            os.environ["WINEBOT_USER_DIR"] = user_dir
            _link_profile_checked(user_dir)
            write_session_state(target_dir, SESSION_STATE_ACTIVE)
            await bind_operation_session(operation_id, target_dir)
            append_lifecycle_event(
                target_dir, "session_resumed", "Session resumed via API", source="api"
            )

            if data.restart_wine:
                with contextlib.suppress(Exception):
                    subprocess.Popen(["wine", "explorer"])

            status = "resumed"
            if current_session == target_dir:
                status = "already_active"

            # Update broker
            interactive = os.getenv("MODE", "headless") == "interactive"
            session_control_mode = ControlPolicyMode(read_session_control_mode(target_dir))
            await broker.update_session(
                os.path.basename(target_dir),
                interactive,
                session_control_mode=session_control_mode,
            )
            # Commit the prior owner out of ACTIVE before removing the durable
            # intent. If this write is interrupted, startup replay can finish.
            await heartbeat_operation(operation_id, "commit_handover", "committing session ownership", 90,
                                      event="reconciliation_started")
            if current_session and current_session != target_dir:
                if previous_current_state in (None, SESSION_STATE_ACTIVE):
                    write_session_state(current_session, SESSION_STATE_SUSPENDED)
            # Keep the active-side intent until last: if we die after
            # removing the peer marker, startup can verify converged state
            # and finish active-side cleanup idempotently.
            if current_session and current_session != target_dir:
                _clear_transition_marker(current_session)
            _clear_transition_marker(target_dir)
        except Exception as exc:
            await heartbeat_operation(operation_id, "rollback_handover", "restoring session ownership", 90,
                                      event="reconciliation_started")
            _restore_resume_state(
                previous_session_dir=current_session,
                target_dir=target_dir,
                previous_target_state=previous_target_state,
                previous_current_state=previous_current_state,
            )
            # A first activation has no older owner to compensate to.
            # Retain transaction intent for startup reconciliation rather
            # than silently acknowledging an incomplete operation.
            if not current_session and read_session_dir() == target_dir:
                await fail_operation(
                    operation_id, error="handover requires restart reconciliation"
                )
                raise RuntimeError(
                    "Interrupted session activation requires restart reconciliation"
                ) from exc
            _clear_transition_marker(target_dir)
            if current_session and current_session != target_dir:
                _clear_transition_marker(current_session)
            append_lifecycle_event(
                target_dir,
                "session_resume_rollback",
                "Session resume rolled back after failure",
                source="api",
                extra={"error": str(exc)},
            )
            await fail_operation(operation_id, error=str(exc))
            raise

        payload = {
            "status": status,
            "session_dir": target_dir,
            "session_id": os.path.basename(target_dir),
            "previous_session": current_session,
            "operation_id": operation_id,
        }
        emit_operation_timing(
            target_dir,
            feature="lifecycle",
            capability="session_transition",
            feature_set="session_lifecycle_management",
            operation="session_resume",
            duration_ms=(time.perf_counter() - op_started) * 1000.0,
            result="ok",
            source="api",
            metric_name="lifecycle.session_resume.latency",
            tags={"status": status},
        )
        await heartbeat_operation(operation_id, "handover_complete", "session ownership committed", 95,
                                  event="reconciled")
        await complete_operation(operation_id, result=payload)
        return payload

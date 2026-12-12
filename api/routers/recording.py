import asyncio
import contextlib
import json
import os
import subprocess
import time
import uuid

from fastapi import APIRouter, Body, HTTPException

from api.core import monitor as recording_monitor
from api.core.models import (
    RecorderState,
    RecordingActionResponse,
    RecordingStartModel,
    RecordingStartResponse,
)
from api.core.operations import (
    bind_operation_session,
    complete_operation,
    create_operation,
    current_operation_id,
    fail_operation,
    heartbeat_operation,
    operation_correlation,
    operation_step,
    watch_operation,
)
from api.core.recorder import (
    recorder_lock,
    recorder_running,
    recorder_state,
    write_recorder_state,
)
from api.core.telemetry import emit_operation_timing
from api.utils.config import config
from api.utils.files import (
    enforce_recording_retention,
    ensure_recording_timeline_id,
    ensure_session_subdirs,
    next_segment_index,
    performance_metrics_log_path,
    read_pid,
    read_session_dir,
    read_session_mode,
    read_session_state,
    resolve_session_dir,
    write_recording_artifact_manifest,
    write_session_control_mode,
    write_session_dir,
    write_session_manifest,
    write_session_mode,
    write_session_state,
)
from api.utils.process import ProcessCapacityError, manage_process, run_async_command

router = APIRouter(prefix="/recording", tags=["recording"])


async def _watch_recording_stop(operation_id: str, session_dir: str) -> None:
    def finalized():
        return (not recorder_running(session_dir)
                and not os.path.exists(os.path.join(session_dir, "recorder.pid"))
                and not os.path.exists(os.path.join(session_dir, "recorder.finalization.json")))

    await watch_operation(operation_id, max(5, config.WINEBOT_TIMEOUT_RECORDING_STOP_SECONDS * 4), finalized)

DEFAULT_SESSION_ROOT = "/artifacts/sessions"


def set_manual_pause_lock(session_dir: str, locked: bool) -> None:
    """Compatibility wrapper: no-op if monitor helper is unavailable."""
    maybe_fn = getattr(recording_monitor, "set_manual_pause_lock", None)
    if callable(maybe_fn):
        maybe_fn(session_dir, locked)


def _int_env(name: str, default: int, minimum: int = 0, maximum: int | None = None) -> int:
    raw = os.getenv(name, "").strip()
    try:
        value = int(raw) if raw else default
    except Exception:
        value = default
    value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def _action_response(
    *,
    action: str,
    status: str,
    recording_timeline_id: str | None = None,
    session_dir: str | None = None,
    operation_id: str | None = None,
    converged: bool = True,
    warning: str | None = None,
) -> dict[str, object]:
    """Return a normalized action payload while preserving legacy status values."""
    payload: dict[str, object] = {
        "action": action,
        "status": status,
        "result": "converged" if converged else "accepted",
        "converged": converged,
    }
    if recording_timeline_id:
        payload["recording_timeline_id"] = recording_timeline_id
    if session_dir:
        payload["session_dir"] = session_dir
    if operation_id:
        payload["operation_id"] = operation_id
    if warning:
        payload["warning"] = warning
    return payload


def parse_resolution(screen: str) -> str:
    if not screen:
        return "1920x1080"
    parts = screen.split("x")
    if len(parts) >= 2:
        return f"{parts[0]}x{parts[1]}"
    return screen


def generate_session_id(label: str | None) -> str:
    ts = int(time.time())
    date_prefix = time.strftime("%Y-%m-%d", time.gmtime(ts))
    rand = uuid.uuid4().hex[:6]
    session_id = f"session-{date_prefix}-{ts}-{rand}"
    if label:
        import re

        safe = re.sub(r"[^a-zA-Z0-9._-]+", "-", label).strip("-")
        if safe:
            session_id = f"{session_id}-{safe}"
    return session_id


@router.post("/start", response_model=RecordingStartResponse, response_model_exclude_none=True)
async def start_recording(data: RecordingStartModel | None = Body(default=None)):
    """Start a recording session."""
    op_started = time.perf_counter()
    if os.getenv("WINEBOT_RECORD", "0") != "1":
        raise HTTPException(
            status_code=400, detail="Recording is disabled by configuration."
        )

    session_dir_hint = read_session_dir()
    operation_id = await create_operation(
        "recording_start", session_dir=session_dir_hint, metadata={}
    )
    recording_timeline_id: str | None = None
    async with recorder_lock:
        await heartbeat_operation(operation_id, "prepare_recording", "recorder lock acquired", 15,
                                  event="dispatched")
        if data is None:
            data = RecordingStartModel()
        current_session = read_session_dir()

        if current_session and recorder_running(current_session):
            recording_timeline_id = ensure_recording_timeline_id(current_session)
            if recorder_state(current_session) == RecorderState.PAUSED.value:
                cmd = [
                    "python3",
                    "-m",
                    "automation.recorder",
                    "resume",
                    "--session-dir",
                    current_session,
                ]
                result = await run_async_command(
                    cmd, timeout=config.WINEBOT_TIMEOUT_RECORDING_CONTROL_SECONDS
                )
                if not result["ok"]:
                    await fail_operation(operation_id, error=result.get("stderr") or "resume failed")
                    raise HTTPException(
                        status_code=500,
                        detail=(result["stderr"] or "Failed to resume recorder"),
                    )
                payload = _action_response(
                    action="start",
                    status="resumed",
                    recording_timeline_id=recording_timeline_id,
                    session_dir=current_session,
                    operation_id=operation_id,
                    converged=True,
                )
                set_manual_pause_lock(current_session, False)
                await complete_operation(operation_id, result=payload)
                return payload
            payload = _action_response(
                action="start",
                status="already_recording",
                recording_timeline_id=recording_timeline_id,
                session_dir=current_session,
                operation_id=operation_id,
                converged=True,
            )
            await complete_operation(operation_id, result=payload)
            return payload

        session_dir = None
        if not data.new_session and current_session and os.path.isdir(current_session):
            session_json = os.path.join(current_session, "session.json")
            session_mode = read_session_mode(current_session)
            session_state = read_session_state(current_session)
            if (
                os.path.exists(session_json)
                and not (session_mode == "oneshot" and session_state == "completed")
            ):
                session_dir = current_session

        if session_dir is None:
            session_root = data.session_root or os.getenv(
                "WINEBOT_SESSION_ROOT"
            ) or DEFAULT_SESSION_ROOT
            os.makedirs(str(session_root), exist_ok=True)
            session_id = generate_session_id(data.session_label)
            session_dir = os.path.join(str(session_root), session_id)
            os.makedirs(session_dir, exist_ok=True)
            write_session_dir(session_dir)
            write_session_manifest(session_dir, session_id)
            write_session_mode(session_dir, os.getenv("WINEBOT_SESSION_MODE", "persistent"))
            write_session_control_mode(
                session_dir, os.getenv("WINEBOT_SESSION_CONTROL_MODE", "hybrid")
            )
            ensure_session_subdirs(session_dir)
        else:
            session_id = os.path.basename(session_dir)
            ensure_session_subdirs(session_dir)
        recording_timeline_id = ensure_recording_timeline_id(session_dir)
        write_session_state(session_dir, "active")

        assert isinstance(session_dir, str)
        await bind_operation_session(operation_id, session_dir)
        display = data.display or os.getenv("DISPLAY", ":99")
        screen = data.resolution or os.getenv("SCREEN", "1920x1080")
        resolution = parse_resolution(str(screen))
        fps = data.fps or 30
        segment = next_segment_index(session_dir)
        segment_suffix = f"{segment:03d}"
        output_file = os.path.join(session_dir, f"video_{segment_suffix}.mkv")
        events_file = os.path.join(session_dir, f"events_{segment_suffix}.jsonl")

        cmd = [
            "python3",
            "-m",
            "automation.recorder",
            "start",
            "--session-dir",
            str(session_dir),
            "--display",
            str(display),
            "--resolution",
            str(resolution),
            "--fps",
            str(fps),
            "--segment",
            str(segment),
        ]
        await heartbeat_operation(
            operation_id,
            phase="spawn",
            message="starting recorder process",
            progress=40,
        )
        correlation = operation_correlation()
        proc = subprocess.Popen(cmd, env={
            **os.environ,
            "WINEBOT_CAPTURE_OPERATION_ID": operation_id,
            "WINEBOT_CAPTURE_REQUEST_ID": correlation.get("request_id", ""),
            "WINEBOT_WORK_ID": correlation.get("work_id", operation_id),
        })
        try:
            manage_process(proc)
        except ProcessCapacityError as exc:
            await fail_operation(operation_id, error=str(exc))
            raise HTTPException(status_code=503, detail=str(exc))

        pid = None
        pid_file = os.path.join(session_dir, "recorder.pid")
        for _ in range(10):
            pid = read_pid(pid_file)
            if pid:
                break
            await asyncio.sleep(0.1)

        result = _action_response(
            action="start",
            status="started",
            recording_timeline_id=recording_timeline_id,
            session_dir=session_dir,
            operation_id=operation_id,
            converged=True,
        )
        result.update(
            {
            "session_id": session_id,
            "segment": segment,
            "output_file": output_file,
            "events_file": events_file,
            "display": display,
            "resolution": resolution,
            "fps": fps,
            "recorder_pid": pid,
            }
        )
        set_manual_pause_lock(session_dir, False)
        write_recording_artifact_manifest(session_dir, generated_by_action="start")
        emit_operation_timing(
            session_dir,
            feature="recording",
            capability="start_stop",
            feature_set="recording_and_artifacts",
            operation="api_start",
            duration_ms=(time.perf_counter() - op_started) * 1000.0,
            result="ok",
            source="api",
            metric_name="recording.api_start.latency",
            tags={"status": "started", "segment": segment},
        )
        await complete_operation(operation_id, result=result)
        return result


@router.post("/stop", response_model=RecordingActionResponse, response_model_exclude_none=True)
async def stop_recording_endpoint():
    """Stop the active recording session."""
    op_started = time.perf_counter()
    if os.getenv("WINEBOT_RECORD", "0") != "1":
        raise HTTPException(
            status_code=400, detail="Recording is disabled by configuration."
        )

    operation_id = await create_operation(
        "recording_stop", session_dir=read_session_dir(), metadata={}
    )
    async with recorder_lock:
        await heartbeat_operation(operation_id, "prepare_stop", "recorder lock acquired", 15,
                                  event="dispatched")
        session_dir = read_session_dir()
        recording_timeline_id = (
            ensure_recording_timeline_id(session_dir) if session_dir else None
        )
        if not session_dir:
            payload = _action_response(
                action="stop",
                status="already_stopped",
                recording_timeline_id=recording_timeline_id,
                operation_id=operation_id,
                converged=True,
            )
            await complete_operation(operation_id, result=payload)
            return payload
        if not recorder_running(session_dir):
            write_recorder_state(session_dir, RecorderState.IDLE.value)
            retention_report = enforce_recording_retention(session_dir)
            result = _action_response(
                action="stop",
                status="already_stopped",
                recording_timeline_id=recording_timeline_id,
                session_dir=session_dir,
                operation_id=operation_id,
                converged=True,
            )
            if retention_report.get("deleted"):
                result["retention"] = retention_report
            set_manual_pause_lock(session_dir, False)
            emit_operation_timing(
                session_dir,
                feature="recording",
                capability="start_stop",
                feature_set="recording_and_artifacts",
                operation="api_stop",
                duration_ms=(time.perf_counter() - op_started) * 1000.0,
                result="ok",
                source="api",
                metric_name="recording.api_stop.latency",
                tags={"status": "already_stopped"},
            )
            await complete_operation(operation_id, result=result)
            return result

        write_recorder_state(session_dir, RecorderState.STOPPING.value)
        cmd = [
            "python3",
            "-m",
            "automation.recorder",
            "stop",
            "--session-dir",
            session_dir,
        ]
        stop_cmd_timeout_sec = _int_env(
            "WINEBOT_TIMEOUT_RECORDING_STOP_COMMAND_SECONDS",
            default=min(8, int(config.WINEBOT_TIMEOUT_RECORDING_STOP_SECONDS)),
            minimum=1,
            maximum=max(1, int(config.WINEBOT_TIMEOUT_RECORDING_STOP_SECONDS)),
        )
        result = await run_async_command(cmd, timeout=stop_cmd_timeout_sec)
        await heartbeat_operation(operation_id, "verify_recorder_stop", "verifying recorder process and state", 75,
                                  event="reconciliation_started")
        if not result["ok"]:
            error_text = str(result.get("stderr") or result.get("error") or "").strip()
            lower_error = error_text.lower()
            if "timed out" in lower_error or "timeout" in lower_error:
                # Keep API stop responsive when ffmpeg finalization is still draining.
                if not recorder_running(session_dir):
                    write_recorder_state(session_dir, RecorderState.IDLE.value)
                    retention_report = enforce_recording_retention(session_dir)
                    payload = _action_response(
                        action="stop",
                        status="stopped",
                        recording_timeline_id=recording_timeline_id,
                        session_dir=session_dir,
                        operation_id=operation_id,
                        converged=True,
                        warning=(
                            error_text
                            or "Stop command timed out, but recorder was already down; state reconciled."
                        ),
                    )
                    if retention_report.get("deleted"):
                        payload["retention"] = retention_report
                    set_manual_pause_lock(session_dir, False)
                    write_recording_artifact_manifest(
                        session_dir, generated_by_action="stop_reconciled"
                    )
                    await complete_operation(operation_id, result=payload)
                    return payload
                payload = _action_response(
                    action="stop",
                    status="stop_requested",
                    recording_timeline_id=recording_timeline_id,
                    session_dir=session_dir,
                    operation_id=operation_id,
                    converged=False,
                    warning=(
                        error_text
                        or "Stop command timed out; recorder shutdown still in progress."
                    ),
                )
                write_recording_artifact_manifest(
                    session_dir, generated_by_action="stop_requested"
                )
                await _watch_recording_stop(operation_id, session_dir)
                return payload

            failure_grace_sec = _int_env(
                "WINEBOT_RECORDING_STOP_FAILURE_GRACE_SECONDS",
                default=max(2, int(config.WINEBOT_TIMEOUT_RECORDING_STOP_SECONDS)),
                minimum=1,
                maximum=max(2, int(config.WINEBOT_TIMEOUT_RECORDING_STOP_SECONDS) * 4),
            )
            grace_iters = max(1, int(failure_grace_sec * 5))
            for _ in range(grace_iters):
                if not recorder_running(session_dir):
                    break
                await asyncio.sleep(0.2)

            # Reconcile against process truth to avoid wedging state at "stopping"
            # when stop command times out after signaling recorder shutdown.
            if not recorder_running(session_dir):
                recover_result = await run_async_command(
                    [
                        "python3",
                        "-m",
                        "automation.recorder",
                        "recover",
                        "--session-dir",
                        session_dir,
                    ],
                    timeout=config.WINEBOT_TIMEOUT_RECORDING_STOP_SECONDS,
                )
                write_recorder_state(session_dir, RecorderState.IDLE.value)
                retention_report = enforce_recording_retention(session_dir)
                payload = _action_response(
                    action="stop",
                    status="stopped",
                    recording_timeline_id=recording_timeline_id,
                    session_dir=session_dir,
                    operation_id=operation_id,
                    converged=True,
                    warning=(
                        error_text
                        or recover_result.get("stderr")
                        or recover_result.get("error")
                        or "Stop command failed but recorder was already down; state reconciled."
                    ),
                )
                if retention_report.get("deleted"):
                    payload["retention"] = retention_report
                set_manual_pause_lock(session_dir, False)
                write_recording_artifact_manifest(
                    session_dir, generated_by_action="stop_reconciled"
                )
                emit_operation_timing(
                    session_dir,
                    feature="recording",
                    capability="start_stop",
                    feature_set="recording_and_artifacts",
                    operation="api_stop",
                    duration_ms=(time.perf_counter() - op_started) * 1000.0,
                    result="ok",
                    source="api",
                    metric_name="recording.api_stop.latency",
                    tags={"status": "stopped_reconciled"},
                )
                await complete_operation(operation_id, result=payload)
                return payload

            await fail_operation(
                operation_id, error=(error_text or "Failed to stop recorder")
            )
            raise HTTPException(
                status_code=500, detail=(error_text or "Failed to stop recorder")
            )

        # Keep API stop responsive; finalization can continue asynchronously.
        sync_wait_sec = _int_env(
            "WINEBOT_RECORDING_STOP_SYNC_WAIT_SECONDS",
            default=3,
            minimum=1,
            maximum=max(1, int(config.WINEBOT_TIMEOUT_RECORDING_STOP_SECONDS)),
        )
        settle_iters = max(1, int(sync_wait_sec * 5))
        stopped = False
        for _ in range(settle_iters):
            if not recorder_running(session_dir):
                write_recorder_state(session_dir, RecorderState.IDLE.value)
                stopped = True
                break
            await asyncio.sleep(0.2)
        if not stopped:
            result = _action_response(
                action="stop",
                status="stop_requested",
                recording_timeline_id=recording_timeline_id,
                session_dir=session_dir,
                operation_id=operation_id,
                converged=False,
                warning="Recorder stop requested; finalization still in progress.",
            )
            write_recording_artifact_manifest(
                session_dir, generated_by_action="stop_requested"
            )
            await _watch_recording_stop(operation_id, session_dir)
            return result

        retention_report = enforce_recording_retention(session_dir)
        result = _action_response(
            action="stop",
            status="stopped",
            recording_timeline_id=recording_timeline_id,
            session_dir=session_dir,
            operation_id=operation_id,
            converged=True,
        )
        if retention_report.get("deleted"):
            result["retention"] = retention_report
        set_manual_pause_lock(session_dir, False)
        write_recording_artifact_manifest(session_dir, generated_by_action="stop")
        emit_operation_timing(
            session_dir,
            feature="recording",
            capability="start_stop",
            feature_set="recording_and_artifacts",
            operation="api_stop",
            duration_ms=(time.perf_counter() - op_started) * 1000.0,
            result="ok",
            source="api",
            metric_name="recording.api_stop.latency",
            tags={"status": "stopped"},
        )
        await complete_operation(operation_id, result=result)
        return result


@router.post("/pause", response_model=RecordingActionResponse, response_model_exclude_none=True)
async def pause_recording():
    """Pause the active recording session."""
    op_started = time.perf_counter()
    if os.getenv("WINEBOT_RECORD", "0") != "1":
        raise HTTPException(
            status_code=400, detail="Recording is disabled by configuration."
        )

    async with recorder_lock:
        await operation_step("pause_recorder", 20, event="dispatched")
        session_dir = read_session_dir()
        recording_timeline_id = (
            ensure_recording_timeline_id(session_dir) if session_dir else None
        )
        if not session_dir:
            return _action_response(
                action="pause",
                status=RecorderState.IDLE.value,
                recording_timeline_id=recording_timeline_id,
                converged=True,
            )
        if not recorder_running(session_dir):
            result = _action_response(
                action="pause",
                status="already_paused",
                recording_timeline_id=recording_timeline_id,
                session_dir=session_dir,
                converged=True,
            )
            emit_operation_timing(
                session_dir,
                feature="recording",
                capability="pause_resume",
                feature_set="recording_and_artifacts",
                operation="api_pause",
                duration_ms=(time.perf_counter() - op_started) * 1000.0,
                result="ok",
                source="api",
                metric_name="recording.api_pause.latency",
                tags={"status": "already_paused", "reason": "not_running"},
            )
            return result
        if recorder_state(session_dir) == RecorderState.PAUSED.value:
            result = _action_response(
                action="pause",
                status="already_paused",
                recording_timeline_id=recording_timeline_id,
                session_dir=session_dir,
                converged=True,
            )
            emit_operation_timing(
                session_dir,
                feature="recording",
                capability="pause_resume",
                feature_set="recording_and_artifacts",
                operation="api_pause",
                duration_ms=(time.perf_counter() - op_started) * 1000.0,
                result="ok",
                source="api",
                metric_name="recording.api_pause.latency",
                tags={"status": "already_paused", "reason": "already_paused"},
            )
            return result
        cmd = [
            "python3",
            "-m",
            "automation.recorder",
            "pause",
            "--session-dir",
            session_dir,
        ]
        # Acquire manual pause lock before signaling pause to prevent monitor auto-resume races.
        set_manual_pause_lock(session_dir, True)
        result = await run_async_command(
            cmd, timeout=config.WINEBOT_TIMEOUT_RECORDING_CONTROL_SECONDS
        )
        if not result["ok"]:
            # If pause command races with recorder state transition, treat desired
            # target as converging instead of surfacing a hard API failure.
            current_state = recorder_state(session_dir)
            if current_state == RecorderState.PAUSED.value or not recorder_running(session_dir):
                result = {"ok": True, "stdout": "", "stderr": ""}
            else:
                retry = await run_async_command(
                    cmd, timeout=config.WINEBOT_TIMEOUT_RECORDING_CONTROL_SECONDS
                )
                if retry.get("ok"):
                    result = {"ok": True, "stdout": "", "stderr": ""}
                else:
                    raise HTTPException(
                        status_code=500,
                        detail=(retry.get("stderr") or result.get("stderr") or "Failed to pause recorder"),
                    )
        settle_seconds = float(getattr(config, "WINEBOT_RECORDING_STATE_SETTLE_SECONDS", 2.0))
        settle_iters = max(1, int(settle_seconds * 5))
        paused = False
        for _attempt in range(2):
            for _ in range(settle_iters):
                if recorder_state(session_dir) == RecorderState.PAUSED.value:
                    paused = True
                    break
                await asyncio.sleep(0.2)
            if paused:
                break
            # Retry a single time if pause signal was acknowledged but state lagged.
            retry = await run_async_command(
                cmd, timeout=config.WINEBOT_TIMEOUT_RECORDING_CONTROL_SECONDS
            )
            if not retry.get("ok"):
                break
        result = _action_response(
            action="pause",
            status="paused",
            recording_timeline_id=recording_timeline_id,
            session_dir=session_dir,
            converged=True,
        )
        if not paused:
            set_manual_pause_lock(session_dir, False)
            raise HTTPException(
                status_code=504,
                detail="Recorder did not enter paused state before timeout",
            )
        emit_operation_timing(
            session_dir,
            feature="recording",
            capability="pause_resume",
            feature_set="recording_and_artifacts",
            operation="api_pause",
            duration_ms=(time.perf_counter() - op_started) * 1000.0,
            result="ok",
            source="api",
            metric_name="recording.api_pause.latency",
            tags={"status": "paused"},
        )
        return result


@router.post("/resume", response_model=RecordingActionResponse, response_model_exclude_none=True)
async def resume_recording():
    """Resume the active recording session."""
    op_started = time.perf_counter()
    if os.getenv("WINEBOT_RECORD", "0") != "1":
        raise HTTPException(
            status_code=400, detail="Recording is disabled by configuration."
        )

    async with recorder_lock:
        await operation_step("resume_recorder", 20, event="dispatched")
        session_dir = read_session_dir()
        recording_timeline_id = (
            ensure_recording_timeline_id(session_dir) if session_dir else None
        )
        if not session_dir:
            return _action_response(
                action="resume",
                status=RecorderState.IDLE.value,
                recording_timeline_id=recording_timeline_id,
                converged=True,
            )
        if not recorder_running(session_dir):
            result = _action_response(
                action="resume",
                status=RecorderState.IDLE.value,
                recording_timeline_id=recording_timeline_id,
                session_dir=session_dir,
                converged=True,
            )
            emit_operation_timing(
                session_dir,
                feature="recording",
                capability="pause_resume",
                feature_set="recording_and_artifacts",
                operation="api_resume",
                duration_ms=(time.perf_counter() - op_started) * 1000.0,
                result="ok",
                source="api",
                metric_name="recording.api_resume.latency",
                tags={"status": RecorderState.IDLE.value, "reason": "not_running"},
            )
            return result
        if recorder_state(session_dir) != RecorderState.PAUSED.value:
            result = _action_response(
                action="resume",
                status="already_recording",
                recording_timeline_id=recording_timeline_id,
                session_dir=session_dir,
                converged=True,
            )
            emit_operation_timing(
                session_dir,
                feature="recording",
                capability="pause_resume",
                feature_set="recording_and_artifacts",
                operation="api_resume",
                duration_ms=(time.perf_counter() - op_started) * 1000.0,
                result="ok",
                source="api",
                metric_name="recording.api_resume.latency",
                tags={"status": "already_recording"},
            )
            return result
        cmd = [
            "python3",
            "-m",
            "automation.recorder",
            "resume",
            "--session-dir",
            session_dir,
        ]
        result = await run_async_command(
            cmd, timeout=config.WINEBOT_TIMEOUT_RECORDING_CONTROL_SECONDS
        )
        if not result["ok"]:
            # Handle race where resume target is already reached.
            current_state = recorder_state(session_dir)
            if current_state != RecorderState.PAUSED.value and recorder_running(session_dir):
                result = {"ok": True, "stdout": "", "stderr": ""}
            else:
                raise HTTPException(
                    status_code=500,
                    detail=(result["stderr"] or "Failed to resume recorder"),
                )
        settle_seconds = float(getattr(config, "WINEBOT_RECORDING_STATE_SETTLE_SECONDS", 2.0))
        settle_iters = max(1, int(settle_seconds * 5))
        resumed = False
        for _attempt in range(2):
            for _ in range(settle_iters):
                current_state = recorder_state(session_dir)
                if current_state != RecorderState.PAUSED.value and recorder_running(session_dir):
                    resumed = True
                    break
                await asyncio.sleep(0.2)
            if resumed:
                break
            retry = await run_async_command(
                cmd, timeout=config.WINEBOT_TIMEOUT_RECORDING_CONTROL_SECONDS
            )
            if not retry.get("ok"):
                break
        result = _action_response(
            action="resume",
            status="resumed",
            recording_timeline_id=recording_timeline_id,
            session_dir=session_dir,
            converged=True,
        )
        set_manual_pause_lock(session_dir, False)
        if not resumed:
            result["status"] = "resume_requested"
            result["result"] = "accepted"
            result["converged"] = False
            result["warning"] = "Resume requested; recorder state convergence pending."
            if operation_id := current_operation_id():
                await watch_operation(
                    operation_id, max(1, config.WINEBOT_TIMEOUT_RECORDING_CONTROL_SECONDS),
                    lambda: recorder_running(session_dir)
                    and recorder_state(session_dir) == RecorderState.RECORDING.value,
                )
        emit_operation_timing(
            session_dir,
            feature="recording",
            capability="pause_resume",
            feature_set="recording_and_artifacts",
            operation="api_resume",
            duration_ms=(time.perf_counter() - op_started) * 1000.0,
            result="ok",
            source="api",
            metric_name="recording.api_resume.latency",
            tags={"status": "resumed"},
        )
        return result


@router.get("/perf/summary")
def recording_performance_summary(
    session_id: str | None = None,
    session_dir: str | None = None,
    session_root: str | None = None,
):
    target_dir: str | None = None
    if session_id or session_dir:
        target_dir = resolve_session_dir(session_id, session_dir, session_root)
        if not os.path.isdir(target_dir):
            raise HTTPException(status_code=404, detail="Session directory not found")
    else:
        target_dir = read_session_dir()
    if not target_dir:
        return {"session_dir": None, "metrics": {}}

    log_path = performance_metrics_log_path(target_dir)
    if not os.path.exists(log_path):
        return {"session_dir": target_dir, "log_path": log_path, "metrics": {}}

    def summarize(values):
        vals = sorted(values)
        n = len(vals)
        if n == 0:
            return {}

        def pct(p):
            idx = int(round((n - 1) * p))
            return vals[idx]

        return {
            "count": n,
            "min_ms": round(vals[0], 3),
            "mean_ms": round(sum(vals) / n, 3),
            "p50_ms": round(pct(0.50), 3),
            "p90_ms": round(pct(0.90), 3),
            "p95_ms": round(pct(0.95), 3),
            "p99_ms": round(pct(0.99), 3),
            "max_ms": round(vals[-1], 3),
        }

    metrics: dict[str, list[float]] = {}
    line_count = 0
    parse_errors = 0
    try:
        with open(log_path, encoding="utf-8") as handle:
            for raw in handle:
                line_count += 1
                line = raw.strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except Exception:
                    parse_errors += 1
                    continue
                if payload.get("event") != "performance_metric":
                    continue
                metric = str(payload.get("metric", "")).strip()
                if not metric:
                    continue
                value = payload.get("value_ms")
                try:
                    value_f = float(value)
                except Exception:
                    continue
                metrics.setdefault(metric, []).append(value_f)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to read metrics: {exc}")

    summary = {name: summarize(values) for name, values in metrics.items() if values}
    return {
        "session_dir": target_dir,
        "log_path": log_path,
        "lines_read": line_count,
        "parse_errors": parse_errors,
        "metrics": summary,
    }


@router.get("/health")
def recording_health():
    """Health check for the background recorder process.

    Returns recorder status, PID, video stats, and uptime.
    Used by compose health checks and sidecar monitoring (winebot-cv).
    """
    from api.utils.files import read_pid as _read_pid
    from api.utils.files import recorder_running, recorder_state

    session_dir = read_session_dir()
    enabled = os.getenv("WINEBOT_RECORD", "0") == "1"

    if not enabled:
        return {"status": "disabled", "running": False, "message": "Recording disabled by config"}

    if not session_dir or not os.path.isdir(session_dir):
        return {"status": "idle", "running": False, "message": "No active session"}

    running = recorder_running(session_dir)
    state = recorder_state(session_dir)
    pid = _read_pid(session_dir)

    # Find video file info
    video_info = {}
    import glob
    video_files = sorted(glob.glob(os.path.join(session_dir, "video_001*.mkv")))
    if video_files:
        latest = max(video_files, key=os.path.getmtime)
        try:
            stat = os.stat(latest)
            video_info = {
                "video_path": latest,
                "size_bytes": stat.st_size,
                "last_modified_s": int(stat.st_mtime),
            }
            # Estimate frames from duration via ffprobe if available
            import subprocess
            try:
                result = subprocess.run(
                    ["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
                     "-of", "csv=p=0", latest],
                    capture_output=True, text=True, timeout=5,
                )
                duration_s = float(result.stdout.strip() or 0)
                video_info["duration_s"] = round(duration_s, 1)
                # Estimate frames at 30fps
                video_info["estimated_frames"] = int(duration_s * 30)
            except Exception:
                pass
        except Exception:
            pass

    # Calculate uptime from recorder.state file
    uptime_s = 0
    state_path = os.path.join(session_dir, "recorder.state")
    if os.path.exists(state_path):
        with contextlib.suppress(Exception):
            uptime_s = int(time.time() - os.path.getmtime(state_path))

    return {
        "status": state if running else "idle",
        "running": running,
        "pid": pid,
        "uptime_s": uptime_s,
        "session_dir": session_dir,
        "video": video_info if video_info else None,
    }

"""Correlated API operation status and bounded local event history."""
from __future__ import annotations

import asyncio
import copy
import os
import re
import socket
import time
import uuid
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from subprocess import Popen
from typing import Any

from api.core.operation_journal import journal
from api.core.versioning import EVENT_SCHEMA_VERSION
from api.utils.config import config
from api.utils.logging import logger

_OPERATION_ID = re.compile(r"op-[0-9a-f]{12}")
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}")
_HOSTNAME = socket.gethostname()
_RUNTIME_ID = _HOSTNAME[:12] if re.fullmatch(r"(?:[0-9a-f]{12}|[0-9a-f]{64})", _HOSTNAME) else None
_EVENT_LIMIT = 200
# Leave executor capacity available for journal writes and other runtime work.
_MAX_IN_FLIGHT_OBSERVATIONS = 4
_OBSERVATION_INTERVAL = 1.0
_lock = asyncio.Lock()
_ops: dict[str, dict[str, Any]] = {}
_detached: dict[str, Popen] = {}
_observations: dict[str, _Observation] = {}
_heartbeats_due: dict[str, float] = {}

# Fixed route names keep user paths and query strings out of the event stream.
TRACKED_ROUTES = {
    "/apps/run": "app_run",
    "/run/ahk": "run_ahk",
    "/run/autoit": "run_autoit",
    "/run/python": "run_python",
    "/recording/start": "recording_start",
    "/recording/stop": "recording_stop",
    "/recording/pause": "recording_pause",
    "/recording/resume": "recording_resume",
    "/sessions/suspend": "session_suspend",
    "/sessions/resume": "session_resume",
    "/lifecycle/shutdown": "lifecycle_shutdown",
    "/lifecycle/cancel": "lifecycle_cancel",
    "/lifecycle/reset_workspace": "workspace_reset",
}


@dataclass
class OperationRequest:
    kind: str
    request_id: str
    work_id: str
    operation_id: str | None = None
    claimed: bool = False
    deferred: bool = False


@dataclass(frozen=True)
class ObservationFailure:
    reason: str


@dataclass
class _Observation:
    deadline: float
    converged: Callable[[], bool | ObservationFailure]
    next_attempt: float = 0.0


request_operation: ContextVar[OperationRequest | None] = ContextVar("request_operation", default=None)


def correlation_id(value: str | None) -> str | None:
    return value if isinstance(value, str) and _LABEL.fullmatch(value) else None


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _now_epoch_ms() -> int:
    return time.time_ns() // 1_000_000


def _touch(item: dict[str, Any], *, heartbeat: bool = True) -> None:
    stamp, epoch_ms = _now_iso(), _now_epoch_ms()
    item.update(updated_at=stamp, updated_epoch_ms=epoch_ms)
    if heartbeat:
        item.update(heartbeat_at=stamp, heartbeat_epoch_ms=epoch_ms)
        _heartbeats_due[item["operation_id"]] = time.monotonic() + config.WINEBOT_OPERATION_HEARTBEAT_SECONDS


def _event(item: dict[str, Any], event: str, phase: str, *, status_code: int | None = None) -> None:
    if config.WINEBOT_OPERATION_EVENT_LEVEL == "summary" and event in {"heartbeat", "phase"}:
        return
    item["last_event_sequence"] += 1
    entry = {
        "sequence": item["last_event_sequence"],
        "timestamp": _now_iso(),
        "timestamp_epoch_ms": _now_epoch_ms(),
        "event": event,
        "phase": phase,
        "status": item["status"],
        "progress": item["progress"],
        "session_id": item["session_id"],
    }
    if status_code is not None:
        entry["http_status"] = status_code
    if "capture_id" in item:
        entry["capture_id"] = item["capture_id"]
    events = item["events"]
    events.append(entry)
    if len(events) > _EVENT_LIMIT:
        # Keep admission and phase evidence when old repetitive heartbeats can be dropped.
        removable = next((i for i, old in enumerate(events[:-1]) if old["event"] == "heartbeat"), 0)
        events.pop(removable)
        item["dropped_events"] += 1
    if config.WINEBOT_OPERATION_EVENT_LEVEL == "debug":
        logger.info("operation id=%s kind=%s work_id=%s event=%s phase=%s status=%s sequence=%s",
                    item["operation_id"], item["kind"], item["work_id"], event, phase,
                    entry["status"], entry["sequence"])


async def _write_locked(item: dict[str, Any]) -> None:
    # Cancellation does not stop filesystem work already running in a thread.
    # Keep the operation lock until the write settles so snapshots commit in order.
    write = asyncio.get_running_loop().run_in_executor(None, journal.write, item)
    cancellation = None
    while not write.done():
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError as exc:
            cancellation = exc
    write.result()
    if cancellation is not None:
        raise cancellation


async def _prune_locked() -> None:
    cutoff = _now_epoch_ms() - max(60, config.WINEBOT_OPERATION_RECORD_TTL_SECONDS) * 1000
    completed = sorted((item["updated_epoch_ms"], op_id) for op_id, item in _ops.items()
                       if item["status"] != "running")
    excess = max(0, len(_ops) - max(10, config.WINEBOT_MAX_OPERATION_RECORDS))
    for index, (updated_ms, op_id) in enumerate(completed):
        if index >= excess and updated_ms >= cutoff:
            break
        _ops.pop(op_id, None)
        await asyncio.to_thread(journal.remove, op_id)


async def _new_operation(kind: str, session_dir: str | None, context: OperationRequest | None) -> str:
    op_id = f"op-{uuid.uuid4().hex[:12]}"
    async with _lock:
        item: dict[str, Any] = {
            "operation_id": op_id,
            "kind": kind,
            "status": "running",
            "session_dir": session_dir,
            "session_id": correlation_id(os.path.basename(os.path.normpath(session_dir))) if session_dir else None,
            "request_id": context.request_id if context else None,
            "runtime_id": _RUNTIME_ID,
            "work_id": context.work_id if context else op_id,
            "parent_operation_id": context.operation_id if context else None,
            "created_at": _now_iso(),
            "progress": 0,
            "phase": "admission",
            "message": "started",
            "error": "",
            "result": {},
            "phases": [],
            "events": [],
            "last_event_sequence": 0,
            "dropped_events": 0,
        }
        _touch(item)
        _event(item, "admitted", "admission")
        _ops[op_id] = item
        await _write_locked(item)
        await _prune_locked()
    return op_id


async def admit_request(session_dir: str | None) -> None:
    context = request_operation.get()
    if context is not None and context.operation_id is None:
        context.operation_id = await _new_operation(context.kind, session_dir, context)


async def create_operation(
    kind: str,
    session_dir: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> str:
    context = request_operation.get()
    if context and context.kind == kind and context.operation_id and not context.claimed:
        operation_id = context.operation_id
        context.claimed = True
    else:
        operation_id = await _new_operation(kind, session_dir, context)
    if metadata:
        async with _lock:
            _ops[operation_id]["metadata"] = dict(metadata)
    return operation_id


async def heartbeat_operation(
    operation_id: str,
    phase: str,
    message: str,
    progress: int,
    extra: dict[str, Any] | None = None,
    *,
    event: str = "phase",
    capture_id: str | None = None,
) -> None:
    progress = max(0, min(100, int(progress)))
    async with _lock:
        item = _ops.get(operation_id)
        if not item or item["status"] != "running":
            return
        _touch(item)
        item.update(progress=progress, message=message, phase=phase)
        if capture_id:
            item["capture_id"] = capture_id
        phase_entry: dict[str, Any] = {
            "phase": phase, "status": "running", "message": message,
            "timestamp": item["updated_at"], "progress": progress,
        }
        if extra:
            phase_entry["extra"] = dict(extra)
        phases = item["phases"]
        phases.append(phase_entry)
        if len(phases) > _EVENT_LIMIT:
            del phases[:-_EVENT_LIMIT]
        _event(item, event, phase)
        await _write_locked(item)


async def operation_step(
    phase: str, progress: int, *, event: str = "phase", capture_id: str | None = None,
) -> None:
    context = request_operation.get()
    if context and context.operation_id:
        await heartbeat_operation(context.operation_id, phase, phase.replace("_", " "), progress,
                                  event=event, capture_id=capture_id)


def current_operation_id() -> str | None:
    context = request_operation.get()
    return context.operation_id if context else None


def operation_correlation() -> dict[str, str]:
    context = request_operation.get()
    if not context or not context.operation_id:
        return {}
    return {"operation_id": context.operation_id, "work_id": context.work_id, "request_id": context.request_id}


async def bind_operation_session(operation_id: str | None, session_dir: str) -> None:
    async with _lock:
        item = _ops.get(operation_id) if operation_id else None
        if item and item["status"] == "running":
            item["session_id"] = correlation_id(os.path.basename(os.path.normpath(session_dir)))


def defer_request_operation(operation_id: str) -> None:
    context = request_operation.get()
    if context and context.operation_id == operation_id:
        context.deferred = True


async def watch_detached_operation(process: Popen) -> None:
    context = request_operation.get()
    if context and context.operation_id:
        async with _lock:
            _detached[context.operation_id] = process
            context.deferred = True


async def watch_operation(
    operation_id: str, timeout: int, converged: Callable[[], bool | ObservationFailure],
) -> None:
    defer_request_operation(operation_id)
    await heartbeat_operation(operation_id, "reconciliation", "awaiting observed outcome", 85,
                              event="reconciliation_started")
    async with _lock:
        if operation_id in _ops and _ops[operation_id]["status"] == "running":
            _observations[operation_id] = _Observation(time.monotonic() + timeout, converged)


async def _finish_locked(item, status, event, *, status_code=None, error="", result=None) -> None:
    item["status"] = status
    item["message"] = "completed" if status == "succeeded" else event
    item["error"] = error
    if status == "succeeded":
        item["progress"] = 100
    if result is not None:
        item["result"] = result
    _touch(item)
    _event(item, event, item["phase"], status_code=status_code)
    _detached.pop(item["operation_id"], None)
    _observations.pop(item["operation_id"], None)
    _heartbeats_due.pop(item["operation_id"], None)
    await _write_locked(item)


async def complete_operation(operation_id: str, result: dict[str, Any] | None = None) -> None:
    async with _lock:
        item = _ops.get(operation_id)
        if item and item["status"] == "running":
            event = "cancelled" if result and result.get("status") == "cancelled" else "completed"
            await _finish_locked(item, "succeeded", event, result=result)


async def fail_operation(operation_id: str, error: str, result: dict[str, Any] | None = None) -> None:
    async with _lock:
        item = _ops.get(operation_id)
        if item and item["status"] == "running":
            await _finish_locked(item, "failed", "failed", error=(error or "").strip(), result=result)


async def finish_request(context: OperationRequest | None, status_code: int) -> None:
    if context is None:
        return
    if not context.operation_id:
        logger.info("operation request id=%s kind=%s admission_http_status=%s",
                    context.request_id, context.kind, status_code)
        return
    if context.deferred:
        return
    async with _lock:
        item = _ops.get(context.operation_id)
        if item and item["status"] == "running":
            if status_code < 400:
                await _finish_locked(item, "succeeded", "completed", status_code=status_code)
            else:
                event = "rejected" if item["phase"] == "admission" and status_code < 500 else "failed"
                await _finish_locked(item, "failed", event, status_code=status_code, error=f"HTTP {status_code}")


async def reconcile_operation(operation_id: str | None, event: str) -> None:
    if not operation_id or not _OPERATION_ID.fullmatch(operation_id):
        return
    async with _lock:
        item = _ops.get(operation_id)
        if item:
            _touch(item, heartbeat=False)
            _event(item, event, "reconciliation")
            await _write_locked(item)


async def restore_operations() -> None:
    async with _lock:
        for item in await asyncio.to_thread(journal.load):
            op_id = item["operation_id"]
            if op_id in _ops:
                continue
            _ops[op_id] = item
            if item["status"] == "running":
                await _finish_locked(item, "failed", "interrupted", error="API process restarted")
        await _prune_locked()


def _sample_observation(
    converged: Callable[[], bool | ObservationFailure], deadline: float,
) -> tuple[float, bool | ObservationFailure]:
    started = time.monotonic()
    if started >= deadline:
        return started, False
    try:
        result = converged()
    except OSError:
        result = False
    except Exception:
        result = ObservationFailure("Unable to observe outcome")
    return time.monotonic(), result


async def operation_heartbeat_task() -> None:
    """Observe registered work and detached child exit without guessing progress."""
    loop = asyncio.get_running_loop()
    in_flight: dict[str, tuple[_Observation, asyncio.Future[tuple[float, bool | ObservationFailure]]]] = {}
    while True:
        seconds = config.WINEBOT_OPERATION_HEARTBEAT_SECONDS
        interval: float = min(1, seconds) if seconds else 1
        async with _lock:
            for op_id, proc in list(_detached.items()):
                code = proc.poll()
                if code is not None:
                    await _finish_locked(_ops[op_id], "succeeded" if code == 0 else "failed",
                                         "completed" if code == 0 else "failed",
                                         result={"exit_code": code})
            for op_id, (observation, job) in list(in_flight.items()):
                # Timed-out work may still occupy a thread. Count it until it exits.
                if not job.done():
                    continue
                del in_flight[op_id]
                observed_at, result = job.result()
                if _observations.get(op_id) is not observation or observed_at >= observation.deadline:
                    continue
                if isinstance(result, ObservationFailure):
                    await _finish_locked(_ops[op_id], "failed", "reconciliation_failed", error=result.reason)
                elif result:
                    await _finish_locked(_ops[op_id], "succeeded", "reconciled")
            for op_id, observation in list(_observations.items()):
                now = time.monotonic()
                if now >= observation.deadline:
                    await _finish_locked(_ops[op_id], "failed", "reconciliation_timeout",
                                         error="Outcome did not converge before the observation deadline")
                    continue
                if (op_id not in in_flight and len(in_flight) < _MAX_IN_FLIGHT_OBSERVATIONS
                        and now >= observation.next_attempt):
                    observation.next_attempt = now + _OBSERVATION_INTERVAL
                    job = loop.run_in_executor(None, _sample_observation, observation.converged, observation.deadline)
                    in_flight[op_id] = observation, job
                interval = min(interval, max(0.0, observation.deadline - time.monotonic()))
            if seconds:
                now = time.monotonic()
                for op_id in list(_heartbeats_due):
                    item = _ops[op_id]
                    if _heartbeats_due[op_id] <= now:
                        _touch(item)
                        _event(item, "heartbeat", item["phase"])
                        await _write_locked(item)
        if in_flight:
            await asyncio.wait([job for _, job in in_flight.values()], timeout=interval,
                               return_when=asyncio.FIRST_COMPLETED)
        else:
            await asyncio.sleep(interval)


def _status(item: dict[str, Any]) -> dict[str, Any]:
    return copy.deepcopy({key: value for key, value in item.items() if key != "events"})


async def get_operation(operation_id: str) -> dict[str, Any] | None:
    async with _lock:
        item = _ops.get(operation_id)
        return _status(item) if item else None


async def get_operation_events(operation_id: str, after: int, limit: int) -> dict[str, Any] | None:
    async with _lock:
        item = _ops.get(operation_id)
        if not item:
            return None
        return {
            "schema_version": EVENT_SCHEMA_VERSION,
            "operation_id": operation_id,
            "work_id": item["work_id"],
            "request_id": item["request_id"],
            "runtime_id": item["runtime_id"],
            "last_event_sequence": item["last_event_sequence"],
            "dropped_events": item["dropped_events"],
            "events": [dict(event) for event in item["events"] if event["sequence"] > after][:limit],
        }


async def list_operations(limit: int = 50, work_id: str | None = None) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 500))
    async with _lock:
        items = sorted((item for item in _ops.values() if work_id is None or item["work_id"] == work_id),
                       key=lambda item: item["updated_epoch_ms"], reverse=True)
        return [_status(item) for item in items[:limit]]

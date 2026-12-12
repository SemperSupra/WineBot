import asyncio
import json
import os
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from api import server
from api.core import operations
from api.core.operation_journal import OperationJournal
from api.routers import automation, lifecycle
from api.utils.files import append_lifecycle_event


@pytest.fixture
def operation_runtime(monkeypatch, tmp_path):
    monkeypatch.setattr(operations, "journal", OperationJournal(tmp_path / "operations"))
    monkeypatch.setattr(operations, "_ops", {})
    monkeypatch.setattr(operations, "_detached", {})
    monkeypatch.setattr(operations, "_observations", {})
    monkeypatch.setattr(operations, "_heartbeats_due", {})
    monkeypatch.setattr(operations, "_lock", asyncio.Lock())
    monkeypatch.setattr(operations.config, "WINEBOT_OPERATION_HEARTBEAT_SECONDS", 1)
    monkeypatch.setattr(operations.config, "WINEBOT_OPERATION_EVENT_LEVEL", "standard")
    session = tmp_path / "session-eventing"
    session.mkdir()
    monkeypatch.setattr(server, "read_session_dir", lambda: str(session))
    monkeypatch.setattr(server, "_prepare_runtime", AsyncMock())
    monkeypatch.setattr(server, "write_instance_state", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(server.discovery_manager, "stop", lambda: None)
    monkeypatch.setattr(automation, "read_session_dir", lambda: str(session))
    monkeypatch.setattr(automation.broker, "check_access", AsyncMock(return_value=True))
    monkeypatch.setattr(automation.broker, "report_agent_activity", AsyncMock())
    monkeypatch.setenv("API_TOKEN", "synthetic-operation-writer")
    monkeypatch.setenv("API_READONLY_TOKEN", "synthetic-operation-observer")
    return session


def wait_for(predicate, seconds=6):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("Operation state did not converge")


def test_http_operation_heartbeats_while_a_command_is_blocked(operation_runtime, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    writer = {"X-API-Key": "synthetic-operation-writer", "X-WineBot-Work-ID": "dispatch-42"}
    observer = {"X-API-Key": "synthetic-operation-observer"}

    def command(_cmd, timeout):
        assert timeout > 0
        append_lifecycle_event(str(operation_runtime), "synthetic_command", "fixture")
        entered.set()
        assert release.wait(8)
        return {"ok": True, "stdout": "synthetic-private-output", "stderr": ""}

    monkeypatch.setattr(automation, "safe_command", command)
    with TestClient(server.app) as client, ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(client.post, "/run/python", headers=writer,
                             json={"script": "# synthetic-private-input"})
        try:
            assert entered.wait(5)
            listed = client.get("/operations?work_id=dispatch-42", headers=observer).json()["operations"]
            assert len(listed) == 1 and listed[0]["status"] == "running"
            op_id = listed[0]["operation_id"]
            earlier = listed[0]["heartbeat_epoch_ms"]

            def heartbeat():
                result = client.get(f"/operations/{op_id}/events", headers=observer).json()
                return next((event for event in result["events"] if event["event"] == "heartbeat"), None)

            latest = wait_for(heartbeat)
            assert latest["timestamp_epoch_ms"] > earlier
            assert latest["phase"] == "execute_command" and latest["status"] == "running"
            assert not future.done()
        finally:
            release.set()
        response = future.result(timeout=6)
        assert response.status_code == 200 and response.headers["X-WineBot-Operation-ID"] == op_id
        assert response.headers["X-WineBot-Work-ID"] == "dispatch-42"
        events = client.get(f"/operations/{op_id}/events", headers=observer).json()
        assert events["request_id"] == response.headers["X-Request-ID"]
        assert events["events"][-1]["event"] == "completed"
        assert events["events"][0]["event"] == "admitted"
        assert client.get(f"/operations/{op_id}/events?after={latest['sequence']}",
                          headers=observer).json()["events"][0]["sequence"] > latest["sequence"]
    logged = [json.loads(line) for line in (operation_runtime / "logs/lifecycle.jsonl").read_text().splitlines()]
    existing = next(event for event in logged if event["kind"] == "synthetic_command")
    assert existing["operation_id"] == op_id and existing["request_id"] == events["request_id"]
    disk = (operations.journal.path / f"{op_id}.json").read_text()
    assert "synthetic-private" not in disk and "synthetic-operation-writer" not in disk


def test_rejected_operation_has_admission_and_no_dispatch(operation_runtime, monkeypatch):
    monkeypatch.setattr(automation.broker, "check_access", AsyncMock(return_value=False))
    with TestClient(server.app) as client:
        observer = {"X-API-Key": "synthetic-operation-observer"}
        denied = client.post("/run/python", headers=observer, json={"script": "fixture"})
        assert denied.status_code == 403 and "X-WineBot-Operation-ID" not in denied.headers
        response = client.post("/run/python", headers={"X-API-Key": "synthetic-operation-writer"},
                               json={"script": "fixture"})
        assert response.status_code == 423
        op_id = response.headers["X-WineBot-Operation-ID"]
        events = client.get(f"/operations/{op_id}/events", headers=observer).json()["events"]
    assert [event["event"] for event in events] == ["admitted", "rejected"]


def test_detached_app_is_reconciled_from_its_process_exit(operation_runtime, monkeypatch):
    exited = threading.Event()
    process = SimpleNamespace(pid=11, poll=lambda: 17 if exited.is_set() else None)
    monkeypatch.setattr(automation.subprocess, "Popen", lambda *_args, **_kwargs: process)
    monkeypatch.setattr(automation, "manage_process", lambda _proc: None)
    writer = {"X-API-Key": "synthetic-operation-writer"}
    with TestClient(server.app) as client:
        response = client.post("/apps/run", headers=writer, json={"path": "test.exe", "detach": True})
        assert response.json() == {"status": "detached", "pid": 11}
        url = f"/operations/{response.headers['X-WineBot-Operation-ID']}"
        assert client.get(url, headers=writer).json()["status"] == "running"
        exited.set()

        def finished():
            state = client.get(url, headers=writer).json()
            return state if state["status"] == "failed" else None

        assert wait_for(finished)["result"] == {"exit_code": 17}


def test_power_off_reports_liveness_until_its_scheduled_signal(operation_runtime, monkeypatch):
    sent = threading.Event()
    monkeypatch.setattr(lifecycle, "_shutdown_in_progress", False)
    monkeypatch.setattr(lifecycle, "_shutdown_mode", "")
    monkeypatch.setattr(lifecycle, "_shutdown_generation", 0)
    monkeypatch.setattr(lifecycle, "_pending_shutdown_operation", None)
    monkeypatch.setattr(lifecycle, "_shutdown_started_at", 0.0)
    monkeypatch.setattr(lifecycle, "_shutdown_due_at", 0.0)
    monkeypatch.setattr(lifecycle, "_shutdown_requested_delay", 0.0)
    monkeypatch.setattr(lifecycle, "write_instance_state", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(lifecycle, "safe_command", lambda *_args, **_kwargs: {"ok": True})
    monkeypatch.setattr(lifecycle, "read_session_dir", lambda: str(operation_runtime))

    def fake_signal(pid, sig):
        assert pid == 1 and sig == signal.SIGKILL
        sent.set()

    monkeypatch.setattr(lifecycle.os, "kill", fake_signal)
    writer = {"X-API-Key": "synthetic-operation-writer"}
    with TestClient(server.app) as client:
        response = client.post("/lifecycle/shutdown?power_off=true&delay=2.5", headers=writer)
        assert response.status_code == 200 and response.json()["status"] == "powering_off"
        url = f"/operations/{response.headers['X-WineBot-Operation-ID']}"
        assert client.get(url, headers=writer).json()["status"] == "running"
        assert sent.wait(5)
        events = client.get(f"{url}/events", headers=writer).json()["events"]
        assert any(event["event"] == "heartbeat" and event["phase"] == "power_off_wait" for event in events)
        assert events[-1]["event"] == "completed" and events[-1]["phase"] == "signal_dispatch"


def test_durable_interruption_and_reconciliation_share_the_operation(operation_runtime, monkeypatch):
    monkeypatch.setattr(operations.config, "WINEBOT_OPERATION_EVENT_LEVEL", "summary")

    async def run():
        op_id = await operations.create_operation("session_resume", str(operation_runtime))
        await operations.heartbeat_operation(op_id, "activate_target", "synthetic-private-path", 55)
        snapshot = operations.journal.path / f"{op_id}.json"
        assert snapshot.exists() and "synthetic-private-path" not in snapshot.read_text()
        operations._ops.clear()
        operations._heartbeats_due.clear()
        await operations.restore_operations()
        restored = await operations.get_operation(op_id)
        assert restored["status"] == "failed" and restored["phase"] == "activate_target"
        await operations.reconcile_operation(op_id, "reconciled")
        payload = await operations.get_operation_events(op_id, 0, 100)
        assert [event["event"] for event in payload["events"]] == ["admitted", "interrupted", "reconciled"]

    asyncio.run(run())


def test_cancelled_heartbeat_cannot_overwrite_durable_completion(operation_runtime, monkeypatch):
    async def run():
        op_id = await operations.create_operation("recording_stop")
        snapshot = operations.journal.path / f"{op_id}.json"
        loop = asyncio.get_running_loop()
        prepared, replaced = asyncio.Event(), asyncio.Event()
        release = threading.Event()
        replace = os.replace

        def pause_heartbeat_replace(source, destination):
            if Path(destination) != snapshot:
                return replace(source, destination)
            payload = json.loads(Path(source).read_text())
            if payload["events"][-1]["event"] != "heartbeat":
                return replace(source, destination)
            loop.call_soon_threadsafe(prepared.set)
            try:
                assert release.wait(5)
                return replace(source, destination)
            finally:
                loop.call_soon_threadsafe(replaced.set)

        monkeypatch.setattr(os, "replace", pause_heartbeat_replace)
        heartbeat = asyncio.create_task(
            operations.heartbeat_operation(op_id, "stop", "waiting", 80, event="heartbeat")
        )
        try:
            await asyncio.wait_for(prepared.wait(), timeout=5)
            heartbeat.cancel()
            await asyncio.sleep(0)
            heartbeat.cancel()
            await asyncio.sleep(0)
            completion = asyncio.create_task(operations.complete_operation(op_id))
            if heartbeat.done():
                # Exercise the stale overwrite if cancellation released the lock.
                await asyncio.wait_for(completion, timeout=5)
            else:
                await asyncio.sleep(0)
        finally:
            release.set()

        await asyncio.wait_for(replaced.wait(), timeout=5)
        with pytest.raises(asyncio.CancelledError):
            await heartbeat
        await asyncio.wait_for(completion, timeout=5)
        operations._ops.clear()
        await operations.restore_operations()

        assert (await operations.get_operation(op_id))["status"] == "succeeded"
        events = (await operations.get_operation_events(op_id, 0, 100))["events"]
        assert [(event["sequence"], event["event"]) for event in events] == [
            (1, "admitted"), (2, "heartbeat"), (3, "completed"),
        ]

    asyncio.run(run())


def test_observation_finishes_with_periodic_heartbeats_disabled(operation_runtime, monkeypatch):
    monkeypatch.setattr(operations.config, "WINEBOT_OPERATION_HEARTBEAT_SECONDS", 0)

    async def run():
        op_id = await operations.create_operation("recording_stop")
        await operations.watch_operation(op_id, 10, lambda: True)
        task = asyncio.create_task(operations.operation_heartbeat_task())
        try:
            for _ in range(50):
                if (await operations.get_operation(op_id))["status"] == "succeeded":
                    break
                await asyncio.sleep(0.02)
            payload = await operations.get_operation_events(op_id, 0, 100)
            assert [event["event"] for event in payload["events"]] == [
                "admitted", "reconciliation_started", "reconciled",
            ]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())

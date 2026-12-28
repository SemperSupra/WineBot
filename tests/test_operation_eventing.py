import asyncio
import json
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from api import server
from api.core import operations
from api.core.operation_journal import OperationJournal
from api.core.recorder_capture import (
    begin_capture,
    capture_phase,
    current_capture,
    write_capture_phase,
)
from api.routers import automation, lifecycle, recording
from api.utils.files import append_lifecycle_event, ensure_recording_timeline_id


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


@pytest.mark.skipif(not Path("/proc/self/stat").is_file(), reason="Linux recorder process identity")
@pytest.mark.parametrize(("action", "old_phase", "replace", "terminal"), [
    ("resume", "recording", False, "reconciled"),
    ("resume", "paused", True, "reconciliation_failed"),
    ("stop", "finalized", False, "reconciled"),
    ("stop", "finalized", True, "reconciled"),
    ("stop", "failed", True, "reconciliation_failed"),
    ("stop", "finalizing", True, "reconciliation_timeout"),
    ("stop", "legacy", False, "reconciliation_failed"),
])
def test_deferred_recorder_result_is_for_the_admitted_capture(
    action, old_phase, replace, terminal, operation_runtime, monkeypatch,
):
    session = str(operation_runtime)
    pid_file = operation_runtime / "recorder.pid"
    state_file = operation_runtime / "recorder.state"
    timeline = ensure_recording_timeline_id(session)
    observe = threading.Event()
    real_watch = recording.watch_operation
    monkeypatch.setattr(recording, "read_session_dir", lambda: session)
    monkeypatch.setattr(recording, "recorder_lock", asyncio.Lock())
    monkeypatch.setattr(recording, "config", SimpleNamespace(
        WINEBOT_RECORDING_STATE_SETTLE_SECONDS=0.1,
        WINEBOT_TIMEOUT_RECORDING_CONTROL_SECONDS=10,
        WINEBOT_TIMEOUT_RECORDING_STOP_SECONDS=1,
    ))
    monkeypatch.setenv("WINEBOT_RECORD", "1")
    monkeypatch.setenv("WINEBOT_RUNTIME_MODE", "instrumented")

    def spawn(stack, capture_id, phase):
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"])
        stack.callback(process.wait, 5)
        stack.callback(lambda: process.terminate() if process.poll() is None else None)
        if capture_id:
            begin_capture(session, process.pid, capture_id)
        pid_file.write_text(str(process.pid))
        state_file.write_text(phase)
        capture = current_capture(session)
        if capture_id:
            write_capture_phase(session, capture, phase)
        return process, capture

    async def hold_initial_observations(op_id, timeout, converged):
        # Model replacement between two observations, independently of monitor timing.
        await real_watch(op_id, min(2, timeout), lambda: observe.is_set() and converged())

    async def command(args, timeout):
        assert args[3:] == [action, "--session-dir", session, "--expected-recorder", original.token]
        assert current_capture(session) == original
        if action == "stop" and original.capture_id:
            write_capture_phase(session, original, "finalizing")
            if old_phase != "finalized":
                return {"ok": False, "stderr": "timed out"}
        return {"ok": True}

    monkeypatch.setattr(recording, "run_async_command", command)
    monkeypatch.setattr(recording, "watch_operation", hold_initial_observations)
    headers = {"X-API-Key": "synthetic-operation-writer"}
    with ExitStack() as stack:
        original_id = None if old_phase == "legacy" else "capture-" + "0" * 32
        process, original = spawn(stack, original_id, "paused" if action == "resume" else "recording")
        client = stack.enter_context(TestClient(server.app))
        receipt = client.post(f"/recording/{action}", headers=headers)
        assert receipt.status_code == 200 and receipt.json()["status"] == f"{action}_requested"
        assert receipt.json()["recording_timeline_id"] == timeline
        op_id = receipt.headers["X-WineBot-Operation-ID"]
        url = f"/operations/{op_id}"
        assert client.get(url, headers=headers).json()["status"] == "running"
        if action == "stop" or replace:
            process.terminate()
            process.wait(5)
            pid_file.unlink()
            assert not original.alive()
        if original_id:
            write_capture_phase(session, original, old_phase)
        if replace:
            from automation.recorder.__main__ import signal_capture

            _, successor = spawn(stack, "capture-" + "1" * 32, "recording")
            assert current_capture(session) == successor
            with pytest.raises(ProcessLookupError):
                signal_capture(session, original.token, signal.SIGCONT)
            signal_capture(session, successor.token, 0)
        assert ensure_recording_timeline_id(session) == timeline
        if original_id:
            assert capture_phase(session, original) == old_phase
        observe.set()

        def terminal_status():
            status = client.get(url, headers=headers).json()["status"]
            return status if status != "running" else None

        expected = "succeeded" if terminal == "reconciled" else "failed"
        assert wait_for(terminal_status) == expected
        events = client.get(f"{url}/events", headers=headers).json()["events"]
        assert events[-1]["event"] == terminal
        assert events[-1].get("capture_id") == original_id
        snapshot = operations.journal.path / f"{op_id}.json"
        saved = json.loads(snapshot.read_text())
        assert saved["status"] == expected
        assert saved.get("capture_id") == original_id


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


def test_stalled_observation_does_not_block_status_heartbeats_or_other_work(operation_runtime):
    async def run():
        loop = asyncio.get_running_loop()
        entered, returned = asyncio.Event(), asyncio.Event()
        release = threading.Event()
        attempts = []

        def stalled():
            attempts.append(True)
            loop.call_soon_threadsafe(entered.set)
            try:
                assert release.wait(7)
                return True
            finally:
                loop.call_soon_threadsafe(returned.set)

        waiting_id = await operations.create_operation("recording_stop")
        ready_id = await operations.create_operation("recording_resume")
        await operations.watch_operation(waiting_id, 3, stalled)
        await operations.watch_operation(ready_id, 3, lambda: True)
        task = asyncio.create_task(operations.operation_heartbeat_task())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            status = await asyncio.wait_for(operations.get_operation(waiting_id), 1)
            assert status["status"] == "running"
            async with asyncio.timeout(2.5):
                while True:
                    ready = await operations.get_operation(ready_id)
                    waiting = await operations.get_operation_events(waiting_id, 0, 100)
                    if ready["status"] == "succeeded" and any(
                        event["event"] == "heartbeat" for event in waiting["events"]
                    ):
                        break
                    await asyncio.sleep(0.02)
            assert not returned.is_set()
            async with asyncio.timeout(4):
                while (await operations.get_operation(waiting_id))["status"] == "running":
                    await asyncio.sleep(0.02)
            release.set()
            await asyncio.wait_for(returned.wait(), 2)

            next_id = await operations.create_operation("recording_resume")
            await operations.watch_operation(next_id, 3, lambda: True)
            async with asyncio.timeout(2):
                while (await operations.get_operation(next_id))["status"] != "succeeded":
                    await asyncio.sleep(0.02)
            terminal = await operations.get_operation_events(waiting_id, 0, 100)
            assert len(attempts) == 1
            assert terminal["events"][-1]["event"] == "reconciliation_timeout"
            assert all(event["event"] != "reconciled" for event in terminal["events"])
        finally:
            release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_positive_observation_at_deadline_cannot_reconcile(operation_runtime, monkeypatch):
    now = 0.0
    monkeypatch.setattr(operations, "time", SimpleNamespace(
        monotonic=lambda: now, time_ns=time.time_ns, strftime=time.strftime, gmtime=time.gmtime,
    ))
    monkeypatch.setattr(operations.config, "WINEBOT_OPERATION_HEARTBEAT_SECONDS", 0)

    def observe():
        nonlocal now
        now = 3.0
        return True

    async def run():
        op_id = await operations.create_operation("recording_stop")
        await operations.watch_operation(op_id, 3, observe)
        task = asyncio.create_task(operations.operation_heartbeat_task())
        try:
            async with asyncio.timeout(2):
                while (await operations.get_operation(op_id))["status"] == "running":
                    await asyncio.sleep(0.02)
            payload = await operations.get_operation_events(op_id, 0, 100)
            assert [event["event"] for event in payload["events"]] == [
                "admitted", "reconciliation_started", "reconciliation_timeout",
            ]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_replaced_observation_ignores_the_previous_callbacks_result(operation_runtime):
    async def run():
        loop = asyncio.get_running_loop()
        initial_entered, replacement_entered = asyncio.Event(), asyncio.Event()
        release_initial = threading.Event()

        def initial():
            loop.call_soon_threadsafe(initial_entered.set)
            assert release_initial.wait(6)
            return True

        def replacement():
            loop.call_soon_threadsafe(replacement_entered.set)
            return operations.ObservationFailure("Replacement did not confirm an effect")

        op_id = await operations.create_operation("recording_stop")
        await operations.watch_operation(op_id, 5, initial)
        task = asyncio.create_task(operations.operation_heartbeat_task())
        try:
            await asyncio.wait_for(initial_entered.wait(), 2)
            await operations.watch_operation(op_id, 5, replacement)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(replacement_entered.wait(), 1.25)
            release_initial.set()
            await asyncio.wait_for(replacement_entered.wait(), 2)
            async with asyncio.timeout(2):
                while (await operations.get_operation(op_id))["status"] == "running":
                    await asyncio.sleep(0.02)
            payload = await operations.get_operation_events(op_id, 0, 100)
            assert payload["events"][-1]["event"] == "reconciliation_failed"
            assert (await operations.get_operation(op_id))["error"] == "Replacement did not confirm an effect"
        finally:
            release_initial.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_observation_capacity_includes_timed_out_workers(operation_runtime, monkeypatch):
    monkeypatch.setattr(operations, "_MAX_IN_FLIGHT_OBSERVATIONS", 2)

    async def run():
        loop = asyncio.get_running_loop()
        release = threading.Event()
        entered = [asyncio.Event() for _ in range(3)]

        def stalled(event):
            loop.call_soon_threadsafe(event.set)
            assert release.wait(7)
            return True

        op_ids = []
        for event in entered:
            op_id = await operations.create_operation("recording_stop")
            op_ids.append(op_id)
            await operations.watch_operation(op_id, 2, lambda event=event: stalled(event))
        task = asyncio.create_task(operations.operation_heartbeat_task())
        try:
            await asyncio.wait_for(asyncio.gather(*(event.wait() for event in entered[:2])), 1.5)
            async with asyncio.timeout(4):
                while (await operations.get_operation(op_ids[-1]))["status"] == "running":
                    await asyncio.sleep(0.02)
            assert not entered[2].is_set()

            admitted = asyncio.Event()

            def observe():
                loop.call_soon_threadsafe(admitted.set)
                return True

            next_id = await operations.create_operation("recording_resume")
            await operations.watch_operation(next_id, 5, observe)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(admitted.wait(), 1.25)
            release.set()
            await asyncio.wait_for(admitted.wait(), 2)
            async with asyncio.timeout(2):
                while (await operations.get_operation(next_id))["status"] != "succeeded":
                    await asyncio.sleep(0.02)
        finally:
            release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())

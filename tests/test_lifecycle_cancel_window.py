"""Regression for cancellable, deferred graceful shutdown.

No test sends a real process signal or stops live Wine services.
"""

import asyncio
from contextlib import ExitStack
from unittest.mock import AsyncMock, call, patch

import pytest

from api.routers import lifecycle
from api.utils.config import WineBotConfig


def _mock_shutdown_side_effects(stack: ExitStack):
    """Guard every external effect, especially PID 1 signalling."""
    stack.enter_context(patch.object(lifecycle, "read_session_dir", return_value=None))
    stack.enter_context(patch.object(lifecycle, "append_lifecycle_event"))
    stack.enter_context(patch.object(lifecycle, "write_instance_state"))
    stack.enter_context(patch.object(lifecycle, "emit_operation_timing"))
    stack.enter_context(
        patch.object(lifecycle, "create_operation", new=AsyncMock(return_value="synthetic-op"))
    )
    stack.enter_context(patch.object(lifecycle, "heartbeat_operation", new=AsyncMock()))
    complete = stack.enter_context(
        patch.object(lifecycle, "complete_operation", new=AsyncMock())
    )
    stack.enter_context(patch.object(lifecycle, "fail_operation", new=AsyncMock()))
    atomic = stack.enter_context(
        patch.object(lifecycle, "atomic_shutdown", new=AsyncMock(return_value={"ok": True}))
    )
    signal = stack.enter_context(patch.object(lifecycle, "schedule_shutdown"))
    return atomic, signal, complete


def _reset_synthetic_transition():
    task = lifecycle._pending_shutdown_task
    if task is not None and not task.done():
        task.cancel()
    lifecycle._pending_shutdown_task = None
    lifecycle._pending_shutdown_operation = None
    lifecycle._shutdown_in_progress = False
    lifecycle._shutdown_mode = ""
    lifecycle._shutdown_started_at = 0.0
    lifecycle._shutdown_due_at = 0.0
    lifecycle._shutdown_requested_delay = 0.0
    lifecycle._shutdown_generation += 1


def test_cancel_before_expiry_does_not_teardown_or_signal():
    async def scenario():
        _reset_synthetic_transition()
        with ExitStack() as stack:
            atomic, signal, complete = _mock_shutdown_side_effects(stack)
            response = await lifecycle.lifecycle_shutdown(delay=0.04)
            assert response["status"] == "shutting_down"
            atomic.assert_not_awaited()
            signal.assert_not_called()
            cancelled = await lifecycle.lifecycle_cancel()
            assert cancelled == {"status": "cancelled"}
            await asyncio.sleep(0.06)
            atomic.assert_not_awaited()
            signal.assert_not_called()
            assert await lifecycle.lifecycle_cancel() == {"status": "no_pending"}
            assert any(
                call.kwargs.get("result", {}).get("status") == "cancelled"
                for call in complete.await_args_list
            )
        _reset_synthetic_transition()

    asyncio.run(scenario())


def test_grace_period_commits_teardown_only_after_expiry():
    async def scenario():
        _reset_synthetic_transition()
        with ExitStack() as stack:
            atomic, signal, _ = _mock_shutdown_side_effects(stack)
            response = await lifecycle.lifecycle_shutdown(delay=0.04)
            assert response["delay_seconds"] == 0.04
            atomic.assert_not_awaited()
            signal.assert_not_called()
            await asyncio.sleep(0.08)
            atomic.assert_awaited_once()
            signal.assert_called_once_with(None, 0.0, lifecycle.signal.SIGTERM)
            assert await lifecycle.lifecycle_cancel() == {"status": "no_pending"}
        _reset_synthetic_transition()

    asyncio.run(scenario())


def test_duplicate_shutdown_does_not_schedule_second_worker():
    async def scenario():
        _reset_synthetic_transition()
        with ExitStack() as stack:
            atomic, signal, _ = _mock_shutdown_side_effects(stack)
            first = await lifecycle.lifecycle_shutdown(delay=0.08)
            original_due_at = lifecycle._shutdown_due_at
            # A second request must not extend the original grace period.
            duplicate = await lifecycle.lifecycle_shutdown(delay=0.5)
            assert lifecycle._shutdown_due_at == original_due_at
            assert first["status"] == "shutting_down"
            assert duplicate["status"] == "shutting_down"
            assert duplicate["reused_pending"] is True
            assert duplicate["operation_id"] == first["operation_id"]
            assert duplicate["delay_seconds"] == first["delay_seconds"]
            assert duplicate["cancel_before"] == first["cancel_before"]
            assert await lifecycle.lifecycle_cancel() == {"status": "cancelled"}
            await asyncio.sleep(0.09)
            atomic.assert_not_awaited()
            signal.assert_not_called()
        _reset_synthetic_transition()

    asyncio.run(scenario())


def test_default_graceful_shutdown_advertises_real_cancel_window():
    async def scenario():
        _reset_synthetic_transition()
        with ExitStack() as stack:
            atomic, signal, _ = _mock_shutdown_side_effects(stack)
            response = await lifecycle.lifecycle_shutdown()
            assert response["delay_seconds"] >= 10
            assert response["cancel_command"] == "POST /lifecycle/cancel"
            # The public response is deliberately integer epoch seconds;
            # compare its exact truncation to the authoritative fractional
            # deadline, then prove the real underlying window is still open.
            assert response["cancel_before"] == int(lifecycle._shutdown_due_at)
            assert lifecycle._shutdown_due_at >= lifecycle.time.time() + 9
            assert await lifecycle.lifecycle_cancel() == {"status": "cancelled"}
            atomic.assert_not_awaited()
            signal.assert_not_called()
        _reset_synthetic_transition()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("failure", "instance_state"),
    [
        ({"ok": False}, "shutting_down"),
        (RuntimeError("synthetic teardown failure"), "shutting_down"),
        ({"ok": False}, "stopping"),
    ],
)
def test_failed_shutdown_releases_owned_commit_marker_and_allows_retry(failure, instance_state):
    async def scenario():
        _reset_synthetic_transition()
        with ExitStack() as stack:
            atomic, signal, _ = _mock_shutdown_side_effects(stack)
            stack.enter_context(
                patch.object(lifecycle, "read_instance_state", return_value={"state": instance_state})
            )
            atomic.side_effect = [failure, {"ok": True}]

            await lifecycle.lifecycle_shutdown(delay=0)
            assert lifecycle._pending_shutdown_task is not None
            await lifecycle._pending_shutdown_task
            writes = [call("shutting_down", reason="api_lifecycle_shutdown")]
            if instance_state == "shutting_down":
                writes.append(call("failed", reason="api_lifecycle_shutdown_failed"))
            assert lifecycle.write_instance_state.call_args_list == writes
            lifecycle.fail_operation.assert_awaited_once()
            signal.assert_not_called()

            await lifecycle.lifecycle_shutdown(delay=0)
            assert lifecycle._pending_shutdown_task is not None
            await lifecycle._pending_shutdown_task
            assert lifecycle.write_instance_state.call_args == call(
                "shutting_down", reason="api_lifecycle_shutdown"
            )
            signal.assert_called_once()
        _reset_synthetic_transition()

    asyncio.run(scenario())


def test_default_wineserver_timeout_covers_wine_kill_escalation():
    # Wine 11 waits 50ms * (1 + ... + 20) before its final SIGKILL.
    assert WineBotConfig().WINEBOT_TIMEOUT_LIFECYCLE_WINESERVER_SECONDS > 10.5


@pytest.mark.parametrize(
    ("kill", "wait", "event", "ok"),
    [
        ({"ok": True}, {"ok": True, "stdout": "", "stderr": ""}, "wineserver_killed", True),
        (
            {"ok": False, "exit_code": 1, "stdout": "", "stderr": ""},
            {"ok": True, "stdout": "", "stderr": ""},
            "wineserver_already_stopped",
            True,
        ),
        (
            {"ok": False, "exit_code": 1, "stdout": "", "stderr": ""},
            {"ok": False, "error": "timeout"},
            "wineserver_wait_failed",
            False,
        ),
        ({"ok": True}, {"ok": False, "error": "timeout"}, "wineserver_wait_failed", False),
        (
            {"ok": True},
            {"ok": True, "stdout": "", "stderr": "wait warning"},
            "wineserver_wait_failed",
            False,
        ),
        (
            {"ok": False, "exit_code": 1, "stdout": "", "stderr": "kill failed"},
            None,
            "wineserver_kill_failed",
            False,
        ),
        ({"ok": False, "error": "timeout"}, None, "wineserver_kill_failed", False),
    ],
)
def test_wineserver_retirement_uses_prefix_wait(kill, wait, event, ok):
    command_results = [{"ok": True}, kill]
    if wait is not None:
        command_results.append(wait)
    with (
        patch.object(lifecycle, "safe_command", side_effect=command_results) as command,
        patch.object(lifecycle, "append_lifecycle_event") as record,
        patch.object(lifecycle.config, "WINEBOT_TIMEOUT_LIFECYCLE_WINESERVER_SECONDS", 15),
        patch.object(lifecycle.time, "monotonic", side_effect=[100.0, 110.5]),
    ):
        result = lifecycle.graceful_wine_shutdown(None)

    assert result["wineserver"]["ok"] is ok
    assert record.call_args.args[1] == event
    command.assert_any_call(["wineserver", "-k"], timeout=15)
    if wait is not None:
        command.assert_called_with(["wineserver", "-w"], timeout=4.5)
    assert command.call_count == len(command_results)


def test_wineserver_retirement_does_not_observe_beyond_shared_timeout():
    with (
        patch.object(lifecycle, "safe_command", return_value={"ok": True}) as command,
        patch.object(lifecycle, "append_lifecycle_event") as record,
        patch.object(lifecycle.config, "WINEBOT_TIMEOUT_LIFECYCLE_WINESERVER_SECONDS", 15),
        patch.object(lifecycle.time, "monotonic", side_effect=[100.0, 115.0]),
    ):
        result = lifecycle.graceful_wine_shutdown(None)

    assert result["wineserver"]["ok"] is False
    assert record.call_args.args[1] == "wineserver_wait_failed"
    assert command.call_count == 2


def test_atomic_shutdown_requires_wineboot_even_after_confirmed_wineserver_exit():
    wineboot_result = {"ok": False, "error": "timeout"}
    stopped_result = {"ok": True, "stdout": "", "stderr": ""}
    with (
        patch.object(
            lifecycle, "safe_command", side_effect=[wineboot_result, stopped_result, stopped_result]
        ),
        patch.object(lifecycle, "append_lifecycle_event"),
        patch.object(lifecycle, "graceful_component_shutdown", return_value={}),
    ):
        result = asyncio.run(lifecycle.atomic_shutdown(None))

    assert result["ok"] is False
    assert result["failed_steps"] == ["wine.wineboot"]

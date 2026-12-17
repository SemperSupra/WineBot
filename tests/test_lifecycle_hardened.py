import asyncio
import os
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from api.core.broker import InputBroker
from api.core.models import ControlMode
from api.routers import lifecycle
from api.server import app

client = TestClient(app)


@pytest.mark.parametrize(("lookup", "already_stopped"), [
    ({"ok": False, "exit_code": 1, "stdout": "", "stderr": ""}, True),
    ({"ok": True, "stdout": "42", "stderr": ""}, False),
    ({"ok": False, "exit_code": 1, "stdout": "", "stderr": "lookup failed"}, False),
    ({"ok": False, "error": "timeout"}, False),
])
def test_shutdown_confirms_ambiguous_component_stop(lookup, already_stopped):
    def run_command(cmd, timeout):
        if cmd == ["pkill", "-TERM", "-x", "gdb"]:
            return {"ok": False, "exit_code": 1, "stdout": "", "stderr": ""}
        if cmd == ["pgrep", "-x", "gdb"]:
            return lookup
        return {"ok": True, "stdout": "", "stderr": ""}

    with patch.object(lifecycle, "safe_command", side_effect=run_command) as command, patch.object(
        lifecycle, "append_lifecycle_event"
    ):
        result = asyncio.run(lifecycle.atomic_shutdown(None, wine_shutdown=False))

    command.assert_any_call(
        ["pgrep", "-x", "gdb"], timeout=lifecycle.config.WINEBOT_TIMEOUT_LIFECYCLE_COMPONENT_SECONDS
    )
    assert result["ok"] is already_stopped
    assert result["components"]["gdb"].get("already_stopped", False) is already_stopped
    assert result.get("failed_steps", []) == ([] if already_stopped else ["components.gdb"])


def test_sessions_resume_concurrent_calls_idempotent(tmp_path):
    session_dir = tmp_path / "session-1"
    session_dir.mkdir()
    (session_dir / "session.json").write_text("{}")
    with patch.dict(os.environ, {"API_TOKEN": "test-token"}), patch(
        "api.routers.lifecycle.read_session_dir",
        side_effect=[None, str(session_dir), str(session_dir)],
    ), patch("api.routers.lifecycle.write_session_dir"):
        with patch("api.routers.lifecycle.write_session_state"):
            with patch("api.routers.lifecycle.append_lifecycle_event"):
                with patch("api.routers.lifecycle._link_profile_checked"):
                    with patch("api.routers.lifecycle.ensure_user_profile"):
                        with patch("api.routers.lifecycle.broker.update_session"):
                            res1 = client.post(
                                "/sessions/resume",
                                json={"session_dir": str(session_dir)},
                                headers={"X-API-Key": "test-token"},
                            )
                            res2 = client.post(
                                "/sessions/resume",
                                json={"session_dir": str(session_dir)},
                                headers={"X-API-Key": "test-token"},
                            )
    assert res1.status_code == 200
    assert res2.status_code == 200
    assert res1.json()["status"] == "resumed"
    assert res2.json()["status"] == "already_active"


def test_sessions_suspend_no_active_session():
    with patch.dict(os.environ, {"API_TOKEN": "test-token"}):
        with patch("api.routers.lifecycle.read_session_dir", return_value=None):
            response = client.post(
                "/sessions/suspend", headers={"X-API-Key": "test-token"}
            )
    assert response.status_code == 404
    assert response.json()["detail"] == "No active session to suspend"


def test_sessions_suspend_oneshot_marks_completed(tmp_path):
    session_dir = tmp_path / "session-oneshot"
    session_dir.mkdir()
    (session_dir / "session.json").write_text("{}", encoding="utf-8")
    with patch.dict(
        os.environ,
        {"API_TOKEN": "test-token", "WINEBOT_SESSION_MODE": "oneshot"},
    ), patch("api.routers.lifecycle.read_session_dir", return_value=str(session_dir)), patch(
        "api.routers.lifecycle.graceful_wine_shutdown",
        return_value={"wineboot": {"ok": True}, "wineserver": {"ok": True}},
    ):
        response = client.post(
            "/sessions/suspend",
            headers={"X-API-Key": "test-token"},
        )
    assert response.status_code == 200
    assert response.json()["status"] == "completed"
    assert response.json()["session_mode"] == "oneshot"


def test_sessions_resume_completed_oneshot_conflict(tmp_path):
    session_dir = tmp_path / "session-finished"
    session_dir.mkdir()
    (session_dir / "session.json").write_text("{}", encoding="utf-8")
    (session_dir / "session.mode").write_text("oneshot", encoding="utf-8")
    (session_dir / "session.state").write_text("completed", encoding="utf-8")
    with patch.dict(os.environ, {"API_TOKEN": "test-token"}):
        response = client.post(
            "/sessions/resume",
            json={"session_dir": str(session_dir)},
            headers={"X-API-Key": "test-token"},
        )
    assert response.status_code == 409
    assert "cannot be resumed" in response.json()["detail"]


def test_sessions_suspend_aborts_on_wine_shutdown_failure(tmp_path):
    session_dir = tmp_path / "session-fail"
    session_dir.mkdir()
    (session_dir / "session.json").write_text("{}", encoding="utf-8")
    (session_dir / "session.state").write_text("active", encoding="utf-8")
    with patch.dict(os.environ, {"API_TOKEN": "test-token"}):
        with patch("api.routers.lifecycle.read_session_dir", return_value=str(session_dir)):
            with patch(
                "api.routers.lifecycle.graceful_wine_shutdown",
                return_value={"wineboot": {"ok": False}, "wineserver": {"ok": True}},
            ):
                response = client.post(
                    "/sessions/suspend",
                    headers={"X-API-Key": "test-token"},
                )
    assert response.status_code == 500
    assert "suspend aborted" in response.json()["detail"].lower()
    assert (session_dir / "session.state").read_text(encoding="utf-8").strip() == "active"


def test_sessions_suspend_aborts_on_recording_stop_failure(tmp_path):
    session_dir = tmp_path / "session-recording-fail"
    session_dir.mkdir()
    (session_dir / "session.json").write_text("{}", encoding="utf-8")
    (session_dir / "session.state").write_text("active", encoding="utf-8")
    with patch.dict(os.environ, {"API_TOKEN": "test-token"}):
        with patch("api.routers.lifecycle.read_session_dir", return_value=str(session_dir)):
            with patch("api.routers.lifecycle.recorder_running", return_value=True):
                with patch(
                    "api.routers.lifecycle.stop_recording",
                    side_effect=RuntimeError("stop failed"),
                ):
                    response = client.post(
                        "/sessions/suspend",
                        headers={"X-API-Key": "test-token"},
                    )
    assert response.status_code == 500
    assert "failed to stop recording" in response.json()["detail"].lower()
    assert (session_dir / "session.state").read_text(encoding="utf-8").strip() == "active"


def test_sessions_resume_non_existent_dir():
    with patch.dict(os.environ, {"API_TOKEN": "test-token"}):
        response = client.post(
            "/sessions/resume",
            json={"session_dir": "/artifacts/sessions/nonexistent"},
            headers={"X-API-Key": "test-token"},
        )
    assert response.status_code == 404
    assert response.json()["detail"] == "Session directory not found"


def test_sessions_resume_path_not_allowed():
    with patch.dict(os.environ, {"API_TOKEN": "test-token"}):
        response = client.post(
            "/sessions/resume",
            json={"session_dir": "/etc/passwd"},
            headers={"X-API-Key": "test-token"},
        )
    assert response.status_code == 400
    assert "Path not allowed" in response.json()["detail"]


def test_lifecycle_shutdown_power_off(tmp_path):
    session_dir = tmp_path / "active-session"
    session_dir.mkdir()

    with patch.dict(os.environ, {"API_TOKEN": "test-token"}), patch(
        "api.routers.lifecycle.read_session_dir", return_value=str(session_dir)
    ), patch("api.routers.lifecycle.append_lifecycle_event"), patch(
        "api.routers.lifecycle.safe_command", return_value={"ok": True}
    ), patch("api.routers.lifecycle.schedule_shutdown"):
        client.post(
            "/lifecycle/shutdown?power_off=true",
            headers={"X-API-Key": "test-token"},
        )


def test_lifecycle_shutdown_idempotent_guard(tmp_path):
    session_dir = tmp_path / "active-session"
    session_dir.mkdir()

    with patch.dict(os.environ, {"API_TOKEN": "test-token"}), patch(
        "api.routers.lifecycle.read_session_dir", return_value=str(session_dir)
    ), patch("api.routers.lifecycle.append_lifecycle_event"):
        with patch("api.routers.lifecycle.atomic_shutdown", return_value={"ok": True}):
            with patch("api.routers.lifecycle.schedule_shutdown"):
                import api.routers.lifecycle as lifecycle_router

                lifecycle_router._shutdown_in_progress = False
                lifecycle_router._shutdown_mode = ""
                lifecycle_router._shutdown_started_at = 0.0

                res1 = client.post(
                    "/lifecycle/shutdown",
                    headers={"X-API-Key": "test-token"},
                )
                res2 = client.post(
                    "/lifecycle/shutdown",
                    headers={"X-API-Key": "test-token"},
                )
                cancelled = client.post(
                    "/lifecycle/cancel",
                    headers={"X-API-Key": "test-token"},
                )

    assert res1.status_code == 200
    assert res1.json()["status"] == "shutting_down"
    assert res2.status_code == 200
    # Existing pending operation is replayed; never schedule a second worker
    # or pretend the request has already torn down any components.
    assert res2.json()["status"] == "shutting_down"
    assert res2.json()["reused_pending"] is True
    assert res2.json()["operation_id"] == res1.json()["operation_id"]
    assert res2.json()["cancel_before"] == res1.json()["cancel_before"]
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"


@pytest.mark.anyio
async def test_broker_concurrency_renew_vs_revoke():
    broker = InputBroker()
    await broker.update_session("test", interactive=True)
    challenge = await broker.issue_grant_challenge()
    await broker.grant_agent(10, user_ack=True, challenge_token=challenge["token"])

    # Simulate concurrent renew and user activity (revoke)
    # renewals should fail if revoke wins
    async def task_renew():
        try:
            await broker.renew_agent(10)
            return "renewed"
        except Exception:
            return "failed"

    async def task_revoke():
        await broker.report_user_activity()
        return "revoked"

    results = await asyncio.gather(task_renew(), task_revoke())

    state = broker.get_state()
    assert state.control_mode == ControlMode.USER
    # One of them must have happened first.
    # If revoke happened first, renew fails.
    # If renew happened first, revoke still works and final state is USER.
    assert "revoked" in results


@pytest.mark.skipif(os.name != "posix", reason="Linux directory flock witness")
@pytest.mark.parametrize("retention", [{"max_sessions": 0}, {"ttl_days": 0}])
def test_session_creation_fences_retention_until_pointer_commit(tmp_path, retention):
    from api.utils import files

    root = tmp_path / "sessions"
    root.mkdir()
    retired = root / "session-1234567890-abcdef.tmp"
    retired.mkdir()
    (retired / "synthetic").write_bytes(b"explicit-session-id")
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    pointer = [None]
    original_manifest = files.write_session_manifest
    observed = []

    def prepare(path, session_id):
        original_manifest(path, session_id)
        observed.append(files.cleanup_old_sessions(**retention))
        assert os.path.isfile(os.path.join(path, "session.json"))

    def publish(path):
        observed.append(files.cleanup_old_sessions(**retention))
        assert os.path.isfile(os.path.join(path, "session.json"))
        pointer[0] = path

    with patch.object(files.config, "WINEBOT_SESSION_ROOT", str(alias)), patch.object(
        files, "read_session_dir", side_effect=lambda: pointer[0]
    ), patch.object(files, "write_session_manifest", side_effect=prepare), patch.object(
        files, "write_session_dir", side_effect=publish
    ):
        committed = files.ensure_session_dir(str(root))
        assert observed == [0, 0]
        assert committed == pointer[0]
        assert retired.is_dir()
        assert files.cleanup_old_sessions(**retention) == 1
        assert not retired.exists()
        assert os.path.isfile(os.path.join(committed, "session.json"))


@pytest.mark.skipif(os.name != "posix", reason="Linux directory flock witness")
def test_contended_session_creation_refuses_without_mutation(tmp_path):
    from api.utils import files

    with patch.object(files, "read_session_dir", return_value=None):
        with files._session_root_fence(str(tmp_path)) as acquired:
            assert acquired
            with pytest.raises(BlockingIOError, match="Session root busy"):
                files.ensure_session_dir(str(tmp_path))
            assert list(tmp_path.iterdir()) == []
        with files._session_root_fence(str(tmp_path)) as acquired:
            assert acquired


@pytest.mark.skipif(os.name != "posix", reason="Linux directory flock witness")
@pytest.mark.parametrize("suffix", ["", ".tmp"])
def test_generated_session_collision_preserves_existing_bytes(tmp_path, suffix):
    from api.utils import files

    existing = tmp_path / f"session-1234567890-abcdef{suffix}"
    existing.mkdir()
    (existing / "synthetic").write_bytes(b"existing-session")
    identifier = files.uuid.UUID("abcdef00-0000-0000-0000-000000000000")

    with patch.object(files, "read_session_dir", return_value=None), patch.object(
        files.time, "time", return_value=1234567890
    ), patch.object(files.uuid, "uuid4", return_value=identifier):
        with pytest.raises(FileExistsError):
            files.ensure_session_dir(str(tmp_path))

    assert list(tmp_path.iterdir()) == [existing]
    assert (existing / "synthetic").read_bytes() == b"existing-session"


@pytest.mark.skipif(os.name != "posix", reason="Linux directory flock witness")
def test_contended_session_reuse_refuses_before_mutation(tmp_path):
    from api.utils import files

    current = tmp_path / "session-current"
    current.mkdir()
    (current / "synthetic").write_bytes(b"existing-session")
    with patch.object(files, "read_session_dir", return_value=str(current)):
        with files._session_root_fence(str(tmp_path)) as acquired:
            assert acquired
            with pytest.raises(BlockingIOError, match="Session root busy"):
                files.ensure_session_dir(str(tmp_path))
            assert sorted(p.name for p in current.iterdir()) == ["synthetic"]
        assert files.ensure_session_dir(str(tmp_path)) == str(current)
    assert (current / "synthetic").read_bytes() == b"existing-session"
    assert (current / "logs").is_dir()



@pytest.mark.parametrize("retention", [{"max_sessions": 0}, {"ttl_days": 0}])
@pytest.mark.parametrize(
    "scenario",
    [
        "normal", "absent", "relative", "missing", "regular",
        "active-marker", "retired-marker", "active-tmp", "explicit-id-marker",
        "outside-active-marker", "dangling-marker", "marker-io-error",
    ],
)
def test_retention_defers_uncertain_owner_or_pending_handover(tmp_path, retention, scenario):
    from api.utils import files

    root = tmp_path / "sessions"
    root.mkdir()
    active = root / "session-active"
    retired = root / "session-retired"
    for path in (active, retired):
        path.mkdir()
        (path / "data").write_bytes(path.name.encode())
        os.utime(path, (1, 1))
    pointer = str(active)
    if scenario == "absent":
        pointer = None
    elif scenario == "relative":
        pointer = "session-active"
    elif scenario == "missing":
        pointer = str(root / "missing")
    elif scenario == "regular":
        path = root / "not-directory"
        path.write_text("file")
        pointer = str(path)
    elif scenario == "active-marker":
        (active / "session.transition.json").write_text("{}")
    elif scenario == "retired-marker":
        (retired / "session.transition.json").write_text("{}")
    elif scenario == "active-tmp":
        (active / "session.transition.json.tmp").write_text("partial")
    elif scenario == "explicit-id-marker":
        path = root / "manual-id"
        path.mkdir()
        (path / "session.transition.json").write_text("{}")
    elif scenario == "outside-active-marker":
        path = tmp_path / "external"
        path.mkdir()
        (path / "session.transition.json").write_text("{}")
        pointer = str(path)
    elif scenario == "dangling-marker":
        if os.name != "posix":
            pytest.skip("Linux symlink witness")
        (retired / "session.transition.json").symlink_to(root / "nonexistent")

    real_lstat = os.lstat

    def checked_lstat(path, *args, **kwargs):
        if scenario == "marker-io-error" and str(path) == str(retired / "session.transition.json"):
            raise PermissionError("synthetic marker stat refusal")
        return real_lstat(path, *args, **kwargs)

    with patch.object(files.config, "WINEBOT_SESSION_ROOT", str(root)), patch.object(
        files, "read_session_dir", return_value=pointer
    ), patch.object(os, "lstat", side_effect=checked_lstat):
        result = files.cleanup_old_sessions(**retention)

    assert result == (1 if scenario == "normal" else 0)
    assert (active / "data").read_bytes() == b"session-active"
    if scenario == "normal":
        assert not retired.exists()
    else:
        assert (retired / "data").read_bytes() == b"session-retired"


def test_startup_stages_excluded_from_session_selection_and_listing(tmp_path):
    from api.utils.files import resolve_session_dir

    normal = tmp_path / "session-normal"
    stage = tmp_path / ".winebot-startup-fixture"
    normal.mkdir()
    stage.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(stage, target_is_directory=True)
    with patch.object(lifecycle, "read_session_dir", return_value=str(normal)):
        result = lifecycle.list_sessions(str(tmp_path))
    assert [item["session_id"] for item in result["sessions"]] == [normal.name]
    for path in (stage, alias):
        with pytest.raises(ValueError, match="Startup stage"):
            resolve_session_dir(None, str(path), None)
        with pytest.raises(ValueError, match="Startup stage"):
            resolve_session_dir(path.name, None, str(tmp_path))
    assert resolve_session_dir(normal.name, None, str(tmp_path)) == str(normal)
    assert stage.is_dir()

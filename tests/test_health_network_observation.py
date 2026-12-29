"""Readiness must distinguish missing route evidence from public exposure."""

import errno
from unittest.mock import MagicMock

import pytest

from api.routers import health


@pytest.fixture
def ready_health(monkeypatch):
    monkeypatch.setenv("WINEBOT_RUNTIME_MODE", "runtime")
    monkeypatch.setenv("ENABLE_VNC", "1")
    monkeypatch.setenv("VNC_PASSWORD", "synthetic-local-fixture")
    monkeypatch.setattr(health, "safe_command", lambda *_: {"ok": True})
    monkeypatch.setattr(health, "check_binary", lambda *_: {"present": True})
    monkeypatch.setattr(
        health, "statvfs_info", lambda *_: {"ok": True, "writable": True}
    )
    monkeypatch.setattr(health.os.path, "isdir", lambda *_: True)
    monkeypatch.setattr(health.os.path, "exists", lambda *_: True)
    monkeypatch.setattr(health, "read_session_dir", lambda: None)
    monkeypatch.setattr(
        health, "_evaluate_invariants", lambda: {"ok": True, "violations": []}
    )
    monkeypatch.setattr(health, "emit_operation_timing", lambda *_, **__: None)
    sock = MagicMock()
    sock.__enter__.return_value = sock
    monkeypatch.setattr(health.socket, "socket", lambda *_: sock)
    return sock


def test_no_external_route_keeps_isolated_runtime_ready(ready_health):
    ready_health.connect.side_effect = OSError(errno.ENETUNREACH, "no external route")

    result = health.health_check()

    assert result["status"] == "ok"
    assert result["invariants_ok"] is True
    assert result["security_warning"] is None
    assert result["network_observation"] == {
        "address_observation": "unavailable",
        "local_ip": None,
        "globally_routable": None,
        "external_exposure": "unverified",
    }
    ready_health.__exit__.assert_called_once()


@pytest.mark.parametrize(
    ("address", "globally_routable"),
    [("8.8.8.8", True), ("172.20.0.2", False), ("127.0.0.1", False)],
)
def test_observed_address_controls_vnc_warning(ready_health, address, globally_routable):
    ready_health.getsockname.return_value = (address, 12345)

    result = health.health_check()

    assert result["network_observation"] == {
        "address_observation": "observed",
        "local_ip": address,
        "globally_routable": globally_routable,
        "external_exposure": "unverified",
    }
    if globally_routable:
        assert result["status"] == "degraded"
        assert address in result["security_warning"]
        assert "globally routable" in result["security_warning"]
    else:
        assert result["status"] == "ok"
        assert result["security_warning"] is None
    ready_health.__exit__.assert_called_once()


def test_no_route_does_not_hide_missing_vnc_password(ready_health, monkeypatch):
    ready_health.connect.side_effect = OSError(errno.ENETUNREACH, "no external route")
    monkeypatch.delenv("VNC_PASSWORD")

    result = health.health_check()

    assert result["status"] == "degraded"
    assert result["network_observation"]["address_observation"] == "unavailable"
    assert "without a password" in result["security_warning"]


@pytest.mark.parametrize("valid", [True, False])
def test_aggregate_timing_tracks_final_health(ready_health, monkeypatch, valid):
    ready_health.getsockname.return_value = ("127.0.0.1", 12345)
    monkeypatch.setattr(
        health,
        "_evaluate_invariants",
        lambda: {"ok": valid, "violations": [] if valid else ["fixture"]},
    )
    aggregate = []

    def capture(*_, **fields):
        if fields["operation"] == "health_check":
            aggregate.append(fields["result"])

    monkeypatch.setattr(health, "emit_operation_timing", capture)
    result = health.health_check()
    assert result["status"] == ("ok" if valid else "degraded")
    assert aggregate == [result["status"]]

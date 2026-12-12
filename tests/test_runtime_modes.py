import json
import struct
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient

from api.core import runtime_modes, wininspect
from api.routers import health
from api.server import app


@pytest.fixture(autouse=True)
def runtime_environment(monkeypatch):
    monkeypatch.setenv("WINEBOT_RUNTIME_MODE", "runtime")
    monkeypatch.setenv("API_TOKEN", "writer-token")
    monkeypatch.delenv("API_READONLY_TOKEN", raising=False)
    for key in ("WINEBOT_RECORD", "WINEBOT_INPUT_TRACE", "WINEBOT_INPUT_TRACE_WINDOWS",
                "WINEBOT_INPUT_TRACE_NETWORK", "ENABLE_WINEDBG", "WINEDEBUG"):
        monkeypatch.delenv(key, raising=False)


def test_runtime_disables_legacy_inspector_even_when_flag_is_enabled(monkeypatch):
    monkeypatch.setenv("WINEBOT_WININSPECT_ENABLED", "1")
    with patch.object(wininspect, "installed", return_value=True), \
         patch.object(wininspect, "_tcp_ready") as connect, \
         patch.object(wininspect.subprocess, "Popen") as spawn:
        assert wininspect.ensure_daemon(start=True) == {
            "enabled": False, "installed": True, "running": False,
        }
        assert wininspect.provider_status()["state"] == "disabled"
        connect.assert_not_called()
        spawn.assert_not_called()


@pytest.mark.parametrize("method", ["daemon.capabilities", "input.text", "observer.open"])
def test_runtime_refuses_provider_before_any_daemon_or_rpc_effect(method):
    with patch.object(wininspect, "ensure_daemon") as daemon, \
         patch.object(wininspect.socket, "create_connection") as connect:
        with pytest.raises(wininspect.WinInspectError, match="disabled"):
            wininspect.request(method)
        daemon.assert_not_called()
        connect.assert_not_called()


def test_mode_admission_rejects_unknown_or_capture_in_runtime(monkeypatch):
    assert runtime_modes.validation_errors() == []
    monkeypatch.setenv("WINEBOT_RECORD", "true")
    assert runtime_modes.validation_errors() == ["WINEBOT_RECORD requires WINEBOT_RUNTIME_MODE=instrumented"]
    monkeypatch.setenv("WINEBOT_RUNTIME_MODE", "instrumented")
    assert runtime_modes.validation_errors() == []
    monkeypatch.setenv("WINEBOT_RUNTIME_MODE", "typo")
    assert runtime_modes.validation_errors() == ["WINEBOT_RUNTIME_MODE must be runtime or instrumented"]


def test_required_tools_differ_by_mode(monkeypatch):
    assert "wine" in runtime_modes.required_tools()
    assert "ffmpeg" not in runtime_modes.required_tools()
    assert "gdb" not in runtime_modes.required_tools()
    monkeypatch.setenv("WINEBOT_RUNTIME_MODE", "instrumented")
    assert {"wine", "ffmpeg", "gdb", "winedbg"} <= set(runtime_modes.required_tools())


class HelloSocket:
    def __init__(self, hello):
        data = json.dumps(hello).encode()
        self.incoming = bytearray(struct.pack("!I", len(data)) + data)
        self.sendall = Mock()

    def recv(self, size):
        part = bytes(self.incoming[:size])
        del self.incoming[:size]
        return part

    def settimeout(self, _timeout):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


@pytest.mark.parametrize(("hello", "state"), [
    ({"type": "hello", "version": "0.3.0", "hostname": "PRIVATE_IDENTITY"}, "incompatible"),
    ({"type": "hello", "version": "0.4.0"}, "wire-compatible"),
    (["invalid-frame"], "unavailable"),
])
def test_passive_provider_probe_checks_wire_without_rpc_or_private_fields(monkeypatch, hello, state):
    monkeypatch.setenv("WINEBOT_RUNTIME_MODE", "instrumented")
    sock = HelloSocket(hello)
    with patch.object(wininspect, "installed", return_value=True), \
         patch.object(wininspect, "ensure_daemon", return_value={"running": True}) as ensure, \
         patch.object(wininspect.socket, "create_connection", return_value=sock):
        result = wininspect.provider_status()
    ensure.assert_called_once_with(start=False)
    sock.sendall.assert_not_called()
    assert result["state"] == state
    assert result["wire_compatible"] is (state == "wire-compatible")
    assert result["event_delivery"] == "unverified"
    assert result["authenticated_identity"] is False
    assert "PRIVATE_IDENTITY" not in json.dumps(result)


def test_runtime_discovery_does_not_promote_unavailable_instrumentation():
    with patch.object(wininspect, "installed", return_value=False):
        result = health.health_runtime()
    assert result["contract"] == "winebot.runtime/1"
    assert result["mode"] == "runtime"
    assert result["wininspect"]["state"] == "disabled"
    assert result["sensors"]["physical_hardware"] == "not-connected"
    assert result["actuators"]["ordinary_input"] == "existing-input-broker"
    assert result["actuators"]["wininspect_input"] == "disabled"


def test_instrumented_missing_provider_is_explicit_not_runtime_failure(monkeypatch):
    monkeypatch.setenv("WINEBOT_RUNTIME_MODE", "instrumented")
    with patch.object(wininspect, "installed", return_value=False):
        result = health.health_runtime()
        wi_health = health.health_wininspect()
    assert result["wininspect"]["state"] == "not-installed"
    assert wi_health["ok"] is False
    assert "tools" not in wi_health


def test_health_never_starts_provider_to_collect_capabilities(monkeypatch):
    monkeypatch.setenv("WINEBOT_RUNTIME_MODE", "instrumented")
    with patch.object(wininspect, "provider_status", return_value={"wire_compatible": True}), \
         patch.object(wininspect, "health", return_value={}) as provider_health, \
         patch.object(wininspect, "status", return_value={}) as status, \
         patch.object(wininspect, "capabilities", return_value={}) as capabilities:
        assert health.health_wininspect()["ok"] is True
    for call in (provider_health, status, capabilities):
        call.assert_called_once_with(start=False)


def test_readonly_token_can_discover_but_cannot_mutate(monkeypatch):
    monkeypatch.setenv("API_READONLY_TOKEN", "reader-token")
    client = TestClient(app)
    with patch.object(wininspect, "installed", return_value=False):
        assert client.get("/health/runtime", headers={"X-API-Key": "reader-token"}).status_code == 200
    with patch("api.routers.input.broker.check_access") as broker_access:
        denied = client.post("/input/key", json={"keys": "hello"}, headers={"X-API-Key": "reader-token"})
    assert denied.status_code == 403
    broker_access.assert_not_called()


def test_readonly_only_configuration_never_allows_anonymous_writes(monkeypatch):
    from api.server import config

    monkeypatch.delenv("API_TOKEN", raising=False)
    monkeypatch.setattr(config, "API_TOKEN", None)
    monkeypatch.setenv("API_READONLY_TOKEN", "reader-token")
    client = TestClient(app)
    assert client.post("/input/key", json={"keys": "hello"}).status_code == 401
    assert client.post("/input/key", json={"keys": "hello"}, headers={"X-API-Key": "reader-token"}).status_code == 403
    assert client.get("/version", headers={"X-API-Key": "reader-token"}).status_code == 200


def test_same_credential_for_both_roles_cannot_promote_reader(monkeypatch):
    monkeypatch.setenv("API_READONLY_TOKEN", "writer-token")
    assert TestClient(app).post("/input/key", json={"keys": "hello"},
                                headers={"X-API-Key": "writer-token"}).status_code == 403


@pytest.mark.parametrize("path", ["/recording/start", "/recording/resume", "/input/trace/start",
                                 "/input/trace/windows/start", "/input/trace/client/start"])
def test_runtime_rejects_extra_capture_start_before_endpoint(path):
    assert TestClient(app).post(path, json={}, headers={"X-API-Key": "writer-token"}).status_code == 409


def test_normal_input_is_not_confused_with_instrumentation():
    assert not runtime_modes.requires_instrumentation("/input/key", "POST")
    assert not runtime_modes.requires_instrumentation("/input/mouse/click", "POST")
    assert not runtime_modes.requires_instrumentation("/input/trace/stop", "POST")
    assert not runtime_modes.requires_instrumentation("/recording/stop", "POST")

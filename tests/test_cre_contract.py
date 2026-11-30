"""CRE-internal SAP projection: effect proof, identity and authority never inferred."""

import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient

from api.core import cre_contract
from api.core.models import ControlMode, ControlPolicyMode, UserIntent
from api.routers import cre
from api.server import app

client = TestClient(app)
READER = {"X-API-Key": "observer-fixture-token"}
WRITER = {"X-API-Key": "writer-fixture-token"}
PROVIDER = {"state": "not-installed", "wire_compatible": False}


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    monkeypatch.setenv("API_TOKEN", "writer-fixture-token")
    monkeypatch.setenv("API_READONLY_TOKEN", "observer-fixture-token")
    monkeypatch.setenv("WINEBOT_RUNTIME_MODE", "runtime")
    monkeypatch.setenv("WINEBOT_SOURCE_REVISION", "a" * 40)
    monkeypatch.setattr(cre.wininspect, "provider_status", lambda: PROVIDER.copy())


def _by_id(group, identifier):
    return next(x for x in group if x["id"] == identifier)


def _fake_state(*, intent=UserIntent.WAIT, session="unknown"):
    return SimpleNamespace(
        session_id=session, user_intent=intent, control_mode=ControlMode.USER,
        effective_control_mode=ControlPolicyMode.HYBRID,
    )


def test_authentication_and_readonly_role_are_preserved():
    assert client.get("/cre/capabilities").status_code == 401
    assert client.get("/cre/snapshot").status_code == 401
    assert client.get("/cre/capabilities", headers=READER).status_code == 200
    assert client.get("/cre/snapshot", headers=WRITER).status_code == 200
    # The existing global API role check still forbids mutation with an
    # observer credential.  No CRE-specific mutation route is created.
    assert client.post("/input/key", headers=READER,
                       json={"keys": "MUST_NOT_DELIVER"}).status_code == 403
    routes = [x for x in app.routes if getattr(x, "path", "").startswith("/cre/")]
    assert len(routes) == 2
    assert all(x.methods == {"GET"} for x in routes)


def test_runtime_inventory_identifies_gaps_without_claiming_effects():
    data = client.get("/cre/capabilities", headers=READER).json()
    assert data["contract"] == "winebot.cre.sap/1"
    assert data["source_revision"] == "a" * 40
    assert data["mode"] == "runtime"
    assert "cre.products/1" not in json.dumps(data)
    for category in ("sensors", "actuators", "protectors"):
        identifiers = [x["id"] for x in data[category]]
        assert len(identifiers) == len(set(identifiers))
        assert all(x["state"] and x["source"] and x["scope"] for x in data[category])
    assert _by_id(data["sensors"], "input.windows-hook")["state"] == "disabled"
    assert _by_id(data["sensors"], "guest-kernel")["state"] == "not-connected"
    assert _by_id(data["actuators"], "debugger.step")["state"] == "not-connected"
    assert _by_id(data["actuators"], "input.key")["verified_effect"] == "not-guaranteed"
    assert _by_id(data["protectors"], "input.exact-target-identity")["state"] == "known-gap"
    assert _by_id(data["protectors"], "input.independent-postcondition")["state"] == "external-verifier-required"
    assert _by_id(data["protectors"], "lifecycle.trusted-writer-and-stop")["state"] == "not-integrated"


def test_instrumented_is_not_an_attested_wininspect_provider(monkeypatch):
    monkeypatch.setenv("WINEBOT_RUNTIME_MODE", "instrumented")
    with patch.object(cre.wininspect, "ensure_daemon") as startup, \
         patch.object(cre.wininspect, "request") as rpc:
        data = client.get("/cre/capabilities", headers=READER).json()
        assert _by_id(data["sensors"], "input.windows-hook")["state"] == "configured-not-delivery-qualified"
        assert _by_id(data["actuators"], "input.windows-hook-toggle")["state"] == "operator-gated-conditional"
        assert _by_id(data["sensors"], "wininspect.window-events")["state"] == "not-installed"
        startup.assert_not_called()
        rpc.assert_not_called()
    monkeypatch.setattr(cre.wininspect, "provider_status",
                        lambda: {"state": "wire-compatible", "wire_compatible": True,
                                 "identity": "PRIVATE_PROVIDER"})
    data = client.get("/cre/capabilities", headers=READER).json()
    sensor = _by_id(data["sensors"], "wininspect.window-events")
    assert sensor["state"] == "provider-wire-unverified"
    assert sensor["event_delivery"] == "unverified"
    assert "PRIVATE_PROVIDER" not in json.dumps(data)


def test_snapshot_is_bounded_and_reads_stop_without_changing_broker(monkeypatch, tmp_path):
    session = tmp_path / "synthetic-session"
    session.mkdir()
    monkeypatch.setenv("WINEBOT_RUNTIME_MODE", "instrumented")
    monkeypatch.setattr(cre_contract, "read_session_dir", lambda: str(session))
    monkeypatch.setattr(cre_contract.broker, "get_state",
                        lambda: _fake_state(intent=UserIntent.STOP_NOW,
                                            session="synthetic-session"))
    witness = Mock(return_value=True)
    monkeypatch.setattr(cre_contract, "input_trace_windows_running", witness)
    with patch.object(cre_contract.broker, "check_access") as mutation, \
         patch.object(cre.wininspect, "ensure_daemon") as startup:
        data = client.get("/cre/snapshot", headers=READER).json()
        mutation.assert_not_called()
        startup.assert_not_called()
    assert data["contract"] == "winebot.cre.sap/1"
    assert data["session"]["present"] is True
    assert data["session"]["incarnation"] == "not-attested"
    assert data["broker"]["stop_requested"] is True
    assert data["broker"]["lease_admission"] == "denied-by-stop"
    assert data["broker"]["target_identity_verified"] is False
    assert data["input_hook"]["state"] == "process-observed"
    assert data["input_hook"]["event_delivery"] == "not-proven-by-process-status"
    assert data["protection"]["stop_gate"] == "requested-not-retirement-proof"
    assert data["protection"]["exact_target_binding"] == "known-gap"
    assert data["independent_attestation"] is False
    assert data["sequence"] is None and data["event_loss"] == "unmeasured"
    witness.assert_called_once_with(str(session))


def test_snapshot_unknown_session_never_probes_pid(monkeypatch):
    monkeypatch.setenv("WINEBOT_RUNTIME_MODE", "instrumented")
    monkeypatch.setattr(cre_contract, "read_session_dir", lambda: "/not/real/private/path")
    monkeypatch.setattr(cre_contract.broker, "get_state", lambda: _fake_state())
    witness = Mock()
    monkeypatch.setattr(cre_contract, "input_trace_windows_running", witness)
    result = client.get("/cre/snapshot", headers=READER).json()
    assert result["session"]["present"] is False
    assert result["input_hook"]["state"] == "not-observed"
    witness.assert_not_called()


def test_no_identifiers_credentials_paths_or_raw_events_exported(monkeypatch):
    monkeypatch.setenv("API_TOKEN", "PRIVATE_WRITER_CREDENTIAL")
    monkeypatch.setenv("API_READONLY_TOKEN", "PRIVATE_READER_CREDENTIAL")
    monkeypatch.setenv("WINEBOT_SOURCE_REVISION", "not-a-source-pin")
    monkeypatch.setattr(cre_contract, "read_session_dir", lambda: "/private/absolute/session")
    monkeypatch.setattr(cre_contract.broker, "get_state", lambda: _fake_state())
    reader = {"X-API-Key": "PRIVATE_READER_CREDENTIAL"}
    one = client.get("/cre/capabilities", headers=reader)
    two = client.get("/cre/snapshot", headers=reader)
    assert one.status_code == two.status_code == 200
    assert one.json()["source_revision"] == two.json()["source_revision"] == "unknown"
    visible = one.text + two.text
    for secret in ("PRIVATE_WRITER_CREDENTIAL", "PRIVATE_READER_CREDENTIAL",
                   "/private/absolute/session", "PRIVATE_PROVIDER"):
        assert secret not in visible


@pytest.mark.parametrize("name,data", [
    ("missing-pid", {"memory.events": "max 1\noom 0\noom_kill 0\n"}),
    ("bad-value", {"memory.events": "max SECRET\noom 0\noom_kill 0\n",
                   "pids.events": "max 0\n"}),
    ("duplicate", {"memory.events": "max 1\nmax 2\noom 0\noom_kill 0\n",
                   "pids.events": "max 0\n"}),
    ("negative", {"memory.events": "max -1\noom 0\noom_kill 0\n",
                  "pids.events": "max 0\n"}),
    ("oversized", {"memory.events": "z" * 4097, "pids.events": "max 0\n"}),
])
def test_corrupt_cgroup_is_unavailable_not_safe(tmp_path, name, data):
    for path, content in data.items():
        (tmp_path / path).write_text(content, encoding="utf-8")
    result = cre_contract._resource_events(tmp_path)
    assert result["state"] == "unavailable", name
    assert result["external_corroboration"] == "not-established"
    assert result["memory_oom_kill_events"] is None


def test_cgroup_counter_read_is_only_local_vantage(tmp_path):
    (tmp_path / "memory.events").write_text("low 0\nhigh 0\nmax 4\noom 1\noom_kill 0\n")
    (tmp_path / "pids.events").write_text("max 2\n")
    result = cre_contract._resource_events(tmp_path)
    assert result["state"] == "sampled"
    assert result["memory_max_events"] == 4
    assert result["memory_oom_events"] == 1
    assert result["pids_max_events"] == 2
    assert result["external_corroboration"] == "not-established"

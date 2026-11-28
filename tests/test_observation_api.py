from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routers import observation


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("WINEBOT_RUNTIME_MODE", "instrumented")
    monkeypatch.setenv("API_TOKEN", "writer-token")
    monkeypatch.setenv("API_READONLY_TOKEN", "reader-token")
    session = tmp_path / "session-one"
    session.mkdir()
    monkeypatch.setattr(observation, "read_session_dir", lambda: str(session))
    monkeypatch.setattr(observation.broker, "get_state", lambda: SimpleNamespace(session_id="session-one"))
    app = FastAPI()
    app.include_router(observation.router)
    return TestClient(app)


HEADERS = {"X-API-Key": "reader-token"}


def opened():
    return {"stream": "provider-stream-one", "after_sequence": 3}


def test_observer_requires_configured_token_and_instrumented_mode(client, monkeypatch):
    provider = Mock()
    monkeypatch.setattr(observation.wininspect, "provider_status", provider)
    assert client.get("/observation/capabilities").status_code == 401
    monkeypatch.setenv("WINEBOT_RUNTIME_MODE", "runtime")
    assert client.get("/observation/capabilities", headers=HEADERS).status_code == 409
    provider.assert_not_called()


def test_observer_no_token_configuration_is_closed(client, monkeypatch):
    monkeypatch.delenv("API_TOKEN")
    monkeypatch.delenv("API_READONLY_TOKEN")
    monkeypatch.setattr(observation.config, "API_TOKEN", None)
    assert client.get("/observation/capabilities", headers=HEADERS).status_code == 401


def test_capabilities_does_not_start_or_claim_event_delivery(client, monkeypatch):
    monkeypatch.setattr(observation.wininspect, "provider_status", lambda: {"wire_compatible": False, "state": "not-installed"})
    start = Mock()
    monkeypatch.setattr(observation.wininspect, "observer_open", start)
    result = client.get("/observation/capabilities", headers=HEADERS).json()
    assert result["provider"]["state"] == "not-installed"
    assert result["event_delivery"] == "unverified"
    assert result["actuation_authority"] is False
    start.assert_not_called()


def test_open_poll_binds_cursor_to_session_and_reuses_original_consumer(client, monkeypatch):
    monkeypatch.setattr(observation.wininspect, "observer_open", opened)
    poll = Mock(return_value={"contract": "wininspect.observer.read.v0", "next_sequence": 4,
                              "events": [{"kind": "window.shown"}], "status": "observed"})
    monkeypatch.setattr(observation.wininspect, "observer_poll", poll)
    result = client.get("/observation/open", headers=HEADERS)
    assert result.status_code == 200
    cursor = result.json()["cursor"]
    received = client.get("/observation/poll", params={"cursor": cursor, "max_events": 4}, headers=HEADERS)
    assert received.status_code == 200
    poll.assert_called_once_with("provider-stream-one", 3, 4)
    assert received.json()["observation"]["next_sequence"] == 4
    assert received.json()["actuation_authority"] is False
    assert received.json()["provider_attestation"] == "not-established"
    assert received.json()["cursor"] != cursor


def test_forged_cursor_rejected_before_provider_read(client, monkeypatch):
    poll = Mock()
    monkeypatch.setattr(observation.wininspect, "observer_poll", poll)
    result = client.get("/observation/poll", params={"cursor": "Zm9yZ2Vk"}, headers=HEADERS)
    assert result.status_code == 409
    poll.assert_not_called()


def test_cursor_from_previous_session_is_rejected(client, monkeypatch, tmp_path):
    monkeypatch.setattr(observation.wininspect, "observer_open", opened)
    cursor = client.get("/observation/open", headers=HEADERS).json()["cursor"]
    other = tmp_path / "session-two"
    other.mkdir()
    monkeypatch.setattr(observation, "read_session_dir", lambda: str(other))
    monkeypatch.setattr(observation.broker, "get_state", lambda: SimpleNamespace(session_id="session-two"))
    poll = Mock()
    monkeypatch.setattr(observation.wininspect, "observer_poll", poll)
    assert client.get("/observation/poll", params={"cursor": cursor}, headers=HEADERS).status_code == 409
    poll.assert_not_called()


def test_handover_during_read_does_not_release_old_events(client, monkeypatch):
    monkeypatch.setattr(observation.wininspect, "observer_open", opened)
    cursor = client.get("/observation/open", headers=HEADERS).json()["cursor"]

    def handover(*_args):
        monkeypatch.setattr(observation.broker, "get_state", lambda: SimpleNamespace(session_id="session-two"))
        return {"next_sequence": 4, "events": [{"kind": "DO_NOT_RELEASE"}]}

    monkeypatch.setattr(observation.wininspect, "observer_poll", handover)
    result = client.get("/observation/poll", params={"cursor": cursor}, headers=HEADERS)
    assert result.status_code == 409
    assert "DO_NOT_RELEASE" not in result.text


def test_provider_gap_requires_reinspection_and_never_echoes_raw_error(client, monkeypatch):
    monkeypatch.setattr(observation.wininspect, "observer_open", opened)
    cursor = client.get("/observation/open", headers=HEADERS).json()["cursor"]
    poll = Mock(side_effect=observation.wininspect.WinInspectRPCError("E_OBSERVER_GAP", "PRIVATE_RAW_TRACE"))
    monkeypatch.setattr(observation.wininspect, "observer_poll", poll)
    result = client.get("/observation/poll", params={"cursor": cursor}, headers=HEADERS)
    assert result.status_code == 503
    assert result.json()["detail"]["reinspect_required"] is True
    assert result.json()["detail"]["code"] == "E_OBSERVER_GAP"
    assert "PRIVATE_RAW_TRACE" not in result.text


def test_no_http_event_ingestion_or_actuator_is_created(client):
    for path in ("/observation/open", "/observation/poll", "/observation/capabilities"):
        assert client.post(path, headers=HEADERS, json={}).status_code == 405

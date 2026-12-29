import asyncio
import os
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.core.broker import InputBroker
from api.routers import observation


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("WINEBOT_RUNTIME_MODE", "instrumented")
    monkeypatch.setenv("API_TOKEN", "writer-token")
    monkeypatch.setenv("API_READONLY_TOKEN", "reader-token")
    session = tmp_path / "session-one"
    session.mkdir()
    (session / "session.state").write_text("active")
    pointer = tmp_path / "pointer"
    pointer.write_text(str(session))
    monkeypatch.setattr(observation.files, "SESSION_FILE", str(pointer))
    monkeypatch.setattr(observation, "broker", InputBroker())
    asyncio.run(observation.broker.update_session("session-one", True))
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
    (other / "session.state").write_text("active")
    Path(observation.files.SESSION_FILE).write_text(str(other))
    asyncio.run(observation.broker.update_session("session-two", True))
    poll = Mock()
    monkeypatch.setattr(observation.wininspect, "observer_poll", poll)
    assert client.get("/observation/poll", params={"cursor": cursor}, headers=HEADERS).status_code == 409
    poll.assert_not_called()


def test_handover_during_read_does_not_release_old_events(client, monkeypatch):
    monkeypatch.setattr(observation.wininspect, "observer_open", opened)
    cursor = client.get("/observation/open", headers=HEADERS).json()["cursor"]

    def handover(*_args):
        asyncio.run(observation.broker.update_session("session-two", True))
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


def _continuity_transport(sequences, next_sequence, calls):
    def request(method, params=None):
        calls.append((method, params))
        if method == "observer.open":
            return {"result": {
                "contract": "wininspect.observer.read.v0",
                "stream": "provider-stream-one",
                "after_sequence": 3,
                "cursor_mode": "explicit_stream_and_offset",
            }}
        assert method == "observer.poll"
        return {"result": {
            "contract": "wininspect.observer.read.v0",
            "status": "observed" if sequences else "idle",
            "next_sequence": next_sequence,
            "reinspect_required": False,
            "events": [{
                "contract": "observer.portable.v0",
                "stream": "provider-stream-one",
                "source": "win32.setwineventhook",
                "sequence": sequence,
                "status": "observed",
                "kind": "window.shown",
            } for sequence in sequences],
        }}
    return request


@pytest.mark.parametrize("sequences,next_sequence", [
    ([], 5),
    ([5], 5),
    ([4, 6], 6),
    ([4], 5),
])
def test_consumer_discontinuity_never_issues_http_cursor(
    client, monkeypatch, sequences, next_sequence,
):
    calls = []
    monkeypatch.setattr(
        observation.wininspect, "request",
        _continuity_transport(sequences, next_sequence, calls),
    )
    opened = client.get("/observation/open", headers=HEADERS)
    assert opened.status_code == 200
    cursor = opened.json()["cursor"]
    result = client.get(
        "/observation/poll", params={"cursor": cursor, "max_events": 4},
        headers=HEADERS,
    )
    assert result.status_code == 503
    assert result.json() == {"detail": {
        "code": "E_OBSERVER_UNAVAILABLE",
        "reinspect_required": True,
        "message": "Observation unavailable; reinspect and reopen",
    }}
    assert calls == [
        ("observer.open", None),
        ("observer.poll", {
            "stream": "provider-stream-one",
            "after_sequence": 3, "max_events": 4,
        }),
    ]


@pytest.mark.parametrize("sequences,next_sequence", [
    ([], 3),
    ([4], 4),
    ([4, 5], 5),
])
def test_consumer_continuity_issues_only_accounted_http_cursor(
    client, monkeypatch, sequences, next_sequence,
):
    calls = []
    monkeypatch.setattr(
        observation.wininspect, "request",
        _continuity_transport(sequences, next_sequence, calls),
    )
    opened = client.get("/observation/open", headers=HEADERS)
    assert opened.status_code == 200
    cursor = opened.json()["cursor"]
    result = client.get(
        "/observation/poll", params={"cursor": cursor, "max_events": 4},
        headers=HEADERS,
    )
    assert result.status_code == 200
    body = result.json()
    assert body["observation"]["next_sequence"] == next_sequence
    assert [event["sequence"] for event in body["observation"]["events"]] == sequences
    assert body["actuation_authority"] is False
    assert body["provider_attestation"] == "not-established"
    assert (body["cursor"] == cursor) == (not sequences)
    # Round-trip the returned opaque cursor through the actual route.
    monkeypatch.setattr(
        observation.wininspect, "request",
        _continuity_transport([], next_sequence, calls),
    )
    again = client.get(
        "/observation/poll", params={"cursor": body["cursor"], "max_events": 4},
        headers=HEADERS,
    )
    assert again.status_code == 200
    assert again.json()["cursor"] == body["cursor"]
    assert calls[-1] == ("observer.poll", {
        "stream": "provider-stream-one",
        "after_sequence": next_sequence, "max_events": 4,
    })


@pytest.mark.parametrize("error", [ConnectionRefusedError, ConnectionResetError, TimeoutError])
def test_capability_transport_disconnect_requires_reinspection(client, monkeypatch, error):
    monkeypatch.setattr(
        observation.wininspect, "provider_status",
        lambda: {"wire_compatible": True, "state": "wire-compatible"},
    )
    request = Mock(side_effect=error("SYNTHETIC_RAW"))
    monkeypatch.setattr(observation.wininspect, "request", request)
    result = client.get("/observation/capabilities", headers=HEADERS)
    assert result.status_code == 503
    assert result.json() == {"detail": {
        "code": "E_OBSERVER_UNAVAILABLE",
        "reinspect_required": True,
        "message": "Observation unavailable; reinspect and reopen",
    }}
    assert "SYNTHETIC_RAW" not in result.text
    request.assert_called_once_with("observer.capabilities", start=False)


def test_capability_transport_success_does_not_start_or_attest(client, monkeypatch):
    monkeypatch.setattr(
        observation.wininspect, "provider_status",
        lambda: {"wire_compatible": True, "state": "wire-compatible"},
    )
    request = Mock(return_value={"result": {
        "contract": "wininspect.observer.read.v0",
        "actuation_authority": False, "state": "ready", "raw": "SYNTHETIC_RAW",
    }})
    monkeypatch.setattr(observation.wininspect, "request", request)
    result = client.get("/observation/capabilities", headers=HEADERS)
    assert result.status_code == 200
    assert result.json()["actuation_authority"] is False
    assert result.json()["event_delivery"] == "unverified"
    assert result.json()["observer"]["state"] == "ready"
    assert "SYNTHETIC_RAW" not in result.text
    request.assert_called_once_with("observer.capabilities", start=False)


@pytest.mark.parametrize("during", [False, True])
def test_same_name_reactivation_invalidates_cursor(client, monkeypatch, during):
    monkeypatch.setattr(observation.wininspect, "observer_open", opened)
    cursor = client.get("/observation/open", headers=HEADERS).json()["cursor"]

    def transition():
        asyncio.run(observation.broker.update_session("session-two", True))
        asyncio.run(observation.broker.update_session("session-one", True))

    def provider(*_args):
        transition()
        return {"next_sequence": 4, "events": [{"kind": "DO_NOT_RELEASE"}]}

    poll = Mock(side_effect=provider)
    monkeypatch.setattr(observation.wininspect, "observer_poll", poll)
    if not during:
        transition()
    response = client.get("/observation/poll", params={"cursor": cursor}, headers=HEADERS)
    assert response.status_code == 409
    assert "DO_NOT_RELEASE" not in response.text
    assert poll.call_count == int(during)


@pytest.mark.parametrize("change", ["pointer", "directory", "suspended", "pending", "restart"])
def test_observation_refuses_changed_receipt(client, monkeypatch, tmp_path, change):
    monkeypatch.setattr(observation.wininspect, "observer_open", opened)
    cursor = client.get("/observation/open", headers=HEADERS).json()["cursor"]
    pointer = Path(observation.files.SESSION_FILE)
    target = Path(pointer.read_text())
    if change == "pointer":
        replacement = tmp_path / "replacement"
        replacement.write_text(str(target))
        os.replace(replacement, pointer)
    elif change == "directory":
        target.rename(tmp_path / "retained")
        target.mkdir()
        (target / "session.state").write_text("active")
    elif change == "suspended":
        (target / "session.state").write_text("suspended")
    elif change == "pending":
        (target / "session.transition.json").write_text("{}")
    else:
        monkeypatch.setattr(observation, "_CURSOR_KEY", b"new-process-key" * 2)
    poll = Mock()
    monkeypatch.setattr(observation.wininspect, "observer_poll", poll)
    response = client.get("/observation/poll", params={"cursor": cursor}, headers=HEADERS)
    assert response.status_code == 409
    poll.assert_not_called()


@pytest.mark.skipif(os.name != "posix", reason="Linux cooperative lock witness")
def test_observer_refuses_busy_transaction(client, monkeypatch):
    provider = Mock()
    monkeypatch.setattr(observation.wininspect, "observer_open", provider)
    with observation.session_transaction_fence() as acquired:
        assert acquired
        response = client.get("/observation/open", headers=HEADERS)
    assert response.status_code == 409
    provider.assert_not_called()

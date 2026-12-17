import json
import os
import threading
import time
from pathlib import Path
from unittest.mock import patch

from fastapi.encoders import jsonable_encoder
from fastapi.testclient import TestClient

from api.core.models import InputTraceStartModel, InputTraceStopModel
from api.routers import input as input_router
from api.server import app

client = TestClient(app)


def _write_jsonl(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        for row in rows:
            if isinstance(row, str):
                f.write(row + "\n")
            else:
                f.write(json.dumps(row) + "\n")


def test_input_events_tail_is_bounded_and_filtered(tmp_path):
    session_dir = tmp_path / "session-1"
    log_path = session_dir / "logs" / "input_events.jsonl"
    rows = [
        {"timestamp_epoch_ms": 1, "origin": "agent", "event": "a1"},
        {"timestamp_epoch_ms": 2, "origin": "user", "event": "u1"},
        {"timestamp_epoch_ms": 3, "origin": "agent", "event": "a2"},
        {"timestamp_epoch_ms": 4, "origin": "user", "event": "u2"},
        {"timestamp_epoch_ms": 5, "origin": "agent", "event": "a3"},
        "not-json",
        {"timestamp_epoch_ms": 6, "origin": "agent", "event": "a4"},
    ]
    _write_jsonl(log_path, rows)

    with patch.dict(os.environ, {"API_TOKEN": "test-token"}):
        with patch("api.routers.input.read_session_dir", return_value=str(session_dir)):
            response = client.get(
                "/input/events?limit=3&origin=agent",
                headers={"X-API-Key": "test-token"},
            )

    assert response.status_code == 200
    payload = response.json()
    assert payload["log_path"].endswith("input_events.jsonl")
    assert [item["event"] for item in payload["events"]] == ["a3", "a4"]


def test_input_events_ignore_non_object_json_records(tmp_path):
    session_dir = tmp_path / "session-object-records"
    log_path = session_dir / "logs" / "input_events.jsonl"
    old = {"timestamp_epoch_ms": 1, "origin": "agent", "event": "old"}
    user = {"timestamp_epoch_ms": 2, "origin": "user", "event": "user"}
    recent = {
        "timestamp_epoch_ms": 3,
        "origin": "agent",
        "event": "recent",
        "extension": {"preserved": True},
    }
    _write_jsonl(
        log_path,
        [old, None, 17, [1], True, '"scalar"', "not-json", user, recent],
    )

    with patch.dict(os.environ, {"API_TOKEN": "test-token"}), patch(
        "api.routers.input.read_session_dir", return_value=str(session_dir)
    ):
        for query, expected in (
            ("limit=9", [old, user, recent]),
            ("limit=9&origin=agent", [old, recent]),
            ("limit=9&since_epoch_ms=2", [user, recent]),
            ("limit=3", [user, recent]),
        ):
            response = client.get(
                f"/input/events?{query}", headers={"X-API-Key": "test-token"}
            )
            assert response.status_code == 200
            assert response.json()["events"] == expected
            assert response.json()["log_path"] == str(log_path)


def test_lifecycle_events_tail_ignores_invalid_json(tmp_path):
    session_dir = tmp_path / "session-2"
    log_path = session_dir / "logs" / "lifecycle.jsonl"
    rows = [
        {"kind": "k1"},
        {"kind": "k2"},
        {"kind": "k3"},
        "bad-json",
        {"kind": "k4"},
    ]
    _write_jsonl(log_path, rows)

    with patch.dict(os.environ, {"API_TOKEN": "test-token"}), patch(
        "api.routers.lifecycle.read_session_dir", return_value=str(session_dir)
    ):
        response = client.get(
            "/lifecycle/events?limit=3",
            headers={"X-API-Key": "test-token"},
        )

    assert response.status_code == 200
    payload = response.json()
    assert [item["kind"] for item in payload["events"]] == ["k2", "k3", "k4"]


def test_input_trace_start_concurrent_calls_spawn_once(tmp_path):
    session_dir = tmp_path
    state = {"running": False}
    results = []

    class FakeProc:
        pid = 4242

    def fake_running(_session_dir):
        return state["running"]

    def fake_popen(_cmd):
        # Delay helps overlap thread execution and exercise the lock path.
        time.sleep(0.02)
        state["running"] = True
        return FakeProc()

    def invoke_start():
        result = input_router.input_trace_start(
            InputTraceStartModel(session_dir=str(session_dir))
        )
        results.append(result["status"])

    with patch("api.routers.input.input_trace_running", side_effect=fake_running):
        with patch("api.routers.input.input_trace_pid", return_value=4242):
            with patch(
                "api.routers.input.subprocess.Popen", side_effect=fake_popen
            ) as mock_popen:
                with patch("api.routers.input.manage_process"):
                    with patch("api.routers.input.append_lifecycle_event"):
                        t1 = threading.Thread(target=invoke_start)
                        t2 = threading.Thread(target=invoke_start)
                        t1.start()
                        t2.start()
                        t1.join()
                        t2.join()

    assert mock_popen.call_count == 1
    assert sorted(results) == ["already_running", "started"]


def test_input_trace_stop_concurrent_calls_stop_once(tmp_path):
    session_dir = tmp_path
    state = {"running": True}
    results = []

    def fake_running(_session_dir):
        return state["running"]

    def fake_safe_command(_cmd):
        state["running"] = False
        return {"ok": True}

    def invoke_stop():
        result = input_router.input_trace_stop(
            InputTraceStopModel(session_dir=str(session_dir))
        )
        results.append(result["status"])

    with patch("api.routers.input.input_trace_running", side_effect=fake_running), patch(
        "api.routers.input.safe_command", side_effect=fake_safe_command
    ) as mock_safe, patch("api.routers.input.append_lifecycle_event"):
        t1 = threading.Thread(target=invoke_stop)
        t2 = threading.Thread(target=invoke_stop)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

    assert mock_safe.call_count == 1
    assert sorted(results) == ["already_stopped", "stopped"]


def test_input_events_ignore_unserializable_json_objects(tmp_path):
    session_dir = tmp_path / "session-response-safe"
    log_path = session_dir / "logs" / "input_events.jsonl"
    old = {"timestamp_epoch_ms": 1, "origin": "agent", "event": "old"}
    user = {"timestamp_epoch_ms": 2, "origin": "user", "event": "user"}
    recent = {
        "timestamp_epoch_ms": 3,
        "origin": "agent",
        "event": "recent",
        "extension": {"text": "ไทย", "number": 1.25},
    }
    invalid_values = [
        "NaN",
        "Infinity",
        "-Infinity",
        '{"nested":[1e999]}',
        r'"\ud800"',
        r'{"\udfff":true}',
        "9" * 5000,
        "[" * 10000 + "0" + "]" * 10000,
        '{"x":' * 10000 + "0" + "}" * 10000,
    ]
    invalid_rows = [
        '{"origin":"agent","timestamp_epoch_ms":2,"v":' + value + "}"
        for value in invalid_values
    ]
    _write_jsonl(log_path, [old, *invalid_rows, user, recent])
    limit = len(invalid_rows) + 3

    with patch.dict(os.environ, {"API_TOKEN": "test-token"}), patch(
        "api.routers.input.read_session_dir", return_value=str(session_dir)
    ):
        for query, expected in (
            (f"limit={limit}", [old, user, recent]),
            (f"limit={limit}&origin=agent", [old, recent]),
            (f"limit={limit}&since_epoch_ms=2", [user, recent]),
            ("limit=3", [user, recent]),
        ):
            response = client.get(
                f"/input/events?{query}", headers={"X-API-Key": "test-token"}
            )
            assert response.status_code == 200
            assert response.json() == {"events": expected, "log_path": str(log_path)}


def test_input_events_guard_framework_encoding(tmp_path):
    session_dir = tmp_path / "session-framework-encoding"
    log_path = session_dir / "logs" / "input_events.jsonl"
    old = {"timestamp_epoch_ms": 1, "origin": "agent", "event": "old"}
    bad = {"timestamp_epoch_ms": 2, "origin": "agent", "event": "bad"}
    recent = {
        "timestamp_epoch_ms": 3,
        "origin": "user",
        "event": "recent",
        "extension": {"_sa_hidden": 1, "visible": "ไทย", "number": 1.25},
    }
    _write_jsonl(log_path, [old, bad, recent])
    expected = jsonable_encoder({"events": [old, recent], "log_path": str(log_path)})

    def encode_record(payload):
        # Independent deterministic control for the framework failure boundary.
        if payload["events"][0]["event"] == "bad":
            raise RecursionError("synthetic encoder failure")
        return jsonable_encoder(payload)

    with (
        patch.dict(os.environ, {"API_TOKEN": "test-token"}),
        patch("api.routers.input.read_session_dir", return_value=str(session_dir)),
        patch("api.routers.input.jsonable_encoder", side_effect=encode_record),
    ):
        response = client.get(
            "/input/events?limit=3", headers={"X-API-Key": "test-token"}
        )
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.headers["X-Request-ID"]
    assert response.json() == expected


def test_lifecycle_events_isolate_invalid_records(tmp_path):
    session_dir = tmp_path / "session-lifecycle-invalid"
    log_path = session_dir / "logs" / "lifecycle.jsonl"
    old = {"kind": "started", "message": "ไทย"}
    recent = {"kind": "stopped", "extension": {"text": "Grüße", "number": 1.25}}
    invalid_values = [
        "NaN",
        "Infinity",
        "-Infinity",
        '{"nested":[1e999]}',
        r'"\ud800"',
        r'{"\udfff":true}',
        "9" * 5000,
        "[" * 10000 + "0" + "]" * 10000,
        '{"x":' * 10000 + "0" + "}" * 10000,
    ]
    invalid_rows = ['{"kind":"bad","v":' + value + "}" for value in invalid_values]
    rows = [old, None, 17, [1], True, '"scalar"', *invalid_rows, "bad-json", recent]
    _write_jsonl(log_path, rows)
    with (
        patch.dict(os.environ, {"API_TOKEN": "test-token"}),
        patch("api.routers.lifecycle.read_session_dir", return_value=str(session_dir)),
    ):
        for limit, expected in ((len(rows), [old, recent]), (2, [old, recent]), (1, [recent])):
            response = client.get(
                f"/lifecycle/events?limit={limit}", headers={"X-API-Key": "test-token"}
            )
            assert response.status_code == 200
            assert response.headers["content-type"] == "application/json"
            assert response.headers["X-Request-ID"]
            assert response.json() == {"events": expected}


def test_lifecycle_events_guard_framework_encoding(tmp_path):
    session_dir = tmp_path / "session-lifecycle-encoding"
    log_path = session_dir / "logs" / "lifecycle.jsonl"
    old = {"kind": "started"}
    bad = {"kind": "bad"}
    recent = {"kind": "stopped", "extension": {"_sa_hidden": 1, "visible": "ไทย"}}
    _write_jsonl(log_path, [old, bad, recent])
    expected = jsonable_encoder({"events": [old, recent]})

    def encode_record(payload):
        if payload["events"][0]["kind"] == "bad":
            raise RecursionError("synthetic encoder failure")
        return jsonable_encoder(payload)

    with (
        patch.dict(os.environ, {"API_TOKEN": "test-token"}),
        patch("api.routers.lifecycle.read_session_dir", return_value=str(session_dir)),
        patch("api.routers.lifecycle.jsonable_encoder", side_effect=encode_record),
    ):
        response = client.get("/lifecycle/events?limit=3", headers={"X-API-Key": "test-token"})
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.headers["X-Request-ID"]
    assert response.json() == expected


def test_lifecycle_journal_committed_strict_bounded_records(tmp_path, caplog):
    from api.utils.files import LIFECYCLE_RECORD_MAX_BYTES, LIFECYCLE_TAIL_MAX_BYTES

    session_dir = tmp_path / "session-journal"
    path = session_dir / "logs" / "lifecycle.jsonl"
    path.parent.mkdir(parents=True)
    valid = '{"kind":"ok","message":"ไทย Grüße"}'.encode()
    path.write_bytes(
        b"x" * (LIFECYCLE_TAIL_MAX_BYTES + 100) + b"\n"
        + b'{"kind":"\xff"}\n'
        + b'{"kind":"ambiguous","kind":"other"}\n'
        + b'{"nested":{"v":1,"v":2}}\n'
        + b'{"kind":"' + b"x" * LIFECYCLE_RECORD_MAX_BYTES + b'"}\n'
        + valid + b'\n{"kind":"unfinished"}'
    )
    with (
        patch.dict(os.environ, {"API_TOKEN": "test-token"}),
        patch("api.routers.lifecycle.read_session_dir", return_value=str(session_dir)),
    ):
        response = client.get("/lifecycle/events?limit=10", headers={"X-API-Key": "test-token"})
        assert response.status_code == 200
        assert response.json() == {"events": [{"kind": "ok", "message": "ไทย Grüße"}]}
        assert "Lifecycle journal rejected records: 4" in caplog.text
        assert "Lifecycle journal tail budget exhausted" in caplog.text
        assert "Lifecycle journal has incomplete trailing record" in caplog.text
        with path.open("ab") as handle:
            handle.write(b"\n")
        response = client.get("/lifecycle/events?limit=2", headers={"X-API-Key": "test-token"})
        assert response.json() == {"events": [
            {"kind": "ok", "message": "ไทย Grüße"}, {"kind": "unfinished"}
        ]}


def test_lifecycle_journal_producer_refuses_invalid_and_reports_failure(tmp_path, caplog):
    from api.utils.files import LIFECYCLE_RECORD_MAX_BYTES, append_lifecycle_event

    session_dir = str(tmp_path)
    append_lifecycle_event(session_dir, "ok", "ไทย Grüße")
    path = tmp_path / "logs" / "lifecycle.jsonl"
    original = path.read_bytes()
    assert original.endswith(b"\n")
    assert json.loads(original)["message"] == "ไทย Grüße"
    for extra in (
        {"v": float("nan")},
        {"v": "\ud800"},
        {1: "first", "1": "second"},
        {"v": "x" * LIFECYCLE_RECORD_MAX_BYTES},
    ):
        append_lifecycle_event(session_dir, "bad", "bad", extra=extra)
        assert path.read_bytes() == original
    with patch("builtins.open", side_effect=OSError("private-marker")):
        append_lifecycle_event(session_dir, "bad", "bad")
    assert path.read_bytes() == original
    assert caplog.text.count("Lifecycle journal append failed") == 5
    assert "private-marker" not in caplog.text


def test_lifecycle_tail_preserves_exact_record_boundary(tmp_path):
    from api.utils.files import LIFECYCLE_TAIL_MAX_BYTES, read_lifecycle_tail

    path = tmp_path / "lifecycle.jsonl"
    record = '{"kind":"ok","message":"ไทย Grüße"}'.encode()
    second = b'{"kind":"next"}'
    for tail, expected in (
        (second + b"\n", [record, second]),
        (b"", [record]),
        (b'{"kind":"unfinished"}', [record]),
    ):
        padding = LIFECYCLE_TAIL_MAX_BYTES - len(record) - 1 - len(tail)
        path.write_bytes(b"older\n" + record + b"\n" + b"\n" * padding + tail)
        assert read_lifecycle_tail(str(path), 10) == expected
    path.write_bytes(b"x" * LIFECYCLE_TAIL_MAX_BYTES + b"\n" + second + b"\n")
    assert read_lifecycle_tail(str(path), 10) == [second]
    path.write_bytes(b"x" * (LIFECYCLE_TAIL_MAX_BYTES + 5))
    assert read_lifecycle_tail(str(path), 10) == []

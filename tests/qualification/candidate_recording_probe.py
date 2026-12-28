"""Exercise a candidate capture or independently decode its finalized artifact."""

import json
import os
import re
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import suppress
from pathlib import Path

SESSIONS = Path("/artifacts/sessions")
SESSION_ID = r"session-[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]+-[a-z0-9]{6}(?:-candidate-recording)?"
CAPTURE_ID = r"capture-[0-9a-f]{32}"
WORK_ID = "candidate-recording-journey"
RESOLUTION = "640x360"
phase = "configuration"


def request(path, token, body=None, work_id=None):
    headers = {"X-API-Key": token}
    if work_id:
        headers["X-WineBot-Work-ID"] = work_id
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    req = urllib.request.Request("http://127.0.0.1:8000" + path, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            raw = response.read(262145)
            assert len(raw) <= 262144
            return response.status, response.headers, json.loads(raw)
    except urllib.error.HTTPError as error:
        return error.code, error.headers, None


def wait_for(check, seconds=25):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if value:
            return value
        time.sleep(min(0.25, remaining))
    raise TimeoutError("qualification observation did not converge")


def startup_health_diagnostic(reader):
    """Fixed-class failure evidence only; never export paths, IDs or log text."""
    def bounded(path, limit):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    return None
                raw = stream.read(limit + 1)
            return raw if len(raw) <= limit else None
        except OSError:
            return None

    def flag(value):
        return "yes" if value is True else "no" if value is False else "unknown"

    def process_state(session, name):
        raw = bounded(session / name, 32)
        if raw is None or not re.fullmatch(rb"[1-9][0-9]{0,9}\s*", raw):
            return "missing_or_invalid"
        pid = int(raw)
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()
            return "dead" if fields[0] in {"Z", "X", "x"} else "present"
        except (OSError, IndexError, ValueError):
            return "absent"

    http = "unavailable"
    data = {}
    try:
        code, _, payload = request("/health/recording", reader)
        http = "ok" if code == 200 else "client_error" if 400 <= code < 500 else "other_error"
        if code == 200 and isinstance(payload, dict):
            data = payload
    except Exception:
        pass
    state = data.get("state")
    if state not in ("disabled", "idle", "recording", "paused", "stopping", "stalled"):
        state = "unknown"
    session_status = "unavailable"
    recorder = encoder = "unknown"
    producer = "unknown"
    try:
        pointer = bounded(Path("/tmp/winebot_current_session"), 512)
        session = Path(pointer.decode("utf-8").strip()) if pointer is not None else None
        if (session is not None and session.parent == SESSIONS and re.fullmatch(SESSION_ID, session.name)
                and session.resolve() == session and session.is_dir()):
            session_status = "scoped"
            recorder = process_state(session, "recorder.pid")
            encoder = process_state(session, "ffmpeg.pid")
            log = session / "logs" / "recorder.log"
            raw = bounded(log, 65536) if log.resolve() == log else None
            if raw is not None:
                if b"Traceback (most recent call last)" in raw:
                    producer = "exception"
                elif b"Recording active. Waiting for signal" in raw:
                    producer = "active_marker"
                elif b"Starting ffmpeg:" in raw:
                    producer = "encoder_launch_marker"
                else:
                    producer = "no_known_marker"
    except (OSError, UnicodeError, ValueError, RuntimeError):
        pass
    print(f"WINE11_RECORDER_HEALTH http={http} state={state} enabled={flag(data.get('enabled'))} "
          f"running={flag(data.get('recorder_running'))} session={session_status} "
          f"recorder={recorder} encoder={encoder} producer={producer}", file=sys.stderr)


def startup_capture(recording_is, events):
    """Keep the original acceptance checks, but distinguish failure boundaries."""
    global phase
    phase = "startup_capture_health"
    startup_data = wait_for(lambda: recording_is("recording"))
    phase = "startup_capture_session"
    startup = Path(startup_data["session_dir"])
    assert startup.parent == SESSIONS and re.fullmatch(SESSION_ID, startup.name)
    phase = "startup_capture_events"
    startup_events = wait_for(lambda: events(startup))
    phase = "startup_capture_identity"
    startup_id = startup_events[-1]["capture_id"]
    assert re.fullmatch(CAPTURE_ID, startup_id)
    return startup, startup_id


def exercise(source):
    global phase
    writer, reader = os.environ["API_TOKEN"], os.environ["API_READONLY_TOKEN"]
    assert writer and reader and writer != reader
    assert os.getuid() == 1000 and os.environ["WINEBOT_RUNTIME_MODE"] == "instrumented"
    assert os.environ["WINEBOT_SOURCE_REVISION"] == source and os.environ["WINEBOT_RECORD"] == "1"

    def get(path):
        code, _, data = request(path, reader)
        assert code == 200
        return data

    def recording_is(state, session=None):
        data = get("/health/recording")
        if session is not None:
            assert data["session_dir"] == str(session)
        if data["state"] == state and data["recorder_running"] is (state != "idle"):
            return data
        return None

    def events(session):
        code, _, data = request(f"/logs/tail?source=recorder_events&lines=200&session_id={session.name}", reader)
        if code == 404:
            return []
        assert code == 200
        return [json.loads(line) for line in data["lines"] if line.strip()]

    def mutate(action, work_id, body=None):
        code, headers, result = request(f"/recording/{action}", writer, body or {}, work_id)
        assert code == 200 and result["action"] == action
        op_id = headers["X-WineBot-Operation-ID"]
        request_id = headers["X-Request-ID"]
        assert re.fullmatch(r"op-[0-9a-f]{12}", op_id) and re.fullmatch(r"[0-9a-f-]{36}", request_id)
        assert headers["X-WineBot-Work-ID"] == work_id
        if "operation_id" in result:
            assert result["operation_id"] == op_id

        def terminal():
            state = get(f"/operations/{op_id}")
            assert state["operation_id"] == op_id and state["kind"] == f"recording_{action}"
            assert state["request_id"] == request_id and state["work_id"] == work_id
            assert state["status"] in {"running", "succeeded"}
            return state if state["status"] == "succeeded" else None

        state = wait_for(terminal)
        history = get(f"/operations/{op_id}/events")
        assert history["operation_id"] == op_id and history["work_id"] == work_id
        assert history["request_id"] == request_id
        assert history["events"][0]["event"] == "admitted"
        assert any(item["event"] == "dispatched" for item in history["events"])
        last = history["events"][-1]
        assert last["event"] in {"completed", "reconciled"}
        if action in {"resume", "stop"}:
            assert last["capture_id"] == state["capture_id"]
        return result, op_id, state

    startup, startup_id = startup_capture(recording_is, events)

    phase = "readonly_refusal"
    code, headers, _ = request("/recording/stop", reader, {}, WORK_ID)
    assert code == 403 and "X-WineBot-Operation-ID" not in headers
    assert recording_is("recording", startup)["recorder_running"]
    assert events(startup)[-1]["capture_id"] == startup_id

    phase = "startup_retirement"
    retired, _, state = mutate("stop", "candidate-recording-startup-retirement")
    assert retired["status"] in {"stopped", "stop_requested"} and state["capture_id"] == startup_id
    assert wait_for(lambda: recording_is("idle", startup))["recorder_running"] is False

    phase = "api_start"
    started, start_op, start_state = mutate("start", WORK_ID, {
        "new_session": True, "session_label": "candidate-recording", "resolution": RESOLUTION, "fps": 8,
    })
    assert started["status"] == "started"
    session = Path(started["session_dir"])
    assert session.parent == SESSIONS and re.fullmatch(SESSION_ID, session.name) and session != startup
    assert session.name == started["session_id"] and start_state["session_id"] == session.name
    segment, timeline = started["segment"], started["recording_timeline_id"]
    assert type(segment) is int and 1 <= segment <= 999 and re.fullmatch(r"timeline-[0-9a-f]{32}", timeline)
    assert started["output_file"] == str(session / f"video_{segment:03d}.mkv")

    def producer_event(event, event_phase, after=0):
        for index, item in enumerate(events(session), 1):
            if index > after and (item["event"], item["phase"]) == (event, event_phase):
                return index, item
        return None

    index, observed = wait_for(lambda: producer_event("heartbeat", "capture"))
    capture = observed["capture_id"]
    assert re.fullmatch(CAPTURE_ID, capture) and capture != startup_id
    expected = {
        "capture_id": capture, "work_id": WORK_ID, "operation_id": start_op,
        "request_id": start_state["request_id"], "session_id": session.name,
        "recording_timeline_id": timeline, "segment": segment,
    }

    def assert_producer(record):
        assert all(record[key] == value for key, value in expected.items())

    assert_producer(observed)
    phase = "api_pause"
    paused, pause_op, _ = mutate("pause", WORK_ID)
    assert paused["status"] == "paused" and paused["recording_timeline_id"] == timeline
    index, observed = wait_for(lambda: producer_event("phase", "paused", index))
    assert_producer(observed)
    assert wait_for(lambda: recording_is("paused", session))["recorder_running"]

    phase = "api_resume"
    resumed, resume_op, state = mutate("resume", WORK_ID)
    assert resumed["status"] in {"resumed", "resume_requested"} and resumed["recording_timeline_id"] == timeline
    assert state["capture_id"] == capture and state["session_id"] == session.name
    index, observed = wait_for(lambda: producer_event("phase", "capture", index))
    assert_producer(observed)
    index, observed = wait_for(lambda: producer_event("heartbeat", "capture", index))
    assert_producer(observed)

    phase = "api_stop"
    stopped, stop_op, state = mutate("stop", WORK_ID)
    assert stopped["status"] in {"stopped", "stop_requested"} and stopped["recording_timeline_id"] == timeline
    assert state["capture_id"] == capture and state["session_id"] == session.name
    _, observed = wait_for(lambda: producer_event("completed", "finalize_capture", index))
    assert_producer(observed)
    assert wait_for(lambda: recording_is("idle", session))["recorder_running"] is False
    operation_ids = {start_op, pause_op, resume_op, stop_op}
    assert len(operation_ids) == 4
    assert {item["operation_id"] for item in get(f"/operations?work_id={WORK_ID}")["operations"]} == operation_ids
    # Private input for the independent, read-only media probe.
    print(f"{session.name} {capture} {segment}")


def decode(session_id, capture, segment):
    global phase
    phase = "terminal_receipt"
    assert re.fullmatch(SESSION_ID, session_id) and re.fullmatch(CAPTURE_ID, capture)
    assert re.fullmatch(r"[1-9][0-9]{0,2}", segment)
    session = SESSIONS / session_id
    assert session.is_dir() and session.resolve() == session
    receipt = session / "recorder-captures" / f"{capture}.json"
    assert receipt.is_file() and receipt.resolve() == receipt and receipt.stat().st_size <= 1024
    observed = json.loads(receipt.read_text())
    assert observed["capture_id"] == capture and observed["phase"] == "finalized"
    for name in ("recorder.pid", "ffmpeg.pid", "recorder.finalization.json"):
        assert not (session / name).exists()

    phase = "frame_decode"
    video = session / f"video_{int(segment):03d}.mkv"
    before = video.lstat()
    assert stat.S_ISREG(before.st_mode) and 0 < before.st_size <= 128 * 1024 * 1024
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-threads", "1",
         "-of", "json", "-select_streams", "v:0", "-show_frames", "-show_entries",
         "frame=pts,width,height:format=duration:format_tags=WINEBOT_SESSION_ID", str(video)],
        capture_output=True, timeout=15, check=True,
    )
    assert not probe.stderr
    video_info = json.loads(probe.stdout)
    frames = video_info["frames"]
    assert len(frames) >= 2
    previous = None
    for frame in frames:
        pts = frame["pts"]
        assert type(pts) is int and (previous is None or pts > previous)
        assert f"{frame['width']}x{frame['height']}" == RESOLUTION
        previous = pts
    assert float(video_info["format"]["duration"]) > 0.5
    assert video_info["format"]["tags"]["WINEBOT_SESSION_ID"] == session_id
    after = video.lstat()
    assert (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) == (
        after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns,
    )
    print("WINE11_CANDIDATE_RECORDING mode=instrumented result=pass")


if __name__ == "__main__":
    try:
        if sys.argv[1] == "exercise":
            exercise(*sys.argv[2:])
        else:
            assert sys.argv[1] == "decode"
            decode(*sys.argv[2:])
    except Exception:
        if phase == "startup_capture_health":
            # Diagnostics must not replace the original failure.
            with suppress(Exception):
                startup_health_diagnostic(os.environ.get("API_READONLY_TOKEN", ""))
        print(f"WINE11_CANDIDATE_RECORDING mode=instrumented phase={phase} result=fail", file=sys.stderr)
        raise SystemExit(1) from None

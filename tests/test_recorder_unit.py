import json
import os
import signal
import subprocess
import sys
import unittest
from types import SimpleNamespace

import pytest

from automation.recorder.models import Event, SessionManifest
from automation.recorder.subtitles import SubtitleGenerator


def test_capture_diagnostics_share_work_id_and_respect_verbosity(tmp_path, monkeypatch):
    pytest.importorskip("fcntl")
    from automation.recorder.__main__ import capture_event_writer, config

    monkeypatch.setenv("WINEBOT_WORK_ID", "dispatch-recording-42")
    monkeypatch.setenv("WINEBOT_CAPTURE_OPERATION_ID", "op-000000000001")
    monkeypatch.setattr(config, "WINEBOT_OPERATION_EVENT_LEVEL", "standard")
    manifest = SessionManifest(
        session_id="session-1", recording_timeline_id="timeline-1", start_time_epoch=1,
        start_time_iso="2026-01-01T00:00:00Z", hostname="fixture", display=":99",
        resolution="640x480", fps=5, git_sha=None,
    )
    emit = capture_event_writer(str(tmp_path), manifest, 1)
    emit("heartbeat", "capture")
    monkeypatch.setattr(config, "WINEBOT_OPERATION_EVENT_LEVEL", "summary")
    emit("heartbeat", "paused")
    emit("reconciled", "finalize_capture")
    events = [json.loads(line) for line in (tmp_path / "logs/recorder-events.jsonl").read_text().splitlines()]
    assert [entry["event"] for entry in events] == ["heartbeat", "reconciled"]
    assert {entry["work_id"] for entry in events} == {"dispatch-recording-42"}
    assert {entry["operation_id"] for entry in events} == {"op-000000000001"}
    assert len({entry["capture_id"] for entry in events}) == 1


def test_targeted_stop_dispatches_without_forcing_or_recovering(tmp_path, monkeypatch):
    pytest.importorskip("fcntl")
    from automation.recorder import __main__ as recorder

    def signal_capture(session_dir, target, signum):
        assert (session_dir, target, signum) == (str(tmp_path), "admitted-capture", signal.SIGTERM)
        signals.append(signum)

    def forbidden(*args, **kwargs):
        pytest.fail("A targeted dispatch must not wait, force a stop, or recover shared files")

    signals = []
    monkeypatch.setattr(recorder, "signal_capture", signal_capture)
    monkeypatch.setattr(recorder, "attempt_recover_finalize", forbidden)
    monkeypatch.setattr(recorder.time, "sleep", forbidden)
    recorder.cmd_stop(SimpleNamespace(session_dir=str(tmp_path), expected_recorder="admitted-capture"))
    assert signals == [signal.SIGTERM]


def test_nonregular_capture_receipt_does_not_block_operation_observation(tmp_path):
    pytest.importorskip("fcntl")
    os.mkfifo(tmp_path / "recorder.capture.json")
    subprocess.run(
        [
            sys.executable, "-c",
            "import sys; from api.core.recorder_capture import published_capture; "
            "assert published_capture(sys.argv[1]) is None",
            str(tmp_path),
        ],
        check=True,
        timeout=4,
    )


class TestRecorderModels(unittest.TestCase):
    def test_event_serialization(self):
        e = Event(
            session_id="sess-1",
            t_rel_ms=1000,
            t_epoch_ms=1600000000000,
            level="INFO",
            kind="test",
            message="Hello",
            pos={"x": 10, "y": 20, "w": 100, "h": 50},
        )
        json_str = e.to_json()
        data = json.loads(json_str)
        self.assertEqual(data["message"], "Hello")
        self.assertEqual(data["pos"]["x"], 10)
        self.assertEqual(data["schema_version"], "1.0")

        e2 = Event.from_json(json_str)
        self.assertEqual(e, e2)

    def test_event_from_json_backfills_schema_version(self):
        raw = {
            "session_id": "sess-1",
            "t_rel_ms": 1,
            "t_epoch_ms": 2,
            "level": "INFO",
            "kind": "test",
            "message": "legacy",
        }
        event = Event.from_json(json.dumps(raw))
        self.assertEqual(event.schema_version, "1.0")

    def test_manifest_from_json_backfills_schema_version(self):
        raw = {
            "session_id": "sess-1",
            "start_time_epoch": 1.0,
            "start_time_iso": "2026-01-01T00:00:00+00:00",
            "hostname": "host",
            "display": ":99",
            "resolution": "1280x720",
            "fps": 30,
            "git_sha": None,
        }
        manifest = SessionManifest.from_json(json.dumps(raw))
        self.assertEqual(manifest.schema_version, "1.0")


class TestSubtitles(unittest.TestCase):
    def test_vtt_generation(self):
        events = [
            Event("s1", 1000, 0, "I", "k", "First"),
            Event("s1", 5000, 0, "I", "k", "Second"),
        ]
        gen = SubtitleGenerator(events)
        vtt = gen.generate_vtt()

        self.assertIn("WEBVTT", vtt)
        self.assertIn(
            "00:00:01.000 --> 00:00:04.000", vtt
        )  # 1s to next event (min(1+3, 5)) -> 4s? No.
        # Logic: min(event.t_rel_ms + 3000, end_ms) -> min(1000+3000, 5000) = 4000
        self.assertIn("[K] First", vtt)
        self.assertIn("00:00:05.000 --> 00:00:08.000", vtt)  # Last event + 3s

    def test_ass_generation(self):
        events = [
            Event("s1", 1500, 0, "I", "annotation", "Note", pos={"x": 100, "y": 100})
        ]
        gen = SubtitleGenerator(events)
        ass = gen.generate_ass(1920, 1080)

        self.assertIn("[Script Info]", ass)
        self.assertIn("PlayResX: 1920", ass)
        # 1.5s -> 0:00:01.50
        self.assertIn(
            "Dialogue: 0,0:00:01.50,0:00:04.50,Default,,0,0,0,,[ANNOTATION] Note", ass
        )
        self.assertIn(
            "Dialogue: 1,0:00:01.50,0:00:04.50,Overlay,,0,0,0,,{\\pos(100,100)}Note",
            ass,
        )


def test_quiet_desktop_recorder_flushes_mkv_without_unread_pipe(monkeypatch, tmp_path):
    from automation.recorder.ffmpeg import FFMpegRecorder

    calls = []

    def launch(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return SimpleNamespace(pid=123)

    monkeypatch.setattr(subprocess, "Popen", launch)
    for ext in ("mkv", "mp4"):
        output = str(tmp_path / f"capture.{ext}")
        FFMpegRecorder(":99", "1280x720", 15, output).start()
        cmd, kwargs = calls[-1]
        assert cmd[-1] == output
        assert "-nostats" in cmd
        assert kwargs["stderr"] == subprocess.DEVNULL
        if ext == "mkv":
            assert cmd[cmd.index("-flush_packets") + 1] == "1"
            assert cmd[cmd.index("-cluster_time_limit") + 1] == "1000"
        else:
            assert "-cluster_time_limit" not in cmd


if __name__ == "__main__":
    unittest.main()

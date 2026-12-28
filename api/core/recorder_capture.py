"""Recorder ownership and per-capture state shared by the recorder and API."""

import json
import os
import re
import stat
from dataclasses import asdict, dataclass
from functools import cache
from pathlib import Path

from api.utils.files import _atomic_write_json, recorder_pid, recorder_state

_CAPTURE_ID = re.compile(r"capture-[0-9a-f]{32}")
_CURRENT = "recorder.capture.json"
_HISTORY = "recorder-captures"
_KEEP = 64
_PHASES = {"starting", "recording", "paused", "finalizing", "finalized", "failed"}


@dataclass(frozen=True)
class RecorderCapture:
    pid: int
    boot_id: str
    start_ticks: int
    capture_id: str | None = None

    @property
    def token(self) -> str:
        return f"{self.pid}:{self.boot_id}:{self.start_ticks}:{self.capture_id or ''}"

    def alive(self) -> bool:
        return _process_birth(self.pid) == (self.boot_id, self.start_ticks)


@cache
def _boot_id() -> str:
    return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()


def _process_birth(pid: int) -> tuple[str, int] | None:
    if pid <= 0:
        return None
    try:
        # The command name may contain spaces and parentheses.
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()
        if fields[0] not in {"Z", "X", "x"}:
            return _boot_id(), int(fields[19])
    except (OSError, ValueError, IndexError):
        pass
    return None


def _read(path: Path) -> dict:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return {}
            payload = stream.read(1025)
        if len(payload) <= 1024:
            record = json.loads(payload)
            if isinstance(record, dict):
                return record
    except (OSError, ValueError):
        pass
    return {}


def published_capture(session_dir: str) -> RecorderCapture | None:
    record = _read(Path(session_dir) / _CURRENT)
    if (
        type(record.get("pid")) is int
        and type(record.get("start_ticks")) is int
        and isinstance(record.get("boot_id"), str)
        and isinstance(record.get("capture_id"), str)
        and _CAPTURE_ID.fullmatch(record["capture_id"])
    ):
        return RecorderCapture(record["pid"], record["boot_id"], record["start_ticks"], record["capture_id"])
    return None


def current_capture(session_dir: str) -> RecorderCapture | None:
    pid = recorder_pid(session_dir)
    if pid is None:
        return None
    published = published_capture(session_dir)
    if published is not None:
        return published if published.pid == pid and published.alive() else None
    # A running recorder from an earlier version only publishes its PID.
    # Use process birth identity to distinguish a replacement even if it reuses that PID.
    current = Path(session_dir) / _CURRENT
    if not current.exists() and not current.is_symlink() and (birth := _process_birth(pid)):
        return RecorderCapture(pid, *birth)
    return None


def begin_capture(session_dir: str, pid: int, capture_id: str) -> RecorderCapture:
    birth = _process_birth(pid)
    if birth is None:
        raise RuntimeError("Cannot establish recorder process identity")
    capture = RecorderCapture(pid, *birth, capture_id)
    write_capture_phase(session_dir, capture, "starting")
    _atomic_write_json(str(Path(session_dir) / _CURRENT), asdict(capture))
    return capture


def _receipt_path(session_dir: str, capture: RecorderCapture) -> Path:
    capture_id = capture.capture_id
    if capture_id is None or not _CAPTURE_ID.fullmatch(capture_id):
        raise ValueError("Invalid recorder capture ID")
    return Path(session_dir) / _HISTORY / f"{capture_id}.json"


def capture_phase(session_dir: str, capture: RecorderCapture) -> str | None:
    if capture.capture_id is None:
        if current_capture(session_dir) == capture:
            phase = recorder_state(session_dir)
            if current_capture(session_dir) == capture:
                return phase
        return None
    record = _read(_receipt_path(session_dir, capture))
    phase = record.pop("phase", None)
    if isinstance(phase, str) and phase in _PHASES and record == asdict(capture):
        return phase
    return None


def write_capture_phase(session_dir: str, capture: RecorderCapture, phase: str) -> None:
    if capture_phase(session_dir, capture) in {"finalized", "failed"}:
        return
    path = _receipt_path(session_dir, capture)
    _atomic_write_json(str(path), {**asdict(capture), "phase": phase})
    if phase in {"starting", "finalized", "failed"}:
        _prune_receipts(path)


def _prune_receipts(current: Path) -> None:
    # Keep the latest receipts across replacement. A missing receipt never proves success.
    try:
        receipts = sorted(
            ((path.stat().st_mtime_ns, path) for path in current.parent.glob("capture-*.json")
             if path != current and _CAPTURE_ID.fullmatch(path.stem) and not path.is_symlink()),
            reverse=True,
        )
        for _, path in receipts[_KEEP - 1:]:
            path.unlink(missing_ok=True)
    except OSError:
        # A concurrent recorder can prune the same history.
        pass

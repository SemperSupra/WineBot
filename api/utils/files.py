import asyncio
import contextlib
import datetime
import hashlib
import json
import logging
import os
import platform
import re
import shutil
import tempfile
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Final

from api.core.constants import (
    CONTROL_MODE_AGENT_ONLY,
    CONTROL_MODE_HYBRID,
    LIFECYCLE_MODE_ONESHOT,
    LIFECYCLE_MODE_PERSISTENT,
    MODE_HEADLESS,
    SESSION_STATE_ACTIVE,
    SESSION_STATE_COMPLETED,
    VALID_CONTROL_POLICY_MODES,
    VALID_LIFECYCLE_MODES,
)
from api.core.session_context import set_current_session_dir
from api.core.versioning import ARTIFACT_SCHEMA_VERSION, EVENT_SCHEMA_VERSION
from api.utils.config import config
from api.utils.process import pid_running
from api.utils.session_transaction import is_startup_stage, session_transaction

fcntl: Any
try:
    import fcntl
except ImportError:  # pragma: no cover - Windows host test compatibility

    class _NoopFcntl:
        LOCK_EX = 0
        LOCK_UN = 0

        @staticmethod
        def flock(*_args):
            return None

    fcntl = _NoopFcntl()

SESSION_FILE: Final[str] = "/tmp/winebot_current_session"
INSTANCE_STATE_FILE: Final[str] = "/tmp/winebot_instance_state.json"
INSTANCE_CONTROL_MODE_FILE: Final[str] = "/wineprefix/winebot.instance_control_mode"
DEFAULT_SESSION_ROOT: Final[str] = "/artifacts/sessions"
ALLOWED_PREFIXES: Final[list[str]] = [
    "/apps",
    "/wineprefix",
    "/tmp",
    "/artifacts",
    "/opt/winebot",
    "/usr/bin",
]


def _atomic_write_text(path: str, content: str) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix="tmp-", dir=directory, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        # fsync of the temporary file alone does not make the directory
        # entry replacement durable after host power loss or filesystem
        # replay. A failed directory sync must fail closed to the caller.
        directory_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


def _atomic_write_json(path: str, payload: dict[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(payload))


def validate_path(path: str):
    """Ensure path is within allowed directories to prevent traversal."""
    resolved = str(Path(path).resolve())
    allowed = [str(Path(prefix).resolve()) for prefix in ALLOWED_PREFIXES]
    in_allowed = False
    for prefix in allowed:
        try:
            if os.path.commonpath([resolved, prefix]) == prefix:
                in_allowed = True
                break
        except ValueError:
            continue
    if not in_allowed:
        raise Exception(f"Path not allowed. Must be under one of: {ALLOWED_PREFIXES}")
    return resolved


def statvfs_info(path: str) -> dict[str, Any]:
    try:
        st = shutil.disk_usage(path)
        return {
            "path": path,
            "ok": True,
            "total_bytes": st.total,
            "free_bytes": st.free,
            "avail_bytes": st.free,
            "writable": os.access(path, os.W_OK),
        }
    except FileNotFoundError:
        return {"path": path, "ok": False, "error": "not found"}


def read_pid(path: str) -> int | None:
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (FileNotFoundError, ValueError):
        return None


def read_session_dir() -> str | None:
    if not os.path.exists(SESSION_FILE):
        return None
    try:
        with open(SESSION_FILE) as f:
            value = f.read().strip()
        return value or None
    except Exception:
        return None


def session_id_from_dir(session_dir: str | None) -> str | None:
    if not session_dir:
        return None
    return os.path.basename(session_dir)


def lifecycle_log_path(session_dir: str) -> str:
    return os.path.join(session_dir, "logs", "lifecycle.jsonl")


def performance_metrics_log_path(session_dir: str) -> str:
    return os.path.join(session_dir, "logs", "perf_metrics.jsonl")


LIFECYCLE_RECORD_MAX_BYTES: Final[int] = 64 * 1024
LIFECYCLE_TAIL_MAX_BYTES: Final[int] = 1024 * 1024


def _unique_json_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def decode_lifecycle_record(line: bytes) -> dict[str, Any]:
    if len(line) > LIFECYCLE_RECORD_MAX_BYTES:
        raise ValueError("oversized lifecycle record")
    event = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_json_fields)
    if not isinstance(event, dict):
        raise ValueError("non-object lifecycle record")
    json.dumps(event, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return event


def read_lifecycle_tail(path: str, limit: int) -> list[bytes]:
    """Return recent valid committed records, within the byte budget plus one boundary byte."""
    if limit < 1:
        return []
    with open(path, "rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        start = max(0, size - LIFECYCLE_TAIL_MAX_BYTES)
        witness = int(start > 0)
        handle.seek(start - witness)
        raw = handle.read(size - start + witness)
    if len(raw) != size - start + witness:
        logging.getLogger("winebot").warning("Lifecycle journal changed during tail read")
        return []
    data = raw[witness:]
    if witness and raw[:1] != b"\n":
        # Only discard a fragment when the preceding byte is not a delimiter.
        _, separator, data = data.partition(b"\n")
        if not separator:
            logging.getLogger("winebot").warning("Lifecycle journal tail budget exhausted")
            return []
    parts = data.split(b"\n")
    if parts[-1].strip():
        logging.getLogger("winebot").warning("Lifecycle journal has incomplete trailing record")
    lines: list[bytes] = []
    rejected = 0
    for line in reversed(parts[:-1]):
        if not line.strip():
            continue
        try:
            decode_lifecycle_record(line)
        except (ValueError, RecursionError):
            rejected += 1
            continue
        lines.append(line)
        if len(lines) == limit:
            break
    if rejected:
        logging.getLogger("winebot").warning("Lifecycle journal rejected records: %d", rejected)
    if start and len(lines) < limit:
        logging.getLogger("winebot").warning("Lifecycle journal tail budget exhausted")
    return lines[::-1]


def append_lifecycle_event(
    session_dir: str | None,
    kind: str,
    message: str,
    source: str = "api",
    extra: dict[str, Any] | None = None,
) -> None:
    if not session_dir:
        return
    event = {
        "schema_version": EVENT_SCHEMA_VERSION,
        "timestamp_utc": datetime.datetime.now(datetime.UTC).isoformat(),
        "timestamp_epoch_ms": int(time.time() * 1000),
        "session_id": session_id_from_dir(session_dir),
        "kind": kind,
        "message": message,
        "source": source,
    }
    if extra:
        event["extra"] = extra
    try:
        from api.core.operations import operation_correlation

        event.update(operation_correlation())
        record = json.dumps(event, ensure_ascii=False, allow_nan=False).encode("utf-8")
        decode_lifecycle_record(record)
        os.makedirs(os.path.join(session_dir, "logs"), exist_ok=True)
        with open(lifecycle_log_path(session_dir), "ab") as f:
            f.write(record + b"\n")
    except Exception:
        logging.getLogger("winebot").warning("Lifecycle journal append failed")


def input_trace_log_path(session_dir: str) -> str:
    return os.path.join(session_dir, "logs", "input_events.jsonl")


def input_trace_pid(session_dir: str) -> int | None:
    return read_pid(os.path.join(session_dir, "input_trace.pid"))


def input_trace_running(session_dir: str | None) -> bool:
    if not session_dir:
        return False
    pid = input_trace_pid(session_dir)
    return pid is not None and pid_running(pid)


def input_trace_state(session_dir: str | None) -> str | None:
    if not session_dir:
        return None
    state_file = os.path.join(session_dir, "input_trace.state")
    try:
        with open(state_file) as f:
            return f.read().strip() or None
    except Exception:
        return None


def input_trace_x11_core_pid(session_dir: str) -> int | None:
    return read_pid(os.path.join(session_dir, "input_trace_x11_core.pid"))


def input_trace_x11_core_running(session_dir: str | None) -> bool:
    if not session_dir:
        return False
    pid = input_trace_x11_core_pid(session_dir)
    return pid is not None and pid_running(pid)


def input_trace_x11_core_state(session_dir: str | None) -> str | None:
    if not session_dir:
        return None
    try:
        with open(os.path.join(session_dir, "input_trace_x11_core.state")) as f:
            return f.read().strip() or None
    except Exception:
        return None


def input_trace_x11_core_log_path(session_dir: str) -> str:
    return os.path.join(session_dir, "logs", "input_events_x11_core.jsonl")


def input_trace_x11_core_pid_path(session_dir: str) -> str:
    return os.path.join(session_dir, "input_trace_x11_core.pid")


def write_input_trace_x11_core_state(session_dir: str, state: str) -> None:
    try:
        with open(os.path.join(session_dir, "input_trace_x11_core.state"), "w") as f:
            f.write(state)
    except Exception:
        pass


def input_trace_network_pid(session_dir: str) -> int | None:
    return read_pid(os.path.join(session_dir, "input_trace_network.pid"))


def input_trace_network_running(session_dir: str | None) -> bool:
    if not session_dir:
        return False
    pid = input_trace_network_pid(session_dir)
    return pid is not None and pid_running(pid)


def input_trace_network_state(session_dir: str | None) -> str | None:
    if not session_dir:
        return None
    try:
        with open(os.path.join(session_dir, "input_trace_network.state")) as f:
            return f.read().strip() or None
    except Exception:
        return None


def input_trace_network_log_path(session_dir: str) -> str:
    return os.path.join(session_dir, "logs", "input_events_network.jsonl")


def write_input_trace_network_state(session_dir: str, state: str) -> None:
    try:
        with open(os.path.join(session_dir, "input_trace_network.state"), "w") as f:
            f.write(state)
    except Exception:
        pass


def input_trace_client_enabled(session_dir: str | None) -> bool:
    if not session_dir:
        return False
    try:
        with open(os.path.join(session_dir, "input_trace_client.state")) as f:
            return f.read().strip() == "enabled"
    except Exception:
        return False


def input_trace_client_log_path(session_dir: str) -> str:
    return os.path.join(session_dir, "logs", "input_events_client.jsonl")


def write_input_trace_client_state(session_dir: str, enabled: bool) -> None:
    try:
        with open(os.path.join(session_dir, "input_trace_client.state"), "w") as f:
            f.write("enabled" if enabled else "disabled")
    except Exception:
        pass


def input_trace_windows_pid(session_dir: str) -> int | None:
    return read_pid(os.path.join(session_dir, "input_trace_windows.pid"))


def input_trace_windows_running(session_dir: str | None) -> bool:
    if not session_dir:
        return False
    pid = input_trace_windows_pid(session_dir)
    return pid is not None and pid_running(pid)


def input_trace_windows_state(session_dir: str | None) -> str | None:
    if not session_dir:
        return None
    try:
        with open(os.path.join(session_dir, "input_trace_windows.state")) as f:
            return f.read().strip() or None
    except Exception:
        return None


def input_trace_windows_backend(session_dir: str | None) -> str | None:
    if not session_dir:
        return None
    try:
        with open(os.path.join(session_dir, "input_trace_windows.backend")) as f:
            return f.read().strip() or None
    except Exception:
        return None


def input_trace_windows_log_path(session_dir: str) -> str:
    return os.path.join(session_dir, "logs", "input_events_windows.jsonl")


def input_trace_windows_pid_path(session_dir: str) -> str:
    return os.path.join(session_dir, "input_trace_windows.pid")


def write_input_trace_windows_state(session_dir: str, state: str) -> None:
    try:
        with open(os.path.join(session_dir, "input_trace_windows.state"), "w") as f:
            f.write(state)
    except Exception:
        pass


def write_input_trace_windows_backend(session_dir: str, backend: str) -> None:
    try:
        with open(os.path.join(session_dir, "input_trace_windows.backend"), "w") as f:
            f.write(backend)
    except Exception:
        pass


def to_wine_path(path: str) -> str:
    return "Z:" + path.replace("/", "\\")


def resolve_session_dir(
    session_id: str | None,
    session_dir: str | None,
    session_root: str | None,
) -> str:
    if session_dir:
        resolved = validate_path(session_dir)
        if is_startup_stage(Path(session_dir)) or is_startup_stage(Path(resolved)):
            raise ValueError("Startup stage is not a session")
        return resolved
    if not session_id:
        raise Exception("Provide session_id or session_dir")
    if "/" in session_id or os.path.sep in session_id or ".." in session_id:
        raise Exception("Invalid session_id")
    root = session_root or config.WINEBOT_SESSION_ROOT
    safe_root = validate_path(root)
    selected = os.path.join(safe_root, session_id)
    if is_startup_stage(Path(selected)) or is_startup_stage(Path(selected).resolve()):
        raise ValueError("Startup stage is not a session")
    return selected


def ensure_session_subdirs(session_dir: str) -> None:
    for subdir in ("logs", "screenshots", "scripts", "user"):
        with contextlib.suppress(Exception):
            os.makedirs(os.path.join(session_dir, subdir), exist_ok=True)


def ensure_user_profile(user_dir: str) -> None:
    paths = [
        os.path.join(user_dir, "AppData", "Roaming"),
        os.path.join(user_dir, "AppData", "Local"),
        os.path.join(user_dir, "AppData", "LocalLow"),
        os.path.join(
            user_dir,
            "AppData",
            "Roaming",
            "Microsoft",
            "Windows",
            "Start Menu",
            "Programs",
        ),
        os.path.join(user_dir, "Desktop"),
        os.path.join(user_dir, "Documents"),
        os.path.join(user_dir, "Downloads"),
        os.path.join(user_dir, "Music"),
        os.path.join(user_dir, "Pictures"),
        os.path.join(user_dir, "Videos"),
        os.path.join(user_dir, "Contacts"),
        os.path.join(user_dir, "Favorites"),
        os.path.join(user_dir, "Links"),
        os.path.join(user_dir, "Saved Games"),
        os.path.join(user_dir, "Searches"),
        os.path.join(user_dir, "Temp"),
    ]
    for path in paths:
        try:
            if os.path.islink(path):
                os.unlink(path)
            os.makedirs(path, exist_ok=True)
        except Exception:
            pass


def write_session_dir(path: str) -> None:
    _atomic_write_text(SESSION_FILE, path)
    set_current_session_dir(path)


def write_session_manifest(session_dir: str, session_id: str) -> None:
    try:
        recording_timeline_id = None
        existing_path = os.path.join(session_dir, "session.json")
        if os.path.exists(existing_path):
            try:
                with open(existing_path, encoding="utf-8") as existing_file:
                    existing = json.load(existing_file)
                raw_existing_timeline = existing.get("recording_timeline_id")
                if raw_existing_timeline:
                    recording_timeline_id = str(raw_existing_timeline)
            except Exception:
                recording_timeline_id = None
        if not recording_timeline_id:
            recording_timeline_id = f"timeline-{uuid.uuid4().hex}"
        manifest = {
            "schema_version": ARTIFACT_SCHEMA_VERSION,
            "session_id": session_id,
            "recording_timeline_id": recording_timeline_id,
            "start_time_epoch": time.time(),
            "start_time_iso": datetime.datetime.now(datetime.UTC).isoformat(),
            "hostname": platform.node(),
            "display": os.getenv("DISPLAY", ":99"),
            "resolution": "1280x720",
            "fps": 30,
            "git_sha": None,
        }
        manifest_path = os.path.join(session_dir, "session.json")
        tmp_path = f"{manifest_path}.tmp"
        with open(tmp_path, "w") as f:
            json.dump(manifest, f, indent=2)
        os.rename(tmp_path, manifest_path)
    except Exception:
        pass


def read_session_manifest(session_dir: str) -> dict[str, Any] | None:
    manifest_path = os.path.join(session_dir, "session.json")
    if not os.path.exists(manifest_path):
        return None
    try:
        with open(manifest_path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        return None
    return None


def get_recording_timeline_id(session_dir: str) -> str | None:
    manifest = read_session_manifest(session_dir)
    if not manifest:
        return None
    raw_value = manifest.get("recording_timeline_id")
    if raw_value is None:
        return None
    value = str(raw_value).strip()
    return value or None


def ensure_recording_timeline_id(session_dir: str) -> str:
    os.makedirs(session_dir, exist_ok=True)
    manifest_path = os.path.join(session_dir, "session.json")
    manifest = read_session_manifest(session_dir) or {}
    timeline_id = str(manifest.get("recording_timeline_id") or "").strip()
    if not timeline_id:
        timeline_id = f"timeline-{uuid.uuid4().hex}"
        manifest["recording_timeline_id"] = timeline_id
    manifest.setdefault("schema_version", ARTIFACT_SCHEMA_VERSION)
    manifest.setdefault("session_id", os.path.basename(session_dir))
    manifest.setdefault("start_time_epoch", time.time())
    manifest.setdefault(
        "start_time_iso",
        datetime.datetime.now(datetime.UTC).isoformat(),
    )
    manifest.setdefault("hostname", platform.node())
    manifest.setdefault("display", os.getenv("DISPLAY", ":99"))
    manifest.setdefault("resolution", "1280x720")
    manifest.setdefault("fps", 30)
    manifest.setdefault("git_sha", None)

    tmp_path = f"{manifest_path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
    os.replace(tmp_path, manifest_path)
    return timeline_id


def write_recording_artifact_manifest(
    session_dir: str,
    generated_by_action: str = "refresh",
) -> str | None:
    if not os.path.isdir(session_dir):
        return None
    timeline_id = ensure_recording_timeline_id(session_dir)
    session_manifest = read_session_manifest(session_dir) or {}
    max_hash_bytes = max(
        1,
        int(getattr(config, "WINEBOT_ARTIFACT_MANIFEST_MAX_HASH_FILE_BYTES", 64 * 1024 * 1024)),
    )

    def _category_for(rel_path: str) -> str:
        if rel_path.startswith("logs/input_events"):
            return "input_trace"
        if rel_path.startswith("logs/"):
            return "log"
        if rel_path.startswith("screenshots/"):
            return "screenshot"
        if rel_path.startswith("video_"):
            return "video"
        if rel_path.startswith("events_"):
            return "events"
        if rel_path.startswith("segment_"):
            return "segment_manifest"
        if rel_path.endswith(".vtt") or rel_path.endswith(".ass"):
            return "subtitle"
        if rel_path == "session.json":
            return "session_manifest"
        if rel_path.endswith(".json") and "health" in rel_path:
            return "health"
        return "other"

    include_input_traces = bool(
        getattr(config, "WINEBOT_RECORDING_INCLUDE_INPUT_TRACES", True)
    )
    artifacts: list[dict[str, Any]] = []
    for root, _dirs, files in os.walk(session_dir):
        for name in files:
            if name == "recording_artifacts_manifest.json":
                continue
            full_path = os.path.join(root, name)
            rel_path = os.path.relpath(full_path, session_dir)
            if (not include_input_traces) and rel_path.startswith("logs/input_events"):
                continue
            try:
                stat = os.stat(full_path)
            except FileNotFoundError:
                continue
            entry: dict[str, Any] = {
                "path": rel_path,
                "category": _category_for(rel_path),
                "size_bytes": int(stat.st_size),
                "mtime_epoch": float(stat.st_mtime),
            }
            if stat.st_size <= max_hash_bytes:
                digest = hashlib.sha256()
                try:
                    with open(full_path, "rb") as handle:
                        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                            digest.update(chunk)
                    entry["sha256"] = digest.hexdigest()
                    entry["sha256_status"] = "ok"
                except Exception:
                    entry["sha256_status"] = "error"
            else:
                entry["sha256_status"] = "skipped_too_large"
            artifacts.append(entry)

    artifacts.sort(key=lambda item: str(item.get("path", "")))
    config_snapshot = {
        "WINEBOT_RECORD": os.getenv("WINEBOT_RECORD", "0"),
        "WINEBOT_SESSION_ROOT": os.getenv("WINEBOT_SESSION_ROOT", DEFAULT_SESSION_ROOT),
        "WINEBOT_SESSION_MODE": os.getenv("WINEBOT_SESSION_MODE", LIFECYCLE_MODE_PERSISTENT),
        "WINEBOT_SESSION_CONTROL_MODE": os.getenv("WINEBOT_SESSION_CONTROL_MODE", CONTROL_MODE_HYBRID),
        "WINEBOT_RECORDING_STOP_SYNC_WAIT_SECONDS": os.getenv(
            "WINEBOT_RECORDING_STOP_SYNC_WAIT_SECONDS", "3"
        ),
        "WINEBOT_RECORDING_INCLUDE_INPUT_TRACES": str(
            bool(getattr(config, "WINEBOT_RECORDING_INCLUDE_INPUT_TRACES", True))
        ).lower(),
        "WINEBOT_RECORDING_REDACT_SENSITIVE": str(
            bool(getattr(config, "WINEBOT_RECORDING_REDACT_SENSITIVE", True))
        ).lower(),
        "WINEBOT_RECORDING_REDACT_FIELDS": str(
            getattr(
                config,
                "WINEBOT_RECORDING_REDACT_FIELDS",
                "key,keycode,text,raw,password,token,secret,clipboard",
            )
        ),
        "WINEBOT_RECORDING_RETENTION_MAX_SEGMENTS": str(
            int(getattr(config, "WINEBOT_RECORDING_RETENTION_MAX_SEGMENTS", 0))
        ),
        "WINEBOT_RECORDING_RETENTION_MAX_AGE_DAYS": str(
            int(getattr(config, "WINEBOT_RECORDING_RETENTION_MAX_AGE_DAYS", 0))
        ),
        "WINEBOT_RECORDING_RETENTION_MAX_BYTES": str(
            int(getattr(config, "WINEBOT_RECORDING_RETENTION_MAX_BYTES", 0))
        ),
    }
    manifest_payload: dict[str, Any] = {
        "schema_version": ARTIFACT_SCHEMA_VERSION,
        "manifest_type": "recording_artifacts",
        "generated_at_utc": datetime.datetime.now(datetime.UTC).isoformat(),
        "generated_at_epoch_ms": int(time.time() * 1000),
        "generated_by_action": generated_by_action,
        "session_id": session_manifest.get("session_id", os.path.basename(session_dir)),
        "recording_timeline_id": timeline_id,
        "session_dir": session_dir,
        "config_snapshot": config_snapshot,
        "artifacts": artifacts,
    }
    output_path = os.path.join(session_dir, "recording_artifacts_manifest.json")
    tmp_output_path = f"{output_path}.tmp"
    with open(tmp_output_path, "w", encoding="utf-8") as f:
        json.dump(manifest_payload, f, indent=2)
    os.replace(tmp_output_path, output_path)
    return output_path


_SEGMENT_INDEX_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:video|events|segment|parts|part_index)_(\d{3})(?:_part\d{3})?.*"
)


def _segment_index_for_path(path: str) -> int | None:
    match = _SEGMENT_INDEX_RE.match(path)
    if not match:
        return None
    try:
        return int(match.group(1))
    except Exception:
        return None


def _recording_artifact_files(session_dir: str) -> list[str]:
    files: list[str] = []
    for root, _dirs, names in os.walk(session_dir):
        for name in names:
            rel_path = os.path.relpath(os.path.join(root, name), session_dir)
            if rel_path == "recording_artifacts_manifest.json":
                continue
            if rel_path.startswith(("video_", "events_", "segment_", "parts_", "part_index_")):
                files.append(rel_path)
            elif rel_path.startswith("logs/input_events"):
                files.append(rel_path)
    files.sort()
    return files


def enforce_recording_retention(session_dir: str) -> dict[str, Any]:
    if not os.path.isdir(session_dir):
        return {"deleted": [], "errors": [], "bytes_freed": 0}
    max_segments = max(0, int(getattr(config, "WINEBOT_RECORDING_RETENTION_MAX_SEGMENTS", 0)))
    max_age_days = max(0, int(getattr(config, "WINEBOT_RECORDING_RETENTION_MAX_AGE_DAYS", 0)))
    max_bytes = max(0, int(getattr(config, "WINEBOT_RECORDING_RETENTION_MAX_BYTES", 0)))
    candidates = _recording_artifact_files(session_dir)
    deleted: list[str] = []
    errors: list[dict[str, str]] = []
    bytes_freed = 0

    if max_segments > 0:
        segment_ids = sorted(
            {
                idx
                for idx in (_segment_index_for_path(path) for path in candidates)
                if idx is not None
            }
        )
        drop = set(segment_ids[:-max_segments]) if len(segment_ids) > max_segments else set()
        for rel_path in list(candidates):
            idx = _segment_index_for_path(rel_path)
            if idx is None or idx not in drop:
                continue
            full = os.path.join(session_dir, rel_path)
            try:
                size = os.path.getsize(full) if os.path.exists(full) else 0
                os.remove(full)
                deleted.append(rel_path)
                bytes_freed += int(size)
                candidates.remove(rel_path)
            except Exception as exc:
                errors.append({"path": rel_path, "error": str(exc)})

    if max_age_days > 0:
        cutoff = time.time() - (max_age_days * 86400)
        for rel_path in list(candidates):
            full = os.path.join(session_dir, rel_path)
            try:
                stat = os.stat(full)
            except FileNotFoundError:
                continue
            if stat.st_mtime >= cutoff:
                continue
            try:
                os.remove(full)
                deleted.append(rel_path)
                bytes_freed += int(stat.st_size)
                candidates.remove(rel_path)
            except Exception as exc:
                errors.append({"path": rel_path, "error": str(exc)})

    if max_bytes > 0:
        remaining: list[dict[str, Any]] = []
        total = 0
        for rel_path in candidates:
            full = os.path.join(session_dir, rel_path)
            try:
                st = os.stat(full)
            except FileNotFoundError:
                continue
            total += int(st.st_size)
            remaining.append(
                {"path": rel_path, "size": int(st.st_size), "mtime": float(st.st_mtime)}
            )
        if total > max_bytes:
            remaining.sort(key=lambda item: (item["mtime"], item["path"]))
            for item in remaining:
                if total <= max_bytes:
                    break
                full = os.path.join(session_dir, item["path"])
                try:
                    os.remove(full)
                    deleted.append(str(item["path"]))
                    total -= int(item["size"])
                    bytes_freed += int(item["size"])
                except Exception as exc:
                    errors.append({"path": str(item["path"]), "error": str(exc)})

    return {"deleted": sorted(set(deleted)), "errors": errors, "bytes_freed": bytes_freed}


def link_wine_user_dir(user_dir: str) -> None:
    wineprefix = os.getenv("WINEPREFIX", "/wineprefix")
    base_dir = os.path.join(wineprefix, "drive_c", "users")
    os.makedirs(base_dir, exist_ok=True)
    wine_user_dir = os.path.join(base_dir, "winebot")
    try:
        if os.path.islink(wine_user_dir):
            os.unlink(wine_user_dir)
        elif os.path.exists(wine_user_dir):
            import shutil

            backup = f"{wine_user_dir}.bak.{int(time.time())}"
            shutil.move(wine_user_dir, backup)
        os.symlink(user_dir, wine_user_dir)
    except Exception:
        pass


def write_session_state(session_dir: str, state: str) -> None:
    _atomic_write_text(os.path.join(session_dir, "session.state"), state)


def get_instance_mode() -> str:
    mode = (os.getenv("WINEBOT_INSTANCE_MODE") or LIFECYCLE_MODE_PERSISTENT).strip().lower()
    if mode not in VALID_LIFECYCLE_MODES:
        return LIFECYCLE_MODE_PERSISTENT
    return mode


def get_instance_control_mode() -> str:
    runtime_mode = (os.getenv("MODE") or MODE_HEADLESS).strip().lower()
    default_mode = CONTROL_MODE_AGENT_ONLY if runtime_mode == MODE_HEADLESS else CONTROL_MODE_HYBRID
    mode = ""
    try:
        if os.path.exists(INSTANCE_CONTROL_MODE_FILE):
            with open(INSTANCE_CONTROL_MODE_FILE) as f:
                mode = f.read().strip().lower()
    except Exception:
        mode = ""
    if not mode:
        mode = (os.getenv("WINEBOT_INSTANCE_CONTROL_MODE") or default_mode).strip().lower()
    if mode not in VALID_CONTROL_POLICY_MODES:
        return default_mode
    return mode


def write_instance_control_mode(mode: str) -> str:
    normalized = (mode or "").strip().lower()
    if normalized not in VALID_CONTROL_POLICY_MODES:
        normalized = CONTROL_MODE_HYBRID
    _atomic_write_text(INSTANCE_CONTROL_MODE_FILE, normalized)
    return normalized


def get_session_mode_default() -> str:
    mode = (os.getenv("WINEBOT_SESSION_MODE") or LIFECYCLE_MODE_PERSISTENT).strip().lower()
    if mode not in VALID_LIFECYCLE_MODES:
        return LIFECYCLE_MODE_PERSISTENT
    return mode


def get_session_control_mode_default() -> str:
    runtime_mode = (os.getenv("MODE") or MODE_HEADLESS).strip().lower()
    default_mode = CONTROL_MODE_AGENT_ONLY if runtime_mode == MODE_HEADLESS else CONTROL_MODE_HYBRID
    mode = (os.getenv("WINEBOT_SESSION_CONTROL_MODE") or default_mode).strip().lower()
    if mode not in VALID_CONTROL_POLICY_MODES:
        return default_mode
    return mode


def read_instance_state() -> dict[str, Any]:
    default_state = {
        "mode": get_instance_mode(),
        "state": "unknown",
        "control_mode": get_instance_control_mode(),
        "timestamp_utc": datetime.datetime.now(datetime.UTC).isoformat(),
    }
    try:
        with open(INSTANCE_STATE_FILE) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return default_state
        mode = str(data.get("mode", get_instance_mode())).lower()
        if mode not in VALID_LIFECYCLE_MODES:
            mode = get_instance_mode()
        state = str(data.get("state", "unknown"))
        return {
            "mode": mode,
            "state": state,
            "control_mode": str(data.get("control_mode", get_instance_control_mode())),
            "timestamp_utc": str(
                data.get(
                    "timestamp_utc",
                    datetime.datetime.now(datetime.UTC).isoformat(),
                )
            ),
            "reason": str(data.get("reason", "")),
        }
    except Exception:
        return default_state


def write_instance_state(state: str, reason: str = "") -> dict[str, Any]:
    payload = {
        "mode": get_instance_mode(),
        "control_mode": get_instance_control_mode(),
        "state": state,
        "reason": reason,
        "timestamp_utc": datetime.datetime.now(datetime.UTC).isoformat(),
        "timestamp_epoch_ms": int(time.time() * 1000),
    }
    _atomic_write_json(INSTANCE_STATE_FILE, payload)
    return payload


def _session_mode_path(session_dir: str) -> str:
    return os.path.join(session_dir, "session.mode")


def _session_control_mode_path(session_dir: str) -> str:
    return os.path.join(session_dir, "session.control_mode")


def write_session_mode(session_dir: str, mode: str) -> None:
    normalized = (mode or "").strip().lower()
    if normalized not in VALID_LIFECYCLE_MODES:
        normalized = LIFECYCLE_MODE_PERSISTENT
    _atomic_write_text(_session_mode_path(session_dir), normalized)


def read_session_mode(session_dir: str) -> str:
    try:
        with open(_session_mode_path(session_dir)) as f:
            mode = f.read().strip().lower()
        if mode in VALID_LIFECYCLE_MODES:
            return mode
    except Exception:
        pass
    return get_session_mode_default()


def write_session_control_mode(session_dir: str, mode: str) -> None:
    normalized = (mode or "").strip().lower()
    if normalized not in VALID_CONTROL_POLICY_MODES:
        normalized = CONTROL_MODE_HYBRID
    _atomic_write_text(_session_control_mode_path(session_dir), normalized)


def read_session_control_mode(session_dir: str) -> str:
    try:
        with open(_session_control_mode_path(session_dir)) as f:
            mode = f.read().strip().lower()
        if mode in VALID_CONTROL_POLICY_MODES:
            return mode
    except Exception:
        pass
    return get_session_control_mode_default()


def session_transaction_fence() -> contextlib.AbstractContextManager[bool]:
    return session_transaction(Path(SESSION_FILE))


@contextlib.contextmanager
def _session_root_fence(root: str) -> Iterator[bool]:
    """Cooperative creation/retention fence on the stable Linux root inode."""
    if os.name != "posix":  # Windows host tests only; no native fence claim.
        yield True
        return
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def _reuse_session_dir() -> str | None:
    session_dir = read_session_dir()
    if not isinstance(session_dir, str) or not session_dir:
        session_dir = None
    if session_dir and os.path.isdir(session_dir):
        ensure_session_subdirs(session_dir)
        # Initialize missing mode marker for older sessions.
        if not os.path.exists(_session_mode_path(session_dir)):
            write_session_mode(session_dir, get_session_mode_default())
        if not os.path.exists(_session_control_mode_path(session_dir)):
            write_session_control_mode(session_dir, get_session_control_mode_default())
        # In one-shot mode, completed sessions are terminal and should not be reused.
        if read_session_mode(session_dir) == LIFECYCLE_MODE_ONESHOT and read_session_state(session_dir) == SESSION_STATE_COMPLETED:
            session_dir = None
        else:
            return session_dir
    return None


def ensure_session_dir(session_root: str | None = None) -> str | None:
    root = session_root or config.WINEBOT_SESSION_ROOT
    safe_root = validate_path(root)
    with session_transaction_fence() as transaction:
        if not transaction:
            raise BlockingIOError("Session transaction busy; creation refused")
        os.makedirs(safe_root, exist_ok=True)
        with _session_root_fence(safe_root) as acquired:
            if not acquired:
                raise BlockingIOError("Session root busy; creation refused")
            current = read_session_dir()
            if current and _session_handover_pending(current):
                raise RuntimeError("Pending handover requires reconciliation")
            if (session_dir := _reuse_session_dir()) is not None:
                return session_dir
            return _create_session_dir_locked(safe_root)


def _create_session_dir_locked(safe_root: str) -> str:
    session_id = f"session-{int(time.time())}-{uuid.uuid4().hex[:6]}"
    session_dir = os.path.join(safe_root, session_id)
    temp_dir = f"{session_dir}.tmp"

    # Never adopt or remove an existing explicit session or abandoned stage.
    if os.path.lexists(session_dir):
        raise FileExistsError("Generated session destination already exists")
    os.mkdir(temp_dir)
    try:
        # Initialize structure in temp dir
        ensure_session_subdirs(temp_dir)
        write_session_manifest(temp_dir, session_id)
        write_session_mode(temp_dir, get_session_mode_default())
        write_session_control_mode(temp_dir, get_session_control_mode_default())
        write_session_state(temp_dir, SESSION_STATE_ACTIVE)

        # Atomic commit
        os.rename(temp_dir, session_dir)

        # Post-commit: Update global pointer
        write_session_dir(session_dir)
    except Exception:
        # Cleanup on failure
        import shutil

        if os.path.exists(temp_dir):
            shutil.rmtree(temp_dir)
        raise

    return session_dir


def next_segment_index(session_dir: str) -> int:
    index_path = os.path.join(session_dir, "segment_index.txt")
    lock_path = os.path.join(session_dir, "segment_index.lock")
    current = None
    os.makedirs(session_dir, exist_ok=True)
    with open(lock_path, "w") as lock_file:
        with contextlib.suppress(Exception):
            fcntl.flock(lock_file, fcntl.LOCK_EX)
        if os.path.exists(index_path):
            try:
                with open(index_path) as f:
                    current = int(f.read().strip())
            except Exception:
                current = None
        if current is None:
            max_idx = 0
            for name in os.listdir(session_dir):
                if name.startswith("video_") and name.endswith(".mkv"):
                    try:
                        idx = int(name.split("_", 1)[1].split(".", 1)[0])
                        max_idx = max(max_idx, idx)
                    except Exception:
                        continue
            current = max_idx + 1
        next_value = current + 1
        try:
            with open(index_path, "w") as f:
                f.write(str(next_value))
        except Exception:
            pass
        with contextlib.suppress(Exception):
            fcntl.flock(lock_file, fcntl.LOCK_UN)
    return current


def read_session_state(session_dir: str) -> str | None:
    try:
        with open(os.path.join(session_dir, "session.state")) as f:
            return f.read().strip() or None
    except Exception:
        return None


def append_trace_event(path: str, payload: dict[str, Any]) -> None:
    try:
        # Prevent unbounded log growth per session
        if os.path.exists(path) and os.path.getsize(path) > (config.WINEBOT_MAX_LOG_SIZE_MB * 1024 * 1024):
            return

        payload_with_version = dict(payload)
        payload_with_version.setdefault("schema_version", EVENT_SCHEMA_VERSION)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as f:
            with contextlib.suppress(Exception):
                fcntl.flock(f, fcntl.LOCK_EX)
            f.write(json.dumps(payload_with_version) + "\n")
            f.flush()
            with contextlib.suppress(Exception):
                fcntl.flock(f, fcntl.LOCK_UN)
    except Exception:
        pass


def append_performance_metric(
    session_dir: str | None,
    metric: str,
    value_ms: float,
    source: str = "api",
    extra: dict[str, Any] | None = None,
) -> None:
    if not session_dir:
        return
    payload: dict[str, Any] = {
        "schema_version": EVENT_SCHEMA_VERSION,
        "timestamp_utc": datetime.datetime.now(datetime.UTC).isoformat(),
        "timestamp_epoch_ms": int(time.time() * 1000),
        "event": "performance_metric",
        "metric": metric,
        "value_ms": round(float(value_ms), 3),
        "source": source,
        "session_id": session_id_from_dir(session_dir),
    }
    if extra:
        payload["extra"] = extra
    append_trace_event(performance_metrics_log_path(session_dir), payload)


def append_input_event(session_dir: str | None, event: dict[str, Any]) -> None:
    if not session_dir:
        return
    payload = dict(event)
    payload.setdefault("schema_version", EVENT_SCHEMA_VERSION)
    payload.setdefault(
        "timestamp_utc", datetime.datetime.now(datetime.UTC).isoformat()
    )
    payload.setdefault("timestamp_epoch_ms", int(time.time() * 1000))
    payload.setdefault("session_id", session_id_from_dir(session_dir))
    append_trace_event(input_trace_log_path(session_dir), payload)


def read_file_tail_lines(path: str, limit: int = 200, chunk_size: int = 4096) -> list[str]:
    """Efficiently read the last N lines of a file by seeking backwards."""
    if not os.path.exists(path):
        return []

    lines: list[str] = []
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        file_size = f.tell()
        buffer = b""
        pointer = file_size

        while len(lines) <= limit and pointer > 0:
            step = min(pointer, chunk_size)
            pointer -= step
            f.seek(pointer)
            chunk = f.read(step)
            buffer = chunk + buffer

            # Count lines in current buffer
            current_lines = buffer.split(b"\n")
            if len(current_lines) > limit + 1:
                # We found enough lines
                lines = [line.decode("utf-8", errors="replace") for line in current_lines[-(limit+1):]]
                break

            if pointer == 0:
                # Reached start of file
                lines = [line.decode("utf-8", errors="replace") for line in current_lines]
                break

    return [line for line in lines if line.strip()][-limit:]


def read_file_tail(path: str, max_bytes: int = 4096) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            if size <= max_bytes:
                f.seek(0)
            else:
                f.seek(size - max_bytes)
            data = f.read()
        try:
            return data.decode("utf-8", errors="replace")
        except Exception:
            return data.decode(errors="replace")
    except Exception:
        return ""


def truncate_text(value: str | None, limit: int = 4000) -> str:
    if not value:
        return ""
    if len(value) <= limit:
        return value
    suffix = f"\n...[truncated {len(value) - limit} chars]"
    return value[:limit] + suffix


def recorder_pid(session_dir: str) -> int | None:
    return read_pid(os.path.join(session_dir, "recorder.pid"))


def recorder_running(session_dir: str | None) -> bool:
    if not session_dir:
        return False
    pid = recorder_pid(session_dir)
    return pid is not None and pid_running(pid)


def recorder_state(session_dir: str | None) -> str | None:
    if not session_dir:
        return None
    state_file = os.path.join(session_dir, "recorder.state")
    try:
        with open(state_file) as f:
            return f.read().strip() or None
    except Exception:
        return None


def write_recorder_state(session_dir: str, state: str) -> None:
    try:
        with open(os.path.join(session_dir, "recorder.state"), "w") as f:
            f.write(state)
    except Exception:
        pass


async def follow_file(path: str, sleep_sec: float = 0.5):
    """Asynchronous generator that yields new lines appended to a file."""
    with open(path, errors="replace") as f:
        # Go to the end of the file
        f.seek(0, os.SEEK_END)
        while True:
            line = f.readline()
            if not line:
                await asyncio.sleep(sleep_sec)
                continue
            yield line.rstrip("\n")


def read_committed_lifecycle_lines(path: str, limit: int) -> list[str]:
    """Return bounded, validated lifecycle text without inventing delimiters."""
    lines = []
    rejected = 0
    for raw in read_lifecycle_tail(path, limit):
        try:
            decode_lifecycle_record(raw)
            lines.append(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            rejected += 1
    if rejected:
        logging.getLogger("winebot").warning("Rejected %d lifecycle journal records", rejected)
    return lines


async def follow_lifecycle_file(path: str, sleep_sec: float = 0.5):
    """Follow only complete, bounded lifecycle records in the opened generation."""
    logger = logging.getLogger("winebot")
    try:
        with open(path, "rb") as handle:
            opened = os.fstat(handle.fileno())
            offset = handle.seek(0, os.SEEK_END)
            discard = False
            if offset:
                handle.seek(offset - 1)
                discard = handle.read(1) != b"\n"
            pending = bytearray()
            warned = False
            while True:
                current = os.stat(path)
                if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino) or current.st_size < handle.tell():
                    logger.warning("Lifecycle journal generation changed; follow ended")
                    return
                chunk = handle.readline(LIFECYCLE_RECORD_MAX_BYTES + 1)
                if not chunk:
                    await asyncio.sleep(sleep_sec)
                    continue
                committed = chunk.endswith(b"\n")
                payload = chunk[:-1] if committed else chunk
                if not discard:
                    if len(pending) + len(payload) > LIFECYCLE_RECORD_MAX_BYTES:
                        discard = True
                        pending.clear()
                        if not warned:
                            logger.warning("Rejected lifecycle journal record during follow")
                            warned = True
                    else:
                        pending.extend(payload)
                if committed:
                    if not discard:
                        try:
                            decode_lifecycle_record(bytes(pending))
                            line = pending.decode("utf-8")
                        except (ValueError, RecursionError):
                            if not warned:
                                logger.warning("Rejected lifecycle journal record during follow")
                                warned = True
                        else:
                            current = os.stat(path)
                            if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino) or current.st_size < handle.tell():
                                logger.warning("Lifecycle journal generation changed; follow ended")
                                return
                            yield line
                    discard = False
                    pending.clear()
                await asyncio.sleep(0)
    except OSError:
        logger.warning("Lifecycle journal unavailable; follow ended")


def cleanup_old_sessions(
    max_sessions: int | None = None, ttl_days: int | None = None
) -> int:
    """Delete old sessions by count/age, deferring on creation contention."""
    root = os.path.realpath(config.WINEBOT_SESSION_ROOT)
    if not os.path.isdir(root):
        return 0
    with session_transaction_fence() as transaction:
        if not transaction:
            return 0
        with _session_root_fence(root) as acquired:
            if not acquired:
                return 0
            return _cleanup_old_sessions_locked(root, max_sessions, ttl_days)


def _session_handover_pending(path: str) -> bool:
    """An intent or unfinished intent write requires recovery before retention."""
    for name in ("session.transition.json", "session.transition.json.tmp"):
        try:
            os.lstat(os.path.join(path, name))
        except FileNotFoundError:
            continue
        except OSError:
            return True
        else:
            return True
    return False


def _cleanup_old_sessions_locked(
    root: str, max_sessions: int | None, ttl_days: int | None
) -> int:
    import shutil

    # The pointer reader deliberately collapses missing/unreadable/empty into
    # None. That is not proof that there is no active session. Do not delete
    # anything until the active owner and pending recovery are unambiguous.
    current_session = read_session_dir()
    if not current_session or not os.path.isabs(current_session):
        return 0
    try:
        current_path = os.path.realpath(current_session, strict=True)
        if not os.path.isdir(current_path) or _session_handover_pending(current_path):
            return 0
        names = os.listdir(root)
        # Include explicit IDs, and check the active path even outside root.
        # A marker may be the only remaining durable reference to its peer.
        for name in names:
            path = os.path.join(root, name)
            if os.path.isdir(path) and _session_handover_pending(path):
                return 0
    except OSError:
        return 0
    sessions: list[dict[str, Any]] = []
    for name in names:
        if not name.startswith("session-"):
            continue
        path = os.path.join(root, name)
        if not os.path.isdir(path):
            continue
        if current_path and os.path.realpath(path) == current_path:
            continue
        sessions.append({"path": path, "mtime": os.path.getmtime(path)})

    # Sort by mtime (newest first)
    sessions.sort(key=lambda s: s["mtime"], reverse=True)

    deleted_count = 0
    now = time.time()

    for i, s in enumerate(sessions):
        should_delete = False

        # 1. TTL Check
        if ttl_days is not None:
            age_days = (now - s["mtime"]) / 86400
            if age_days > ttl_days:
                should_delete = True

        # 2. Max Sessions Check (Index starts at 0, so i=10 means it's the 11th session)
        if max_sessions is not None and i >= max_sessions:
            should_delete = True

        if should_delete:
            try:
                shutil.rmtree(s["path"])
                deleted_count += 1
            except Exception:
                pass

    return deleted_count

"""Local operation snapshots. Request content and raw command results stay out."""

import json
import os
import re
from pathlib import Path
from typing import Any

from api.utils.files import _atomic_write_json
from api.utils.logging import logger

_LIMIT = 131072
_OP_ID = re.compile(r"op-[0-9a-f]{12}")
_FIELDS = (
    "operation_id", "kind", "status", "session_id", "request_id", "work_id", "runtime_id",
    "parent_operation_id", "created_at", "updated_at", "updated_epoch_ms",
    "heartbeat_at", "heartbeat_epoch_ms", "phase", "progress", "events",
    "last_event_sequence", "dropped_events",
)


class OperationJournal:
    def __init__(self, path: Path):
        self.path = path
        self._unavailable = False

    def _warn(self):
        if not self._unavailable:
            logger.warning("Operation event journal unavailable. Live status is still available.")
            self._unavailable = True

    def write(self, record):
        try:
            if not self.path.parent.is_dir() or self.path.is_symlink():
                self._warn()
                return
            data = {field: record[field] for field in _FIELDS}
            if "capture_id" in record:
                data["capture_id"] = record["capture_id"]
            # Use atomic, durable file replacement for process and container restart.
            _atomic_write_json(str(self.path / f"{record['operation_id']}.json"), data)
            self._unavailable = False
        except OSError:
            self._warn()

    def remove(self, operation_id):
        try:
            if not self.path.is_symlink():
                (self.path / f"{operation_id}.json").unlink(missing_ok=True)
        except OSError:
            self._warn()

    def load(self):
        records: list[dict[str, Any]] = []
        if self.path.is_symlink():
            self._warn()
            return records
        try:
            for entry in self.path.glob("op-*.json"):
                if not _OP_ID.fullmatch(entry.stem) or entry.is_symlink() or not entry.is_file():
                    continue
                try:
                    with entry.open("rb") as stream:
                        payload = stream.read(_LIMIT + 1)
                    if len(payload) > _LIMIT:
                        raise ValueError("Oversized operation snapshot")
                    data = json.loads(payload)
                    item = {field: data[field] for field in _FIELDS}
                    if (item["operation_id"] != entry.stem
                            or item["status"] not in ("running", "failed", "succeeded")
                            or any(type(item[key]) is not int for key in (
                                "updated_epoch_ms", "heartbeat_epoch_ms", "last_event_sequence",
                                "dropped_events", "progress",
                            ))
                            or not isinstance(item["events"], list)
                            or any(not isinstance(event, dict) or type(event.get("sequence")) is not int
                                   or not isinstance(event.get("event"), str) for event in item["events"])):
                        raise ValueError("Invalid operation snapshot")
                    capture_id = data.get("capture_id")
                    if isinstance(capture_id, str) and re.fullmatch(r"capture-[0-9a-f]{32}", capture_id):
                        item["capture_id"] = capture_id
                except (OSError, ValueError, TypeError, KeyError):
                    logger.warning("Skipped an unreadable operation event snapshot.")
                    continue
                item.update(session_dir=None, message="restored", error="", result={}, phases=[])
                records.append(item)
        except OSError:
            self._warn()
        return records


journal = OperationJournal(Path(os.environ.get("WINEBOT_OPERATION_JOURNAL_DIR", "/artifacts/operations")))

"""Synthetic QEMU journey oracle: sampled key state is not causal delivery proof."""

import json
import os
import re
import stat
import tempfile
from collections import Counter
from pathlib import Path


def trace_evidence(events, *, session, title, start_ms, end_ms, expected_keys, expected_vks):
    """Require a fresh scoped expected-VK pair and exact separate API receipts.

    Call with events from the explicitly requested session's Windows trace endpoint.
    API receipts do not carry a native session ID; the endpoint scope is required.
    """
    if (not isinstance(events, list) or not isinstance(session, str) or not session
            or not isinstance(title, str) or not title
            or type(start_ms) is not int or type(end_ms) is not int
            or not 0 <= start_ms <= end_ms or not isinstance(expected_keys, dict)
            or not expected_keys or any(not isinstance(k, str) or not re.fullmatch(r"[0-9a-f]{32}", k)
                                        or not isinstance(v, str) or not v for k, v in expected_keys.items())
            or not isinstance(expected_vks, (set, frozenset)) or not expected_vks
            or any(not isinstance(v, str) or not re.fullmatch(r"vk[0-9A-F]{2}", v)
                   or v == "vk00" for v in expected_vks)):
        return False
    requested = set(expected_keys)
    receipts = set()
    down = {}
    paired = False
    for event in events:
        if not isinstance(event, dict):
            return False
        ts = event.get("timestamp_epoch_ms")
        if type(ts) is not int or not start_ms <= ts <= end_ms:
            continue
        if event.get("source") != "windows":
            continue
        if event.get("event") == "key_sent":
            tid = event.get("trace_id")
            if isinstance(tid, str) and tid in requested:
                if (tid in receipts or event.get("keys") != expected_keys[tid]
                        or event.get("origin") != "agent" or event.get("backend") != "ahk"
                        or event.get("session_id", session) != session):
                    return False
                receipts.add(tid)
        if (event.get("tool") != "ahk_hook" or event.get("session_id") != session
                or event.get("window_title") != title or event.get("origin") != "unknown"):
            continue
        vk = event.get("vk")
        if not isinstance(vk, str) or vk not in expected_vks:
            continue
        if event.get("event") == "keydown":
            if vk in down:
                return False
            down[vk] = ts
        elif event.get("event") == "keyup" and vk in down:
            if down.pop(vk) > ts:
                return False
            paired = True
    return paired and receipts == requested


def trace_screen(events, *, session, title, start_ms, end_ms, expected_keys, expected_vks, max_events=200):
    """Count bounded response evidence, not native delivery or true loss.

    The expected API receipts are client-issued identities. Sampled VK pairs
    are independently scoped observations; they do not carry those identities.
    A full response can be truncated, and repeated polling is not a census.
    """
    if max_events not in (200, 4096) or not isinstance(events, list) or len(events) > max_events:
        return None
    seen = set()
    pending = {}
    types = set()
    pairs = 0
    for event in events:
        if not isinstance(event, dict):
            return None
        if event.get("source") != "windows":
            continue
        tid = event.get("trace_id")
        is_receipt = (event.get("event") == "key_sent" and isinstance(tid, str)
                      and tid in expected_keys)
        vk = event.get("vk")
        is_sample = (event.get("tool") == "ahk_hook" and event.get("session_id") == session
                     and event.get("window_title") == title and event.get("origin") == "unknown"
                     and isinstance(vk, str) and vk in expected_vks
                     and event.get("event") in ("keydown", "keyup"))
        if not (is_receipt or is_sample):
            continue
        ts = event.get("timestamp_epoch_ms")
        if type(ts) is not int:
            return None
        if not start_ms <= ts <= end_ms:
            continue
        if is_receipt:
            if (tid in seen or event.get("keys") != expected_keys[tid]
                    or event.get("origin") != "agent" or event.get("backend") != "ahk"
                    or event.get("session_id", session) != session):
                return None
            seen.add(tid)
        elif event["event"] == "keydown":
            if vk in pending:
                return None
            pending[vk] = ts
        elif vk in pending:
            if pending.pop(vk) > ts:
                return None
            types.add(vk)
            pairs += 1
    return len(events), len(seen), len(types), pairs


def window_overlap(file_events, response_events, *, start_ms, end_ms):
    """Compare exact JSON record multiplicities within the same timestamp window.

    The file snapshot is later than the API response. Counts are diagnostic,
    not proof of retrieval loss, event causality or native delivery.
    """
    if (type(start_ms) is not int or type(end_ms) is not int
            or not 0 <= start_ms <= end_ms):
        return None

    def scoped(records, limit):
        if not isinstance(records, list) or len(records) > limit:
            raise ValueError("invalid bounded record list")
        counts = Counter()
        for row in records:
            if not isinstance(row, dict):
                raise ValueError("invalid record")
            ts = row.get("timestamp_epoch_ms")
            if type(ts) is not int:
                raise ValueError("invalid timestamp")
            if start_ms <= ts <= end_ms:
                counts[json.dumps(row, sort_keys=True, separators=(",", ":"), allow_nan=False)] += 1
        return counts

    try:
        direct = scoped(file_events, 4096)
        response = scoped(response_events, 200)
        return sum(direct.values()), sum(response.values()), sum((direct & response).values())
    except (ValueError, TypeError, RecursionError):
        return None


def producer_screen(root, *, response_events=None, **options):
    """Read the scoped synthetic producer journal without following links.

    The file is the API's upstream journal, not a native input-event oracle.
    Reject incomplete/unstable snapshots and keep raw records in the guest.
    """
    session = options.get("session")
    if (not isinstance(session, str) or not re.fullmatch(r"[a-zA-Z0-9._-]{1,128}", session)
            or session in (".", "..")):
        return None
    opened = []
    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        opened.append(os.open(root, flags))
        for component in ("sessions", session, "logs"):
            opened.append(os.open(component, flags, dir_fd=opened[-1]))
        fd = os.open("input_events_windows.jsonl", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                     dir_fd=opened[-1])
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= 1_048_576:
                return None
            raw = stream.read(before.st_size + 1)
            after = os.fstat(stream.fileno())
            if (len(raw) != before.st_size or not raw.endswith(b"\n")
                    or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)):
                return None
        lines = raw.splitlines()
        if len(lines) > 4096:
            return None
        events = [json.loads(line) for line in lines]
        screen = trace_screen(events, **options, max_events=4096)
        if response_events is None or screen is None:
            return screen
        overlap = window_overlap(events, response_events, start_ms=options["start_ms"],
                                 end_ms=options["end_ms"])
        return screen + overlap if overlap is not None else None
    except (OSError, ValueError, TypeError, RecursionError):
        return None
    finally:
        for fd in reversed(opened):
            os.close(fd)


def self_test():
    ids = ["a" * 32, "b" * 32]
    keys = {ids[0]: "ctrl+a", ids[1]: "ctrl+s"}
    options = dict(session="s", title="fixture - Notepad", start_ms=100, end_ms=200,
                   expected_keys=keys, expected_vks={"vk41", "vk53"})
    down = dict(source="windows", tool="ahk_hook", session_id="s", window_title=options["title"],
                origin="unknown", event="keydown", vk="vk41", timestamp_epoch_ms=110)
    up = dict(down, event="keyup", timestamp_epoch_ms=120)
    receipts = [dict(source="windows", event="key_sent", origin="agent", backend="ahk",
                     trace_id=x, keys=keys[x], timestamp_epoch_ms=130) for x in ids]
    cases = [
        ([down, up, *receipts], {}, True),
        ([down, dict(up, timestamp_epoch_ms=110), *receipts], {}, True),
        ([dict(down, timestamp_epoch_ms=99), up, *receipts], {}, False),
        ([down, dict(up, timestamp_epoch_ms=201), *receipts], {}, False),
        ([down, dict(up, session_id="other"), *receipts], {}, False),
        ([down, dict(up, window_title="other fixture - Notepad"), *receipts], {}, False),
        ([down, dict(up, vk="vk53"), *receipts], {}, False),
        ([up, down, *receipts], {}, False),
        ([down, dict(up, timestamp_epoch_ms=105), *receipts], {}, False),
        ([down, up, receipts[0]], {}, False),
        ([down, up, *receipts, receipts[0]], {}, False),
        ([down, up, receipts[0], dict(receipts[1], backend="xdotool")], {}, False),
        ([down, up, receipts[0], dict(receipts[1], origin="unknown")], {}, False),
        ([down, up, receipts[0], dict(receipts[1], trace_id=[])], {}, False),
        ([down, dict(up, timestamp_epoch_ms=True), *receipts], {}, False),
        ([down, up, *receipts, None], {}, False),
        ([down, up, *receipts], {"expected_keys": {}}, False),
        ([down, up, *receipts], {"expected_keys": {ids[0]: True}}, False),
        ([down, up, *receipts], {"start_ms": True}, False),
        ([down, up, *receipts], {"end_ms": 99}, False),
        ([down, up, receipts[0], dict(receipts[1], keys="ctrl+x")], {}, False),
        ([down, up, receipts[0], dict(receipts[1], session_id="other")], {}, False),
        ([down, up, *receipts, dict(receipts[1], backend="xdotool")], {}, False),
        ([dict(down, vk="vk42"), dict(up, vk="vk42"), *receipts], {}, False),
        ([down, down, up, *receipts], {}, False),
        ([down, dict(up, origin="agent"), *receipts], {}, False),
        ([down, up, *receipts], {"expected_vks": set()}, False),
        ([down, up, *receipts], {"expected_vks": {"vk00"}}, False),
        ([down, up, *receipts], {"expected_vks": ["vk41"]}, False),
        ([dict(down, vk="vk53"), dict(up, vk="vk53"), *receipts], {}, True),
    ]
    for i, (events, overrides, expected) in enumerate(cases):
        actual = trace_evidence(events, **(options | overrides))
        if actual is not expected:
            raise RuntimeError(f"synthetic trace control {i} failed")
    print(f"PASS: {len(cases)} synthetic trace controls")
    down_s = dict(down, vk="vk53")
    up_s = dict(up, vk="vk53")
    screens = [
        ([down, up, *receipts], (4, 2, 1, 1)),
        ([down, up, down_s, up_s, *receipts], (6, 2, 2, 2)),
        ([down, *receipts], (3, 2, 0, 0)),
        ([down, up, receipts[0]], (3, 1, 1, 1)),
        ([dict(down, session_id="other"), up, *receipts], (4, 2, 0, 0)),
        ([dict(down, timestamp_epoch_ms=99), up, *receipts], (4, 2, 0, 0)),
        ([down, up, down, up, *receipts], (6, 2, 1, 2)),
        ([down, up, *receipts, receipts[0]], None),
        ([down, down, up, *receipts], None),
        ([down, dict(up, timestamp_epoch_ms=105), *receipts], None),
        ([down, dict(up, timestamp_epoch_ms=True), *receipts], None),
        ([down, up, *receipts, None], None),
        ([{}] * 201, None),
        ([{}] * 200, (200, 0, 0, 0)),
    ]
    for i, (events, expected) in enumerate(screens):
        if trace_screen(events, **options) != expected:
            raise RuntimeError(f"synthetic trace screen control {i} failed")
    print(f"PASS: {len(screens)} synthetic trace screen controls")
    overlap_cases = [
        ([down, up, *receipts], [up, down, *receipts], (4, 4, 4)),
        ([down, down, up], [down, up, up], (3, 3, 2)),
        ([down, dict(up, timestamp_epoch_ms=201)], [down], (1, 1, 1)),
        ([down], [up], (1, 1, 0)),
        ([], [], (0, 0, 0)),
        ([down, {}], [down], None),
        ([down], [dict(up, timestamp_epoch_ms=True)], None),
        ([down], [down] * 201, None),
        ([down] * 4097, [down], None),
        ([dict(down, value=float("nan"))], [down], None),
    ]
    for file_rows, response_rows, expected in overlap_cases:
        if window_overlap(file_rows, response_rows, start_ms=100, end_ms=200) != expected:
            raise RuntimeError("synthetic trace overlap control failed")
    print(f"PASS: {len(overlap_cases)} synthetic trace overlap controls")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        log = root / "sessions" / "s" / "logs" / "input_events_windows.jsonl"
        log.parent.mkdir(parents=True)
        payload = b"".join(json.dumps(x).encode() + b"\n" for x in [down, up, *receipts])
        cases = [
            (payload, (4, 2, 1, 1)),
            (b"{}\n" * 201 + payload, (205, 2, 1, 1)),
            (payload[:-1], None),
            (payload + b"bad\n", None),
            (b"{}\n" * 4097, None),
            (b"x" * 1_048_577, None),
            (b"", None),
        ]
        for data, expected in cases:
            log.write_bytes(data)
            if producer_screen(root, **options) != expected:
                raise RuntimeError("synthetic producer journal control failed")
        log.write_bytes(payload)
        if producer_screen(root, response_events=[down, up], **options) != (4, 2, 1, 1, 4, 2, 2):
            raise RuntimeError("synthetic producer overlap integration control failed")
        log.unlink()
        target = root / "other.jsonl"
        target.write_bytes(payload)
        log.symlink_to(target)
        if producer_screen(root, **options) is not None:
            raise RuntimeError("synthetic producer symlink control failed")
        log.unlink()
        if producer_screen(root, **options) is not None:
            raise RuntimeError("synthetic missing producer journal control failed")
        if producer_screen(root, **(options | {"session": ".."})) is not None:
            raise RuntimeError("synthetic producer session control failed")
    print(f"PASS: {len(cases) + 4} synthetic producer journal controls")


if __name__ == "__main__":
    self_test()

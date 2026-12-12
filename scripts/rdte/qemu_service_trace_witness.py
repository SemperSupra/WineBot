"""Synthetic QEMU journey oracle: sampled key state is not causal delivery proof."""

import re


def trace_evidence(events, *, session, title, start_ms, end_ms, trace_ids):
    """Require fresh, scoped sampled pair and separate API receipt coverage."""
    if (not isinstance(events, list) or not isinstance(session, str) or not session
            or not isinstance(title, str) or not title
            or type(start_ms) is not int or type(end_ms) is not int
            or not 0 <= start_ms <= end_ms or not isinstance(trace_ids, list)
            or not trace_ids or any(not isinstance(x, str) or not re.fullmatch(r"[0-9a-f]{32}", x)
                                    for x in trace_ids)
            or len(set(trace_ids)) != len(trace_ids)):
        return False
    requested = set(trace_ids)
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
        if (event.get("event") == "key_sent" and event.get("origin") == "agent"
                and event.get("backend") == "ahk"):
            tid = event.get("trace_id")
            if isinstance(tid, str) and tid in requested:
                if tid in receipts:
                    return False
                receipts.add(tid)
        if (event.get("tool") != "ahk_hook" or event.get("session_id") != session
                or event.get("window_title") != title):
            continue
        vk = event.get("vk")
        if not isinstance(vk, str) or not re.fullmatch(r"vk[0-9A-F]{2}", vk):
            continue
        if event.get("event") == "keydown":
            down[vk] = ts
        elif event.get("event") == "keyup" and vk in down:
            paired |= down.pop(vk) <= ts
    return paired and receipts == requested


def self_test():
    ids = ["a" * 32, "b" * 32]
    options = dict(session="s", title="fixture - Notepad", start_ms=100, end_ms=200, trace_ids=ids)
    down = dict(source="windows", tool="ahk_hook", session_id="s", window_title=options["title"],
                event="keydown", vk="vk41", timestamp_epoch_ms=110)
    up = dict(down, event="keyup", timestamp_epoch_ms=120)
    receipts = [dict(source="windows", event="key_sent", origin="agent", backend="ahk",
                     trace_id=x, timestamp_epoch_ms=130) for x in ids]
    cases = [
        ([down, up, *receipts], {}, True),
        ([down, dict(up, timestamp_epoch_ms=110), *receipts], {}, True),
        ([dict(down, timestamp_epoch_ms=99), up, *receipts], {}, False),
        ([down, dict(up, timestamp_epoch_ms=201), *receipts], {}, False),
        ([down, dict(up, session_id="other"), *receipts], {}, False),
        ([down, dict(up, window_title="other fixture - Notepad"), *receipts], {}, False),
        ([down, dict(up, vk="vk42"), *receipts], {}, False),
        ([up, down, *receipts], {}, False),
        ([down, dict(up, timestamp_epoch_ms=105), *receipts], {}, False),
        ([down, up, receipts[0]], {}, False),
        ([down, up, *receipts, receipts[0]], {}, False),
        ([down, up, receipts[0], dict(receipts[1], backend="xdotool")], {}, False),
        ([down, up, receipts[0], dict(receipts[1], origin="unknown")], {}, False),
        ([down, up, receipts[0], dict(receipts[1], trace_id=[])], {}, False),
        ([down, dict(up, timestamp_epoch_ms=True), *receipts], {}, False),
        ([down, up, *receipts, None], {}, False),
        ([down, up, *receipts], {"trace_ids": [ids[0], ids[0]]}, False),
        ([down, up, *receipts], {"trace_ids": []}, False),
        ([down, up, *receipts], {"start_ms": True}, False),
        ([down, up, *receipts], {"end_ms": 99}, False),
    ]
    for i, (events, overrides, expected) in enumerate(cases):
        actual = trace_evidence(events, **(options | overrides))
        if actual is not expected:
            raise RuntimeError(f"synthetic trace control {i} failed")
    print(f"PASS: {len(cases)} synthetic trace controls")


if __name__ == "__main__":
    self_test()

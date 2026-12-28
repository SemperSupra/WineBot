#!/usr/bin/env python3
"""Held initializer entrypoint; transport only, not host authentication."""
import os
import re
import select
import time


def admit(fd, generation, timeout=15):
    if not re.fullmatch(r"[0-9a-f]{64}", generation):
        return False
    expected = generation.encode("ascii") + b"\nCOMMIT\n"
    deadline = time.monotonic() + timeout
    data = b""
    while True:
        left = deadline - time.monotonic()
        if left <= 0 or not select.select([fd], [], [], left)[0]:
            return False
        part = os.read(fd, len(expected) + 1 - len(data))
        if not part:
            return data == expected and time.monotonic() < deadline
        data += part
        if not expected.startswith(data):
            return False


def main():
    try:
        allowed = admit(0, os.environ.get("WINEBOT_INIT_GENERATION", ""))
    except (OSError, ValueError):
        allowed = False
    if not allowed:
        print("STATE_LAYER_DIAGNOSTIC stage=admission_refused", flush=True)
        return 1
    # Do not let caller-controlled command arguments choose the effect target.
    os.execv("/bin/sh", ["/bin/sh", "/scripts/layers/prepare-state.sh"])
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

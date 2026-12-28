#!/usr/bin/env python3
"""IC1 public-runner-only real Wine keyboard dispatch acceptance.

The TestClient exercises real FastAPI routing and real xdotool→Wine input.
Only session path/evidence bookkeeping is isolated; keyboard dispatch is NEVER
mocked. No user environment, network service, screenshot or raw trace upload.
This is not a test of live-server process isolation or in-flight cancellation.
"""

import asyncio
import os
import re
import subprocess
import time
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from api.core.broker import broker
from api.core.models import UserIntent
from api.server import app

PROOF = Path("/userdata/ic1-editor.txt")
SESSION = "/artifacts/sessions/ic1-broker-live"
HEADER = {"X-API-Key": "ic1-public-runner-synthetic-token-only"}


def fail(stage: str) -> None:
    raise RuntimeError(f"IC1_BROKER_CAUSE={stage}")


def unique_window_id(returncode: int, output: str) -> str | None:
    if returncode or not re.fullmatch(r"[1-9][0-9]{0,9}(?:\r?\n)?", output):
        return None
    value = output.rstrip("\r\n")
    return value if int(value) <= 0xFFFFFFFF else None


def exact_append(before: bytes, after: bytes, suffix: bytes) -> bool:
    return before in (b"ic1-before\nIC1-APP-INPUT-PROOF", b"ic1-before\r\nIC1-APP-INPUT-PROOF") and after == before + suffix


def is_editor_title(title: str) -> bool:
    document, sep, _ = title.rstrip("\r\n").removeprefix("*").partition(" - Notepad++")
    return bool(sep) and document.replace("\\", "/").rsplit("/", 1)[-1] == "ic1-editor.txt"


def read_proof() -> bytes:
    # The disposable fixture is tiny. Never accept a truncated prefix.
    with PROOF.open("rb") as stream:
        return stream.read(1025)


def window_identity(window: str) -> tuple[str, str] | None:
    title = subprocess.run(
        ["xdotool", "getwindowname", window],
        capture_output=True, text=True, timeout=5, check=False,
    )
    pid = subprocess.run(
        ["xdotool", "getwindowpid", window],
        capture_output=True, text=True, timeout=5, check=False,
    )
    process = unique_window_id(pid.returncode, pid.stdout)
    if title.returncode or not is_editor_title(title.stdout) or process is None:
        return None
    # X11-reported PID is correlation evidence, not a native process oracle.
    return window, process


def verify_oracle_controls() -> None:
    base = b"ic1-before\nIC1-APP-INPUT-PROOF"
    crlf = base.replace(b"\n", b"\r\n")
    windows = [
        (0, "17\n", "17"), (0, "4294967295\r\n", "4294967295"),
        (1, "17\n", None), (0, "17\n18\n", None), (0, "17\n17\n", None),
        (0, "0\n", None), (0, "4294967296\n", None), (0, "１７\n", None),
        (0, "017\n", None), (0, "garbage\n17\n", None), (0, "", None),
        (0, "17\n\n", None),
    ]
    files = [
        (base, base + b"z", True), (crlf, crlf + b"z", True),
        (base, base, False), (base + b"z", base + b"z", False),
        (base, b"wrong" + base + b"z", False), (base, base + b"zz", False),
        (base, base + b"z\n", False), (base, crlf + b"z", False),
        (base, base + b"y", False),
    ]
    titles = [
        ("ic1-editor.txt - Notepad++\n", True),
        ("*C:\\userdata\\ic1-editor.txt - Notepad++\n", True),
        ("other.txt - Notepad++", False),
        ("other-ic1-editor.txt - Notepad++", False),
        ("ic1-editor.txt - Other", False),
    ]
    if any(unique_window_id(rc, value) != expected for rc, value, expected in windows):
        fail("unexpected_harness_exception")
    if any(exact_append(before, after, b"z") != expected for before, after, expected in files):
        fail("unexpected_harness_exception")
    if any(is_editor_title(title) != expected for title, expected in titles):
        fail("unexpected_harness_exception")
    print("IC1_BROKER_ORACLES=26_controls_pass", flush=True)


def main() -> None:
    if (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("GITHUB_EVENT_NAME") != "pull_request"
        or os.environ.get("WINEBOT_STATE_MODEL") != "layered"
    ):
        fail("unqualified_venue")
    verify_oracle_controls()
    if not PROOF.is_file():
        fail("missing_real_editor_baseline")
    original_bytes = read_proof()
    if not exact_append(original_bytes, original_bytes, b""):
        fail("missing_real_editor_baseline")
    found = subprocess.run(
        ["xdotool", "search", "--onlyvisible", "--name", "Notepad[+][+]"],
        capture_output=True, text=True, timeout=10, check=False,
    )
    window = unique_window_id(found.returncode, found.stdout)
    if window is None:
        fail("real_window_missing")
    identity = window_identity(window)
    if identity is None:
        fail("real_window_missing")
    active = subprocess.run(
        ["xdotool", "windowactivate", "--sync", window],
        capture_output=True, timeout=15, check=False,
    )
    if active.returncode:
        fail("real_window_focus")

    if window_identity(window) != identity or read_proof() != original_bytes:
        fail("real_window_focus")

    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, {
            "API_TOKEN": HEADER["X-API-Key"],
            "MODE": "interactive",
        }))
        # Only session metadata and trace persistence are test-isolated.
        # Input execution remains the actual API implementation and xdotool.
        # Middleware and lifespan must see the same synthetic session ID as
        # the control router; otherwise they can silently rebind the broker
        # to an unrelated active recorder session on every API request.
        stack.enter_context(patch("api.server.read_session_dir", return_value=SESSION))
        stack.enter_context(patch("api.routers.control.read_session_dir", return_value=SESSION))
        stack.enter_context(patch("api.routers.input._require_active_session", return_value=SESSION))
        stack.enter_context(patch("api.routers.input.append_input_event"))
        stack.enter_context(patch("api.routers.input.append_trace_event"))
        stack.enter_context(patch("api.routers.input.input_trace_windows_log_path", return_value="/tmp/ic1-fake-trace"))
        stack.enter_context(patch("api.routers.input.emit_operation_timing"))
        stack.enter_context(patch("api.routers.control.emit_operation_timing"))

        asyncio.run(broker.set_user_intent(UserIntent.WAIT))
        asyncio.run(broker.update_session("ic1-broker-live", interactive=True))

        # Use the same in-process route harness as the proven HTTP unit tests.
        # Entering TestClient lifespan would mutate unrelated real service state.
        client = TestClient(app)
        def key(keys: str, *, targeted: bool = True):
            payload = {"keys": keys, "backend": "xdotool"}
            if targeted:
                payload["window_id"] = window
            return client.post("/input/key", json=payload, headers=HEADER)

        def focused_differential() -> str:
            # Diagnostic only: same buffer, NOT an independent cold-state
            # control. Never waive or reclassify the original targeted failure.
            # This is an isolated disposable desktop; focus checks are not an
            # atomic target-binding guarantee for a shared production desktop.
            for chord in ("ctrl+End", "y", "ctrl+s"):
                observed = subprocess.run(
                    ["xdotool", "getactivewindow"], capture_output=True,
                    text=True, timeout=5, check=False,
                )
                if (
                    unique_window_id(observed.returncode, observed.stdout) != window
                    or window_identity(window) != identity
                ):
                    return "focused_xtest_focus_mismatch"
                if key(chord, targeted=False).status_code != 200:
                    return "focused_xtest_dispatch_failed"
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                # z may have been inserted but not saved by directed delivery.
                persisted = read_proof()
                if any(exact_append(original_bytes, persisted, suffix) for suffix in (b"y", b"zy")):
                    return "focused_xtest_pass"
                time.sleep(0.25)
            return "focused_xtest_save_failed"

        if key("z").status_code != 423:
            fail("unguarded_input")
        challenge = client.post(
            "/sessions/ic1-broker-live/control/challenge", headers=HEADER
        )
        if challenge.status_code != 200:
            fail("challenge_denied")
        grant = client.post(
            "/sessions/ic1-broker-live/control/grant",
            headers=HEADER,
            json={
                "lease_seconds": 90,
                "user_ack": True,
                "challenge_token": challenge.json()["token"],
            },
        )
        if grant.status_code != 200:
            fail("grant_denied")
        for chord in ("ctrl+End", "z", "ctrl+s"):
            if window_identity(window) != identity:
                fail("real_window_missing")
            if key(chord).status_code != 200:
                fail("real_key_dispatch")
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if exact_append(original_bytes, read_proof(), b"z"):
                break
            time.sleep(0.25)
        else:
            try:
                outcome = focused_differential()
            except Exception:
                outcome = "focused_xtest_probe_error"
            print("IC1_BROKER_DIFFERENTIAL=" + outcome, flush=True)
            fail("real_wine_save_postcondition")
        stopped = client.post(
            "/sessions/ic1-broker-live/user_intent",
            headers=HEADER, json={"intent": "STOP_NOW"},
        )
        if stopped.status_code != 200 or key("z").status_code != 423:
            fail("emergency_stop_not_enforced")
    print("IC1_BROKER=real_wine_keyboard_and_stop_pass")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Do not leak paths, tokens, desktop text or Wine output in CI logs.
        if not isinstance(exc, RuntimeError) or not str(exc).startswith("IC1_BROKER_CAUSE="):
            print("IC1_BROKER_CAUSE=unexpected_harness_exception")
        raise

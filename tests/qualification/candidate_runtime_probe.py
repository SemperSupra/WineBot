"""Live OCI qualification, streamed into the tested container; no mock providers."""

import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

MODE, PHASE = sys.argv[1:3]


def report_failure(kind, value, traceback):
    """Emit only a fixed category and the public probe's source line."""
    admitted = {
        "AssertionError", "KeyError", "FileNotFoundError", "PermissionError",
        "TimeoutExpired", "CalledProcessError", "URLError", "ConnectionError",
        "JSONDecodeError", "UnicodeDecodeError", "OSError", "TypeError",
    }
    category = kind.__name__ if kind.__name__ in admitted else "Exception"
    line = 0
    while traceback:
        if traceback.tb_frame.f_code.co_filename == "<stdin>":
            line = traceback.tb_lineno
        traceback = traceback.tb_next
    print(f"WINE11_CANDIDATE_PROBE category={category} line={line}", flush=True)


sys.excepthook = report_failure
assert MODE in {"runtime", "instrumented"}
assert PHASE in {"health", "journey", "pressure", "replay", "target_seed", "target_sibling", "target_missing", "target_retire"}
TOKEN = os.environ["API_TOKEN"]
READONLY = os.environ["API_READONLY_TOKEN"]
FILE = Path("/userdata/winebot-candidate-probe.txt")
TEXT = "WineBot disposable Wine 11 qualification"


def request(path, token, body=None, timeout=10):
    headers = {"X-API-Key": token} if token else {}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        "http://127.0.0.1:8000" + path,
        data=None if body is None else json.dumps(body).encode(),
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, None


def run(*args, timeout=30):
    return subprocess.run(
        args, check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        timeout=timeout,
    ).stdout


def saved_text():
    raw = FILE.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    return raw.decode("utf-8-sig")


def wait_windows_trace(expected):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status, trace = request("/input/trace/windows/status", READONLY, timeout=1)
        assert status == 200
        if trace["running"] is expected:
            return trace
        time.sleep(0.2)
    raise AssertionError("Windows trace state did not converge")


assert os.getuid() == 1000
assert os.environ["WINEBOT_RUNTIME_MODE"] == MODE
assert re.fullmatch(r"[0-9a-f]{40}", os.environ["WINEBOT_SOURCE_REVISION"])
assert re.match(rb"^wine-(?:1[1-9]|[2-9][0-9]|[1-9][0-9]{2})\.", run("wine", "--version"))
assert Path("/wineprefix/system.reg").is_file()
assert not Path("/opt/winebot/prefix-template").exists()
assert not Path("/opt/winebot/windows-tools/WinSpy").exists()
assert not Path("/opt/winebot/windows-tools/AutoIt").exists()
assert not Path("/opt/winebot/windows-tools/Python").exists()
for forbidden in ("gcc", "pytest", "jupyter"):
    assert shutil.which(forbidden) is None, forbidden
for optional in ("gdb", "strace", "ffmpeg"):
    assert bool(shutil.which(optional)) == (MODE == "instrumented"), optional
assert Path("/opt/winebot/hooks").exists() == (MODE == "instrumented")
try:
    Path("/opt/winebot/unauthorized-root-write").write_text("must fail")
except OSError:
    pass
else:
    raise AssertionError("root filesystem is writable")

status, health = request("/health", TOKEN)
assert status == 200 and health["status"] == "ok", "runtime health degraded"
assert health["invariants_ok"], "runtime invariants failed"
status, discovery = request("/health/runtime", READONLY)
assert status == 200
assert discovery["contract"] == "winebot.runtime/1"
assert discovery["mode"] == MODE
assert discovery["source_revision"] == os.environ["WINEBOT_SOURCE_REVISION"]
assert discovery["release_channel"] == "candidate"
assert discovery["wininspect"]["installed"] is False
assert discovery["wininspect"]["wire_compatible"] is False
assert discovery["wininspect"]["event_delivery"] == "unverified"
assert discovery["wininspect"]["state"] == ("disabled" if MODE == "runtime" else "not-installed")
if MODE == "runtime":
    assert discovery["sensors"]["input_trace"] == "disabled"
    assert discovery["sensors"]["recording"] == "disabled"
assert request("/health/runtime", "")[0] in (401, 403)
assert request("/input/key", READONLY, {"keys": "must-not-be-delivered"})[0] == 403

TARGET_NAMES = ("winebot-target-oracle.txt", "winebot-sibling-oracle.txt")


def target_windows():
    # /windows maps a failed X11 listing to an empty list. A retirement
    # witness must distinguish successful absence from observation failure.
    status, listing = request("/health/windows", READONLY)
    assert status == 200 and isinstance(listing, dict) and listing["error"] is None
    windows = listing["windows"]
    assert isinstance(windows, list) and type(listing["count"]) is int and listing["count"] == len(windows)
    assert all(isinstance(item, dict) and isinstance(item.get("title"), str)
               and isinstance(item.get("id"), str) and item["id"].isascii()
               and item["id"].isdecimal() for item in windows)
    assert len({item["id"] for item in windows}) == len(windows)
    return windows


def target_inventory():
    windows = target_windows()
    ids = {name: {item["id"] for item in windows if item["title"].startswith(name)}
           for name in TARGET_NAMES}
    assert all(len(value) == 1 for value in ids.values()) and ids[TARGET_NAMES[0]].isdisjoint(ids[TARGET_NAMES[1]])
    return ids


def target_lease(control):
    status, state = request(control, TOKEN)
    assert status == 200 and state["control_mode"] == "AGENT"
    assert state["user_intent"] == "WAIT" and state["lease_expiry"] is not None
    assert request(control + "/renew", TOKEN, {"lease_seconds": 60})[0] == 200


def target_send(name, keys):
    status, result = request("/input/key", TOKEN, {
        "keys": keys, "window_title": name, "backend": "ahk",
    })
    assert status == 200 and result["backend"] == "ahk"
    time.sleep(0.2)


def target_edit(name, text):
    for keys in ("ctrl+a", text, "ctrl+s"):
        target_send(name, keys)


def target_hook_events(session, since):
    assert re.fullmatch(r"[a-zA-Z0-9._-]{1,128}", session) and session != "." and ".." not in session
    status, trace = request(f"/input/events?source=windows&limit=200&session_id={session}&since_epoch_ms={since}", READONLY)
    assert status == 200 and isinstance(trace["events"], list)
    end_ms = time.time_ns() // 1_000_000
    return {name: {event["event"] for event in trace["events"]
                   if isinstance(event, dict) and event.get("tool") == "ahk_hook"
                   and event.get("source") == "windows" and event.get("origin") == "unknown"
                   and event.get("session_id") == session
                   and event.get("window_title") in (name, f"{name} - Notepad")
                   and event.get("event") in {"keydown", "keyup"}
                   and type(event.get("timestamp_epoch_ms")) is int
                   and since <= event["timestamp_epoch_ms"] <= end_ms} for name in TARGET_NAMES}


if PHASE.startswith("target_"):
    session_id = Path(Path("/tmp/winebot_current_session").read_text().strip()).name
    control = f"/sessions/{session_id}/control"
    if PHASE == "target_seed":
        for name in TARGET_NAMES:
            file = Path("/userdata") / name
            assert not file.exists()
            file.write_text("synthetic seed\n", encoding="utf-8")
            with open(os.devnull, "wb") as quiet:
                subprocess.Popen(["wine", "notepad.exe", "Z:\\userdata\\" + name],
                                 stdout=quiet, stderr=quiet)
        deadline = time.monotonic() + 30
        while True:
            try:
                target_inventory()
                break
            except AssertionError:
                assert time.monotonic() < deadline
                time.sleep(0.25)
        status, challenge = request(control + "/challenge", TOKEN, {})
        assert status == 200
        assert request(control + "/grant", TOKEN, {
            "lease_seconds": 60, "user_ack": True, "challenge_token": challenge["token"],
        })[0] == 200
        target_lease(control)
        target_edit(TARGET_NAMES[0], "WineBot target witness")
    elif PHASE == "target_sibling":
        before = target_inventory()
        target_lease(control)
        since = time.time_ns() // 1_000_000
        target_edit(TARGET_NAMES[1], "WineBot sibling witness")
        after = target_inventory()
        assert all(before[name] & after[name] for name in TARGET_NAMES)
        if MODE == "instrumented":
            deadline = time.monotonic() + 8
            while True:
                events = target_hook_events(session_id, since)
                assert not events[TARGET_NAMES[0]]
                if {"keydown", "keyup"} <= events[TARGET_NAMES[1]]:
                    break
                assert time.monotonic() < deadline
                time.sleep(0.2)
            assert wait_windows_trace(True)["backend"] == "ahk"
    elif PHASE == "target_missing":
        target_lease(control)
        before = target_inventory()
        absent = "WineBot synthetic absent oracle 84"
        assert not any(absent in item["title"] for item in target_windows())
        problems = False
        for backend in ("xdotool", "ahk"):
            time.sleep(0.5)
            since = time.time_ns() // 1_000_000
            statuses = [request("/input/key", TOKEN, {
                "keys": keys, "window_title": absent, "backend": backend,
            })[0] for keys in ("ctrl+a", "x", "ctrl+s")]
            problems = problems or not all(code in (400, 404, 409, 422, 500) for code in statuses)
            if MODE == "instrumented":
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    if any(target_hook_events(session_id, since).values()):
                        problems = True
                    time.sleep(0.2)
                assert wait_windows_trace(True)["backend"] == "ahk"
        after = target_inventory()
        assert all(before[name] & after[name] for name in TARGET_NAMES)
        target_lease(control)
        assert not problems, "missing target was not refused"
    elif PHASE == "target_retire":
        target_lease(control)
        for name in TARGET_NAMES:
            target_send(name, "alt+f4")
        deadline = time.monotonic() + 10
        while True:
            if not any(name in item["title"] for name in TARGET_NAMES for item in target_windows()):
                break
            assert time.monotonic() < deadline
            time.sleep(0.2)
        assert request(control + "/renew", TOKEN, {"lease_seconds": 2})[0] == 200
        time.sleep(2.5)
        status, state = request(control, TOKEN)
        assert status == 200 and state["control_mode"] == "USER"
        assert state["user_intent"] == "WAIT" and state["lease_expiry"] is None
elif PHASE == "journey":
    FILE.write_text("seed\n", encoding="utf-8")
    run("wine", "cmd", "/c", "echo", "winebot-candidate-engine")
    with open(os.devnull, "wb") as quiet:
        subprocess.Popen(
            ["wine", "notepad.exe", "Z:\\userdata\\winebot-candidate-probe.txt"],
            stdout=quiet, stderr=quiet,
        )
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        found = subprocess.run(
            ["xdotool", "search", "--onlyvisible", "--name", "winebot-candidate-probe"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3,
        )
        if found.returncode == 0:
            break
        time.sleep(0.25)
    assert found.returncode == 0, "native Notepad window unavailable"
    session_id = Path(Path("/tmp/winebot_current_session").read_text().strip()).name
    control = f"/sessions/{session_id}"
    assert request(control + "/control", TOKEN)[0] == 200
    status, challenge = request(control + "/control/challenge", TOKEN, {})
    assert status == 200
    assert request(control + "/control/grant", TOKEN, {
        "lease_seconds": 60, "user_ack": True, "challenge_token": challenge["token"],
    })[0] == 200
    for keys in ("ctrl+a", TEXT, "ctrl+s"):
        status, result = request("/input/key", TOKEN, {
            "keys": keys, "window_title": "winebot-candidate-probe.txt", "backend": "ahk",
        })
        assert status == 200 and result["backend"] == "ahk", "brokered keyboard delivery failed"
        time.sleep(0.2)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if saved_text() == TEXT:
            break
        time.sleep(0.2)
    assert saved_text() == TEXT, "GUI save did not exactly replace persistent user data"
    Path("/config/candidate-file-sha256").write_text(hashlib.sha256(FILE.read_bytes()).hexdigest())
    # Observe the independent Windows sampler, not the API's key_sent records.
    deadline = time.monotonic() + 5
    observed = set()
    while True:
        status, trace = request("/input/events?source=windows&limit=200", READONLY)
        assert status == 200 and isinstance(trace["events"], list)
        hooks = [event for event in trace["events"] if event.get("tool") == "ahk_hook"]
        if MODE == "runtime":
            assert not hooks, "runtime unexpectedly captured Windows input"
            break
        observed = {
            event.get("event") for event in hooks
            if "winebot-candidate-probe.txt" in event.get("window_title", "")
        }
        if {"keydown", "keyup"} <= observed or time.monotonic() >= deadline:
            break
        time.sleep(0.2)
    if MODE == "instrumented":
        assert {"keydown", "keyup"} <= observed, "independent Windows input sensor did not observe GUI input"
        assert wait_windows_trace(True)["backend"] == "ahk"
        status, stopped = request("/input/trace/windows/stop", TOKEN, {})
        assert status == 200 and stopped["status"] == "stopped"
        wait_windows_trace(False)
        status, started = request("/input/trace/windows/start", TOKEN, {"backend": "ahk"})
        assert status == 200 and started["status"] == "started"
        assert wait_windows_trace(True)["backend"] == "ahk"
    else:
        wait_windows_trace(False)
    print(f"WINE11_CANDIDATE_TRACE mode={MODE} result=pass", flush=True)
    assert request(control + "/user_intent", TOKEN, {"intent": "STOP_NOW"})[0] == 200
    assert request("/input/key", TOKEN, {"keys": "must-not-be-delivered"})[0] == 423
    screenshot = f"/artifacts/candidate-{MODE}.png"
    run("import", "-window", "root", screenshot)
    from PIL import Image
    with Image.open(screenshot) as screen:
        assert screen.format == "PNG" and screen.size == (1280, 720)
    # The screenshot contains only this freshly generated public fixture.
    Path("/config/candidate-replay.txt").write_text(TEXT)
    Path("/home/winebot/candidate-replay.txt").write_text(TEXT)
elif PHASE == "pressure":
    # Concurrent read/denial workload against the real post-STOP service.
    # These are bounded clients, not independently authenticated writers.
    def counters():
        result = {}
        for filename, keys in (
            ("memory.events", ("max", "oom", "oom_kill")),
            ("pids.events", ("max",)),
        ):
            values = dict(
                line.split() for line in
                (Path("/sys/fs/cgroup") / filename).read_text().splitlines()
            )
            for key in keys:
                result[(filename, key)] = int(values[key])
        return result

    before = counters()
    file_digest = hashlib.sha256(FILE.read_bytes()).hexdigest()
    assert file_digest == Path("/config/candidate-file-sha256").read_text()
    deadline = time.monotonic() + 90

    def client():
        for _ in range(40):
            assert time.monotonic() < deadline
            status, observed = request("/health/runtime", READONLY, timeout=3)
            assert status == 200 and observed["mode"] == MODE
            assert observed["source_revision"] == os.environ["WINEBOT_SOURCE_REVISION"]
            assert request("/input/key", READONLY, {
                "keys": "must-not-be-delivered",
            }, timeout=3)[0] == 403
            assert request("/input/key", TOKEN, {
                "keys": "must-not-be-delivered",
            }, timeout=3)[0] == 423
            time.sleep(0.5)
        return 120

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(client) for _ in range(4)]
        assert sum(future.result(timeout=100) for future in futures) == 480
    assert counters() == before, "resource limit events increased"
    assert hashlib.sha256(FILE.read_bytes()).hexdigest() == file_digest
    status, health = request("/health", TOKEN)
    assert status == 200 and health["status"] == "ok" and health["invariants_ok"]
    print(f"WINE11_CANDIDATE_PRESSURE mode={MODE} clients=4 requests=480 result=pass",
          flush=True)
elif PHASE == "replay":
    assert saved_text() == TEXT, "saved application data changed on recreation"
    assert hashlib.sha256(FILE.read_bytes()).hexdigest() == Path("/config/candidate-file-sha256").read_text()
    assert Path("/config/candidate-replay.txt").read_text() == TEXT
    assert Path("/home/winebot/candidate-replay.txt").read_text() == TEXT
    assert Path(f"/artifacts/candidate-{MODE}.png").is_file()

print(f"WINE11_CANDIDATE mode={MODE} phase={PHASE} result=pass")

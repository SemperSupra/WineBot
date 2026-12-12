"""Exercise the normal WineBot API from the guest's isolated loopback client."""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

TITLE = "winebot-candidate-probe.txt"
TEXT = "WineBot disposable Wine 11 qualification"
CLIENT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def stage(name):
    print(f"WB_SERVICE_API_STAGE {name}", flush=True)


def require(condition):
    if not condition:
        raise ValueError("synthetic service assertion failed")


def request(path, token, body=None):
    headers = {"X-API-Key": token} if token else {}
    if body is not None:
        headers["Content-Type"] = "application/json"
    query = urllib.request.Request(
        "http://127.0.0.1:8000" + path,
        data=None if body is None else json.dumps(body).encode(),
        headers=headers,
    )
    try:
        with CLIENT.open(query, timeout=30) as response:
            return response.status, json.loads(response.read(1048576))
    except urllib.error.HTTPError as error:
        return error.code, None


def expect(path, token, body=None):
    status, data = request(path, token, body)
    require(status == 200 and isinstance(data, dict))
    return data


def discovery(observer, source):
    info = expect("/health/runtime", observer)
    require(info["contract"] == "winebot.runtime/1" and info["mode"] == "instrumented")
    require(info["source_revision"] == source and info["release_channel"] == "candidate")


def saved_text(path):
    value = path.read_bytes()
    encoding = "utf-16" if value.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    return value.decode(encoding)


def wait_for(predicate, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.5)
    raise TimeoutError("synthetic service condition did not converge")


def journey(writer, observer, effect):
    stage("window")

    def find_title():
        windows = expect("/health/windows", observer)["windows"]
        titles = [window["title"] for window in windows if window["title"].startswith(TITLE)]
        require(len(titles) <= 1)
        return titles[0] if titles else None

    title = wait_for(find_title, 90)
    require(saved_text(effect) == "seed\n")
    stage("lease")
    sessions = expect("/sessions", writer)["sessions"]
    active = [session["session_id"] for session in sessions if session["active"] is True]
    require(len(active) == 1 and re.fullmatch(r"[a-zA-Z0-9._-]+", active[0]))
    control = f"/sessions/{active[0]}"
    token = expect(control + "/control/challenge", writer, {})["token"]
    expect(control + "/control/grant", writer, {
        "lease_seconds": 180, "user_ack": True, "challenge_token": token,
    })

    stage("keyboard")
    for keys in ("ctrl+a", TEXT, "ctrl+s"):
        result = expect("/input/key", writer, {"keys": keys, "window_title": title, "backend": "ahk"})
        require(result["backend"] == "ahk")
        time.sleep(0.2)
    stage("save")
    wait_for(lambda: saved_text(effect) == TEXT, 25)

    stage("trace")

    def captured_input():
        events = expect("/input/events?source=windows&limit=200", observer)["events"]
        kinds = {event.get("event") for event in events if event.get("tool") == "ahk_hook"
                 and TITLE in event.get("window_title", "")}
        return {"keydown", "keyup"} <= kinds

    wait_for(captured_input, 20)
    stage("stop")
    expect(control + "/user_intent", writer, {"intent": "STOP_NOW"})
    require(request("/input/key", writer, {"keys": "must-not-be-delivered"})[0] == 423)
    require(saved_text(effect) == TEXT)


def run(phase, source, effect):
    writer = os.environ.get("WB_WITNESS_TOKEN")
    observer = os.environ.get("WB_OBSERVER_TOKEN")
    if phase == "contract":
        stage("contract")
        discovery(observer, source)
        require(request("/health/runtime", None)[0] in (401, 403))
        require(request("/input/key", observer, {"keys": "must-not-be-delivered"})[0] == 403)
    elif phase == "journey":
        journey(writer, observer, effect)
    elif phase == "observe":
        stage("observe")
        require(writer is None)
        before = effect.read_bytes()
        for _ in range(30):
            discovery(observer, source)
            trace = expect("/input/trace/windows/status", observer)
            require(trace["running"] is True and trace["backend"] == "ahk")
            require(request("/input/key", observer, {"keys": "must-not-be-delivered"})[0] == 403)
            time.sleep(1)
        require(effect.read_bytes() == before and saved_text(effect) == TEXT)
    elif phase == "shutdown":
        stage("shutdown")
        result = expect("/lifecycle/shutdown?delay=1", writer, {})
        require(result.get("status") == "shutting_down")
    else:
        raise ValueError("unsupported probe phase")


if __name__ == "__main__":
    try:
        run(sys.argv[1], sys.argv[2], Path(sys.argv[3]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        print("WB_SERVICE_DIAGNOSTIC api_journey_failed", flush=True)
        sys.exit(1)

"""A public-safe CRE *interface* probe in a separate restricted OCI container.

This is not the private CRE runtime.  It deliberately exercises existing
WineBot sensors and the brokered actuator, rather than granting raw ptrace or
mounting the guest's prefix.  Only fixed synthetic fixture operations exist.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

MODE, PHASE = sys.argv[1:3]
SESSION = os.environ.get("CRE_FIXTURE_SESSION", "")
SOURCE = os.environ.get("CRE_FIXTURE_SOURCE", "")
TOKEN = os.environ.get("CRE_FIXTURE_TOKEN", "")
TEXT = "CRE WineBot source-exact actuator witness"
WINDOW = "cre-wine11-fixture.txt"
HOST = "http://winebot:8000"


def failed(kind, _value, _trace):
    # Never print raw exception text, headers, target output or credential.
    print(f"WINEBOT_CRE_BRIDGE mode={MODE} phase={PHASE} category={kind.__name__} result=fail", flush=True)


sys.excepthook = failed


def rpc(path, *, body=None, token=TOKEN):
    headers = {"X-API-Key": token} if token else {}
    payload = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        payload = json.dumps(body, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(HOST + path, data=payload, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=8) as response:
            return response.status, json.loads(response.read(262144))
    except urllib.error.HTTPError as error:
        return error.code, None


def assert_containment():
    assert os.getuid() == 1000
    assert Path("/proc/self/status").is_file()
    status = Path("/proc/self/status").read_text(encoding="ascii")
    assert "CapEff:\t0000000000000000" in status
    assert "CapBnd:\t0000000000000000" in status
    assert os.statvfs("/").f_flag & os.ST_RDONLY
    assert not Path("/var/run/docker.sock").exists()
    assert not Path("/wineprefix/system.reg").exists()
    assert not Path("/userdata/cre-wine11-fixture.txt").exists()
    assert "API_TOKEN" not in os.environ
    assert "API_READONLY_TOKEN" not in os.environ


def fixed_discovery():
    status, data = rpc("/health/runtime")
    assert status == 200 and data["contract"] == "winebot.runtime/1"
    assert data["mode"] == MODE and data["source_revision"] == SOURCE
    assert data["release_channel"] == "candidate"
    assert data["wininspect"]["installed"] is False
    assert data["wininspect"]["wire_compatible"] is False
    assert data["wininspect"]["event_delivery"] == "unverified"
    assert data["wininspect"]["state"] == ("not-installed" if MODE == "instrumented" else "disabled")
    if MODE == "runtime":
        assert data["sensors"]["input_trace"] == "disabled"
        assert data["sensors"]["recording"] == "disabled"
    assert rpc("/health/runtime", token="")[0] in (401, 403)
    status, capabilities = rpc("/observation/capabilities")
    if MODE == "runtime":
        assert status == 409
    else:
        assert status == 200 and capabilities["contract"] == "winebot.observation/1"
        assert capabilities["actuation_authority"] is False
        assert capabilities["event_delivery"] == "unverified"
        assert capabilities["provider"]["wire_compatible"] is False


def wait_trace(expected):
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        status, trace = rpc("/input/trace/windows/status")
        assert status == 200
        if trace["running"] is expected:
            return trace
        time.sleep(0.2)
    raise AssertionError("trace_state")


def run_actuator():
    assert rpc(f"/sessions/{SESSION}/control")[0] == 200
    code, challenge = rpc(f"/sessions/{SESSION}/control/challenge", body={})
    assert code == 200 and isinstance(challenge["token"], str)
    code, _ = rpc(f"/sessions/{SESSION}/control/grant", body={
        "lease_seconds": 60, "user_ack": True,
        "challenge_token": challenge["token"],
    })
    assert code == 200
    for key in ("ctrl+a", TEXT, "ctrl+s"):
        code, result = rpc("/input/key", body={
            "keys": key, "window_title": WINDOW, "backend": "ahk",
        })
        assert code == 200 and result["backend"] == "ahk"
        time.sleep(0.2)


def read_sensor():
    assert rpc("/input/key", body={"keys": "must-not-arrive"})[0] == 403
    assert rpc("/input/trace/windows/start", body={"backend": "ahk"})[0] == 403
    deadline = time.monotonic() + 8
    while True:
        code, events = rpc("/input/events?source=windows&limit=200")
        assert code == 200 and isinstance(events["events"], list)
        observed = {
            item.get("event") for item in events["events"]
            if item.get("tool") == "ahk_hook" and WINDOW in item.get("window_title", "")
        }
        if MODE == "runtime":
            assert not observed
            assert wait_trace(False)["running"] is False
            return
        if {"keydown", "keyup"} <= observed:
            assert wait_trace(True)["backend"] == "ahk"
            return
        assert time.monotonic() < deadline
        time.sleep(0.2)


def toggle_sensor():
    assert MODE == "instrumented"
    assert wait_trace(True)["running"] is True
    code, response = rpc("/input/trace/windows/stop", body={})
    assert code == 200 and response["status"] == "stopped"
    assert wait_trace(False)["running"] is False
    code, response = rpc("/input/trace/windows/start", body={"backend": "ahk"})
    assert code == 200 and response["status"] == "started"
    assert wait_trace(True)["backend"] == "ahk"


def stop_and_deny():
    code, _ = rpc(f"/sessions/{SESSION}/user_intent", body={"intent": "STOP_NOW"})
    assert code == 200
    assert rpc("/input/key", body={"keys": "must-not-arrive"})[0] == 423


assert MODE in ("runtime", "instrumented")
assert PHASE in ("actuate", "observe", "sensor", "stop")
assert len(SOURCE) == 40 and all(c in "0123456789abcdef" for c in SOURCE)
assert SESSION and len(SESSION) < 96 and all(c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for c in SESSION)
assert TOKEN and len(TOKEN) < 512
assert_containment()
fixed_discovery()
if PHASE == "actuate":
    run_actuator()
elif PHASE == "observe":
    read_sensor()
elif PHASE == "sensor":
    toggle_sensor()
else:
    stop_and_deny()
print(f"WINEBOT_CRE_BRIDGE mode={MODE} phase={PHASE} result=pass", flush=True)

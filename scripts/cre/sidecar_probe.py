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
OFF_TEXT = "CRE sensor disabled witness"
WINDOW = "cre-wine11-fixture.txt"
SECOND_WINDOW = "cre-wine11-sibling.txt"
SECOND_TEXT = "CRE second window selected"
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
    send_text(TEXT)


def send_text(text, window=WINDOW):
    for key in ("ctrl+a", text, "ctrl+s"):
        code, result = rpc("/input/key", body={
            "keys": key, "window_title": window, "backend": "ahk",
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


def fresh_window_events(since_ms, window=WINDOW):
    code, response = rpc(f"/input/events?source=windows&limit=200&since_epoch_ms={since_ms}")
    assert code == 200 and isinstance(response["events"], list)
    return {
        item["event"]
        for item in response["events"]
        if item.get("tool") == "ahk_hook"
        and window in item.get("window_title", "")
        and item.get("event") in {"keydown", "keyup"}
        and type(item.get("timestamp_epoch_ms")) is int
        and item["timestamp_epoch_ms"] >= since_ms
    }


def sensor_off():
    assert MODE == "instrumented"
    assert wait_trace(True)["running"] is True
    code, response = rpc("/input/trace/windows/stop", body={})
    assert code == 200 and response["status"] == "stopped"
    assert wait_trace(False)["running"] is False
    # Allow the terminating sampler to drain. The independent verifier checks
    # that the intervening real GUI save changed bytes, not just API status.
    time.sleep(0.5)
    since = time.time_ns() // 1_000_000
    send_text(OFF_TEXT)
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        assert not fresh_window_events(since), "disabled_sensor_emitted_fresh_key_event"
        time.sleep(0.2)
    assert wait_trace(False)["running"] is False


def sensor_on():
    assert MODE == "instrumented"
    assert wait_trace(False)["running"] is False
    code, response = rpc("/input/trace/windows/start", body={"backend": "ahk"})
    assert code == 200 and response["status"] == "started"
    assert wait_trace(True)["backend"] == "ahk"
    # A running PID is not enough: fresh, time-bounded events for this window
    # must be observed after a second real, independently verified GUI save.
    time.sleep(0.5)
    since = time.time_ns() // 1_000_000
    send_text(TEXT)
    deadline = time.monotonic() + 8
    while not {"keydown", "keyup"} <= fresh_window_events(since):
        assert time.monotonic() < deadline, "restored_sensor_missing_fresh_key_pair"
        time.sleep(0.2)


def inventory_pair():
    # X11 inventory is a distinct producer from the Windows AHK hook.
    code, response = rpc("/windows")
    assert code == 200 and isinstance(response["windows"], list)
    assert response["count"] == len(response["windows"])
    result = {}
    for title in (WINDOW, SECOND_WINDOW):
        ids = {
            item["id"]
            for item in response["windows"]
            if title in item.get("title", "")
            and isinstance(item.get("id"), str)
            and item["id"].isdigit()
        }
        assert ids, "fixture_x11_window_missing"
        result[title] = ids
    assert result[WINDOW].isdisjoint(result[SECOND_WINDOW]), "ambiguous_window_identity"
    return result


def lease_expire():
    control = f"/sessions/{SESSION}/control"
    code, state = rpc(control)
    assert code == 200 and state["control_mode"] == "AGENT"
    assert state["lease_expiry"] is not None and state["user_intent"] == "WAIT"
    assert rpc(control + "/renew", body={"lease_seconds": 2})[0] == 200
    code, state = rpc(control)
    assert code == 200 and state["control_mode"] == "AGENT"
    assert state["lease_expiry"] is not None
    if MODE == "instrumented":
        assert wait_trace(True)["backend"] == "ahk"
    # Wait past the renewed duration, without a synthetic clock or STOP.
    time.sleep(2.5)
    since = time.time_ns() // 1_000_000
    for key in ("ctrl+a", "CRE expired lease forbidden edit", "ctrl+s"):
        code, _ = rpc("/input/key", body={
            "keys": key, "window_title": WINDOW, "backend": "ahk",
        })
        assert code == 423, "expired_lease_input_admitted"
        time.sleep(0.2)
    assert rpc(control + "/renew", body={"lease_seconds": 60})[0] == 403
    code, state = rpc(control)
    assert code == 200 and state["session_id"] == SESSION
    assert state["user_intent"] == "WAIT", "expiry_conflated_with_stop"
    assert state["control_mode"] == "USER" and state["lease_expiry"] is None
    if MODE == "instrumented":
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            assert not fresh_window_events(since, WINDOW), "expired_lease_emitted_original_keys"
            assert not fresh_window_events(since, SECOND_WINDOW), "expired_lease_emitted_sibling_keys"
            time.sleep(0.2)
        assert wait_trace(True)["backend"] == "ahk"


def lease_regrant():
    control = f"/sessions/{SESSION}/control"
    code, state = rpc(control)
    assert code == 200 and state["control_mode"] == "USER"
    assert state["user_intent"] == "WAIT" and state["lease_expiry"] is None
    code, challenge = rpc(control + "/challenge", body={})
    assert code == 200 and isinstance(challenge["token"], str)
    assert rpc(control + "/grant", body={
        "lease_seconds": 60, "user_ack": True,
        "challenge_token": challenge["token"],
    })[0] == 200
    code, state = rpc(control)
    assert code == 200 and state["session_id"] == SESSION
    assert state["control_mode"] == "AGENT" and state["lease_expiry"] is not None


def target_pair():
    before = inventory_pair()
    if MODE == "instrumented":
        assert wait_trace(True)["backend"] == "ahk"
    time.sleep(0.5)
    since = time.time_ns() // 1_000_000
    send_text(SECOND_TEXT, window=SECOND_WINDOW)
    after = inventory_pair()
    for title in (WINDOW, SECOND_WINDOW):
        assert before[title] & after[title], "fixture_window_identity_changed"
    if MODE == "instrumented":
        deadline = time.monotonic() + 8
        while True:
            assert not fresh_window_events(since, WINDOW), "sibling_edit_reached_original"
            if {"keydown", "keyup"} <= fresh_window_events(since, SECOND_WINDOW):
                break
            assert time.monotonic() < deadline, "sibling_hook_missing_fresh_key_pair"
            time.sleep(0.2)
        assert wait_trace(True)["backend"] == "ahk"


def missing_target():
    # A valid lease is deliberately present: policy denial would not prove
    # fail-closed target resolution. The two live windows are positive controls.
    control = f"/sessions/{SESSION}/control"
    code, state = rpc(control)
    assert code == 200 and state["control_mode"] == "AGENT"
    assert state["user_intent"] == "WAIT" and state["lease_expiry"] is not None
    before = inventory_pair()
    absent = "CRE synthetic nonexistent window 84"
    code, listing = rpc("/windows")
    assert code == 200
    assert not any(absent in item.get("title", "") for item in listing["windows"])
    if MODE == "instrumented":
        assert wait_trace(True)["backend"] == "ahk"
    problems = False
    for backend in ("xdotool", "ahk"):
        time.sleep(0.5)
        since = time.time_ns() // 1_000_000
        # Fixed harmless synthetic edit/save; xdotool and AHK both accept x.
        # No request uses an actual valid target title or native handle.
        statuses = []
        for key in ("ctrl+a", "x", "ctrl+s"):
            code, _ = rpc("/input/key", body={
                "keys": key, "window_title": absent, "backend": backend,
            })
            statuses.append(code)
        refused = all(code in (400, 404, 409, 422, 500) for code in statuses)
        outcome = "pass" if refused else "fail"
        print(f"WINEBOT_CRE_BRIDGE mode={MODE} check=missing_{backend}_refusal result={outcome}", flush=True)
        problems = problems or not refused
        if MODE == "instrumented":
            fresh = False
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                fresh = fresh or bool(fresh_window_events(since, WINDOW) | fresh_window_events(since, SECOND_WINDOW))
                time.sleep(0.2)
            assert wait_trace(True)["backend"] == "ahk"
            outcome = "fail" if fresh else "pass"
            print(f"WINEBOT_CRE_BRIDGE mode={MODE} check=missing_{backend}_hook_absence result={outcome}", flush=True)
            problems = problems or fresh
    after = inventory_pair()
    assert all(before[title] & after[title] for title in (WINDOW, SECOND_WINDOW))
    code, state = rpc(control)
    assert code == 200 and state["control_mode"] == "AGENT"
    assert state["lease_expiry"] is not None and state["user_intent"] == "WAIT"
    assert not problems, "unresolved_target_refusal_or_sensor_failure"


def stop_and_deny():
    control = f"/sessions/{SESSION}/control"
    code, _ = rpc(f"/sessions/{SESSION}/user_intent", body={"intent": "STOP_NOW"})
    assert code == 200
    if MODE == "instrumented":
        # An absent hook event is meaningful only if the known active sensor
        # remains running. The preceding sensor-on phase proves fresh delivery.
        assert wait_trace(True)["backend"] == "ahk"
    time.sleep(0.5)
    since = time.time_ns() // 1_000_000
    # The synthetic operator has a writer credential but STOP must prohibit
    # renewing and even a fresh valid acknowledged grant.
    assert rpc(control + "/renew", body={"lease_seconds": 60})[0] == 403
    code, challenge = rpc(control + "/challenge", body={})
    assert code == 200 and isinstance(challenge["token"], str)
    code, _ = rpc(control + "/grant", body={
        "lease_seconds": 60, "user_ack": True,
        "challenge_token": challenge["token"],
    })
    assert code == 403
    # Attempt a whole edit/save against the same positively qualified target,
    # rather than an untargeted single key that might not change saved data.
    for key in ("ctrl+a", "CRE STOP forbidden edit", "ctrl+s"):
        code, _ = rpc("/input/key", body={
            "keys": key, "window_title": WINDOW, "backend": "ahk",
        })
        assert code == 423
    code, state = rpc(control)
    assert code == 200 and state["session_id"] == SESSION
    assert state["user_intent"] == "STOP_NOW"
    assert state["control_mode"] == "USER" and state["lease_expiry"] is None
    if MODE == "instrumented":
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            assert not fresh_window_events(since), "denied_edit_emitted_fresh_key_event"
            time.sleep(0.2)
        assert wait_trace(True)["backend"] == "ahk"


assert MODE in ("runtime", "instrumented")
assert PHASE in ("actuate", "observe", "inventory", "sensor-off", "sensor-on", "lease-expire", "lease-regrant", "target-pair", "missing-target", "stop")
assert len(SOURCE) == 40 and all(c in "0123456789abcdef" for c in SOURCE)
assert SESSION and len(SESSION) < 96 and all(c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for c in SESSION)
assert TOKEN and len(TOKEN) < 512
assert_containment()
fixed_discovery()
if PHASE == "actuate":
    run_actuator()
elif PHASE == "observe":
    read_sensor()
elif PHASE == "inventory":
    inventory_pair()
elif PHASE == "lease-expire":
    lease_expire()
elif PHASE == "lease-regrant":
    lease_regrant()
elif PHASE == "target-pair":
    target_pair()
elif PHASE == "missing-target":
    missing_target()
elif PHASE == "sensor-off":
    sensor_off()
elif PHASE == "sensor-on":
    sensor_on()
else:
    stop_and_deny()
print(f"WINEBOT_CRE_BRIDGE mode={MODE} phase={PHASE} result=pass", flush=True)

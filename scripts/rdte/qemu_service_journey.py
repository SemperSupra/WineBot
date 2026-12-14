"""Exercise the normal WineBot API from the guest's isolated loopback client."""

import http.client
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
from contextlib import suppress
from pathlib import Path

if __package__:
    from .qemu_service_sampler_witness import ObservationDeadline, SamplerWitnessError, witness
    from .qemu_service_trace_witness import producer_screen, trace_evidence, trace_screen
else:
    from qemu_service_sampler_witness import ObservationDeadline, SamplerWitnessError, witness
    from qemu_service_trace_witness import producer_screen, trace_evidence, trace_screen

TITLE = "winebot-candidate-probe.txt"
TEXT = "WineBot disposable Wine 11 qualification"
API_PORT = 8000
MAX_REPLY_BYTES = 1048576
VERIFY_EDITOR = rf"""#ErrorStdOut
#NoEnv
#NoTrayIcon
SetTitleMatchMode, 1
selector := "{TITLE} ahk_class Notepad"
WinWait, %selector%,, 18
if (ErrorLevel)
    ExitApp, 42
WinGet, matches, List, {TITLE}
if (matches != 1)
    ExitApp, 43
window := matches1
WinGet, editor_pid, PID, ahk_id %window%
WinGet, image_name, ProcessName, ahk_id %window%
WinGetClass, window_class, ahk_id %window%
if (!editor_pid || image_name != "notepad.exe" || window_class != "Notepad")
    ExitApp, 44
WinGetTitle, title, ahk_id %window%
if (title != "{TITLE}" && title != "{TITLE} - Notepad")
    ExitApp, 45
FileAppend, % title . "`n", *
ExitApp, 0
"""
EDITOR_FAILURES = {
    42: "editor_window_timeout",
    43: "editor_title_ambiguous",
    44: "editor_identity_mismatch",
    45: "editor_title_unexpected",
}
EDITOR_HTTP_FAILURES = {
    400: "editor_api_request_rejected",
    401: "editor_api_auth_rejected",
    403: "editor_api_auth_rejected",
    404: "editor_api_route_unavailable",
    405: "editor_api_route_unavailable",
    409: "editor_api_preflight_failed",
    413: "editor_api_request_rejected",
    415: "editor_api_request_rejected",
    422: "editor_api_request_rejected",
    423: "editor_api_policy_denied",
    429: "editor_api_unavailable",
    503: "editor_api_unavailable",
}


def stage(name):
    print(f"WB_SERVICE_API_STAGE {name}", flush=True)


def require(condition):
    if not condition:
        raise ValueError("synthetic service assertion failed")


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise ObservationDeadline("synthetic API response deadline")
    return left


def _interrupt_socket(transport):
    with suppress(OSError):
        transport.shutdown(socket.SHUT_RDWR)


def keyboard_error_projection(payload):
    """Recognize only the pinned API's exact target refusal, never arbitrary stderr."""
    try:
        result = json.loads(payload)
    except (ValueError, UnicodeError, RecursionError):
        return None
    if (isinstance(result, dict)
            and result == {"detail": "Key injection failed: ahk_target_unresolved_or_inactive"}):
        return "keyboard_target_unresolved_or_inactive"
    return None


def request(path, token, body=None, *, timeout=30, deadline=None):
    """Make one fixed-loopback request within the shorter of the two budgets."""
    require(path.startswith("/") and not path.startswith("//"))
    request_deadline = time.monotonic() + timeout
    if deadline is not None:
        request_deadline = min(request_deadline, deadline)
    headers = {"X-API-Key": token} if token else {}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    connection = http.client.HTTPConnection("127.0.0.1", API_PORT, timeout=_remaining(request_deadline))
    timer = None
    try:
        connection.connect()
        # A socket timeout resets on progress. Keep an independent absolute
        # cutoff for send, headers, and body, including a peer that trickles.
        watchdog = threading.Timer(_remaining(request_deadline), _interrupt_socket, (connection.sock,))
        watchdog.daemon = True
        watchdog.start()
        timer = watchdog
        connection.request("GET" if body is None else "POST", path, body=data, headers=headers)
        with connection.getresponse() as response:
            status = response.status
            result = None
            if 200 <= status < 300:
                payload = response.read(MAX_REPLY_BYTES + 1)
                _remaining(request_deadline)
                require(len(payload) <= MAX_REPLY_BYTES and response.length in (None, 0))
                result = json.loads(payload)
            elif status == 500 and path == "/input/key" and body is not None:
                # The pinned API exposes an exact safe target-refusal detail.
                # All other bodies remain unclassified; do not emit any bytes.
                payload = response.read(4097)
                _remaining(request_deadline)
                if len(payload) <= 4096 and response.length in (None, 0):
                    result = keyboard_error_projection(payload)
    except (OSError, http.client.HTTPException, ValueError) as error:
        if isinstance(error, TimeoutError) or time.monotonic() >= request_deadline:
            raise ObservationDeadline("synthetic API response deadline") from None
        raise
    finally:
        if timer is not None:
            timer.cancel()
        connection.close()
        if timer is not None:
            timer.join()
    _remaining(request_deadline)
    return status, result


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


class ConditionDeadline(TimeoutError):
    """The observation window elapsed without the required evidence."""


def wait_for(predicate, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = predicate(deadline)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ObservationDeadline("synthetic service observation deadline")
        if result:
            return result
        time.sleep(min(0.5, remaining))
    raise ConditionDeadline("synthetic service condition did not converge")


def editor_failure(status, receipt):
    if status != 200:
        default = "editor_api_server_error" if 500 <= status < 600 else "editor_api_unexpected_status"
        return EDITOR_HTTP_FAILURES.get(status, default)
    if not isinstance(receipt, dict) or receipt.get("status") != "failed":
        return "editor_receipt_malformed"
    code = receipt.get("exit_code")
    if type(code) is int and code != 0:
        default = "editor_process_signaled" if code < 0 else "editor_process_nonzero"
        return EDITOR_FAILURES.get(code, default)
    # These are fixed safe_command messages from the pinned candidate. Never
    # echo process output, error bodies or arbitrary response values.
    if receipt.get("stderr") == "timeout":
        return "editor_process_timeout"
    if receipt.get("stderr") == "command not found":
        return "editor_process_unavailable"
    return "editor_process_failure_unknown"


def verify_editor_window(writer):
    stage("window")
    time.sleep(0.2)
    try:
        status, receipt = request("/run/ahk", writer, {"script": VERIFY_EDITOR}, timeout=40)
    except (OSError, http.client.HTTPException, ValueError) as error:
        cause = error.reason if isinstance(error, urllib.error.URLError) else error
        if isinstance(cause, TimeoutError):
            reason = "editor_client_timeout"
        elif isinstance(error, ValueError):
            reason = "editor_receipt_malformed"
        else:
            reason = "editor_client_transport_failed"
        print(f"WB_SERVICE_DIAGNOSTIC {reason}", flush=True)
        raise ValueError("synthetic editor window response unavailable") from error
    if status != 200 or not isinstance(receipt, dict) or receipt.get("status") != "ok":
        print(f"WB_SERVICE_DIAGNOSTIC {editor_failure(status, receipt)}", flush=True)
        raise ValueError("synthetic editor window verification did not complete")
    title = receipt.get("stdout")
    if not isinstance(title, str) or title.strip() not in (TITLE, f"{TITLE} - Notepad"):
        print("WB_SERVICE_DIAGNOSTIC editor_title_unexpected", flush=True)
        raise ValueError("synthetic editor title is outside the expected forms")
    stage("window_verified")
    return title.strip()


def send_key(writer, title, keys):
    try:
        status, result = request("/input/key", writer, {"keys": keys, "window_title": title, "backend": "ahk"})
    except ObservationDeadline:
        print("WB_SERVICE_DIAGNOSTIC keyboard_deadline", flush=True)
        raise
    except (OSError, http.client.HTTPException):
        print("WB_SERVICE_DIAGNOSTIC keyboard_transport_failed", flush=True)
        raise
    except (ValueError, TypeError):
        print("WB_SERVICE_DIAGNOSTIC keyboard_response_invalid", flush=True)
        raise
    if status != 200:
        reason = ("keyboard_policy_denied" if status == 423
                  else "keyboard_auth_denied" if status in (401, 403)
                  else "keyboard_target_unresolved_or_inactive"
                  if status == 500 and result == "keyboard_target_unresolved_or_inactive"
                  else "keyboard_server_error" if 500 <= status < 600
                  else "keyboard_http_other")
        print("WB_SERVICE_DIAGNOSTIC " + reason, flush=True)
        raise ValueError("synthetic keyboard request refused")
    trace_id = result.get("trace_id") if isinstance(result, dict) else None
    if not (isinstance(result, dict) and result.get("status") == "sent" and result.get("keys") == keys
            and result.get("backend") == "ahk" and isinstance(trace_id, str)
            and re.fullmatch(r"[0-9a-f]{32}", trace_id)):
        print("WB_SERVICE_DIAGNOSTIC keyboard_receipt_invalid", flush=True)
        raise ValueError("synthetic keyboard receipt invalid")
    time.sleep(0.2)
    return trace_id


def windows_events(observer, session, start_ms, *, deadline):
    path = f"/input/events?source=windows&limit=200&session_id={session}&since_epoch_ms={start_ms}"
    status, data = request(path, observer, timeout=5, deadline=deadline)
    require(status == 200 and isinstance(data, dict) and isinstance(data.get("events"), list))
    return data["events"]


def wait_for_sampled_input(observer, session, title, start_ms, receipts, vks, *, seconds=20, scope="initial"):
    require(scope in ("initial", "restart1", "restart2", "restart3"))
    latest = None
    latest_options = None
    latest_events = None

    def captured_input(deadline):
        nonlocal latest, latest_options, latest_events
        events = windows_events(observer, session, start_ms, deadline=deadline)
        # The guest wall-clock and Wine FILETIME share an epoch. Require the
        # sampled timestamps and session fields to agree with the new input.
        options = dict(session=session, title=title, start_ms=start_ms,
                       end_ms=time.time_ns() // 1_000_000,
                       expected_keys=receipts, expected_vks=vks)
        latest_options = options
        latest_events = events
        latest = trace_screen(events, **options)
        return trace_evidence(events, **options)

    result = "unavailable"
    try:
        wait_for(captured_input, seconds)
    except ConditionDeadline:
        result = "missed"
        raise
    else:
        result = "observed"
    finally:
        if latest is None or result == "unavailable":
            print(f"WB_TRACE_SCREEN scope={scope} result=unavailable", flush=True)
        else:
            count, received, types, pairs = latest
            print(f"WB_TRACE_SCREEN scope={scope} result={result} response_events={count} "
                  f"receipts={received} vk_types={types} pairs={pairs}", flush=True)

        # Separate direct read of the same upstream producer journal. This
        # can distinguish API tail loss from absent journal evidence, but
        # does not prove native delivery or exact simultaneous snapshots.
        root = os.environ.get("WB_WITNESS_ARTIFACT_ROOT")
        if root:
            direct = (producer_screen(root, response_events=latest_events, **latest_options)
                      if latest_options and latest_events is not None else None)
            if direct is None:
                print(f"WB_TRACE_FILE scope={scope} result=unavailable", flush=True)
            else:
                count, received, types, pairs, window, api, matched = direct
                print(f"WB_TRACE_FILE scope={scope} result=read file_events={count} "
                      f"receipts={received} vk_types={types} pairs={pairs} "
                      f"window_events={window} api_events={api} matched_events={matched}", flush=True)


def wait_for_sampler_ready(observer, session, restart_ms):
    def captured_pointer(deadline):
        events = windows_events(observer, session, restart_ms, deadline=deadline)
        end_ms = time.time_ns() // 1_000_000
        # AHK's first timer callback samples the initial pointer position.
        return any(isinstance(event, dict) and event.get("session_id") == session
                   and event.get("source") == "windows" and event.get("origin") == "unknown"
                   and event.get("tool") == "ahk_hook" and event.get("event") == "mouse_move"
                   and type(event.get("timestamp_epoch_ms")) is int
                   and restart_ms <= event["timestamp_epoch_ms"] <= end_ms for event in events)

    wait_for(captured_pointer, 12)


def verify_sampler_restart(writer, observer, session, title, effect, previous_start_ms, receipts):
    require(writer and observer and writer != observer)
    stage("sampler_lifecycle")
    saved = effect.read_bytes()

    def call(role, method, path, body, *, deadline=None):
        require(role in ("writer", "observer") and method == ("GET" if body is None else "POST"))
        return request(path, writer if role == "writer" else observer, body,
                       timeout=5 if method == "GET" else 30, deadline=deadline)

    try:
        restart_ms = witness(call, session, sleep=time.sleep)
    except SamplerWitnessError as error:
        print(f"WB_SERVICE_DIAGNOSTIC {error}", flush=True)
        raise
    stage("sampler_lifecycle_verified")
    require(restart_ms > previous_start_ms and effect.read_bytes() == saved)
    wait_for_sampler_ready(observer, session, restart_ms)
    stage("sampler_ready")

    stage("sampler_event")
    previous_end_ms = restart_ms
    used_trace_ids = set(receipts)
    # The AHK timer samples 255 keys. Under TCG a short S stroke can fall
    # between samples, so use separate windows for up to three identical saves.
    for attempt in range(1, 4):
        time.sleep(0.2)
        start_ms = time.time_ns() // 1_000_000
        require(start_ms > previous_end_ms)
        trace_id = send_key(writer, title, "ctrl+s")
        if trace_id in used_trace_ids:
            print("WB_SERVICE_DIAGNOSTIC keyboard_trace_reused", flush=True)
            raise ValueError("synthetic keyboard trace reused")
        used_trace_ids.add(trace_id)
        try:
            wait_for_sampled_input(observer, session, title, start_ms, {trace_id: "ctrl+s"}, {"vk53"},
                                   seconds=6, scope=f"restart{attempt}")
        except ConditionDeadline:
            previous_end_ms = time.time_ns() // 1_000_000
            captured = False
        else:
            captured = True
        if effect.read_bytes() != saved:
            print("WB_SERVICE_DIAGNOSTIC sampler_event_bytes_changed", flush=True)
            raise ValueError("synthetic saved bytes changed")
        if captured:
            stage("sampler_event_verified")
            return
    print("WB_SERVICE_DIAGNOSTIC sampler_event_attempts_exhausted", flush=True)
    raise ConditionDeadline("synthetic sampler event was not observed")


def journey(writer, observer, effect):
    require(saved_text(effect) == "seed\n")
    stage("lease")
    sessions = expect("/sessions", writer)["sessions"]
    active = [session["session_id"] for session in sessions if session["active"] is True]
    require(len(active) == 1 and isinstance(active[0], str)
            and re.fullmatch(r"[a-zA-Z0-9._-]{1,128}", active[0])
            and active[0] != "." and ".." not in active[0])
    session = active[0]
    control = f"/sessions/{session}"
    token = expect(control + "/control/challenge", writer, {})["token"]
    time.sleep(0.2)
    expect(control + "/control/grant", writer, {
        "lease_seconds": 180, "user_ack": True, "challenge_token": token,
    })

    title = verify_editor_window(writer)

    stage("keyboard")
    time.sleep(0.2)
    start_ms = time.time_ns() // 1_000_000
    receipts = {}
    for keys in ("ctrl+a", TEXT, "ctrl+s"):
        trace_id = send_key(writer, title, keys)
        if trace_id in receipts:
            print("WB_SERVICE_DIAGNOSTIC keyboard_trace_reused", flush=True)
            raise ValueError("synthetic keyboard trace reused")
        receipts[trace_id] = keys
    stage("save")
    wait_for(lambda _deadline: saved_text(effect) == TEXT, 25)

    stage("trace")
    wait_for_sampled_input(observer, session, title, start_ms, receipts, {"vk41", "vk53"})
    verify_sampler_restart(writer, observer, session, title, effect, start_ms, receipts)
    stage("stop")
    expect(control + "/user_intent", writer, {"intent": "STOP_NOW"})
    require(request("/input/key", writer, {"keys": "must-not-be-delivered"})[0] == 423)
    require(saved_text(effect) == TEXT)


def observe(writer, observer, source, effect):
    """Bounded same-session/PID read-only liveness, not loss or causal evidence."""
    stage("observe")
    require(writer is None and isinstance(observer, str) and bool(observer))
    before = effect.read_bytes()
    require(saved_text(effect) == TEXT)
    route = "/input/trace/windows/status"
    initial = expect(route, observer)
    directory = initial.get("session_dir")
    require(isinstance(directory, str))
    match = re.fullmatch(r"/artifacts/sessions/([A-Za-z0-9._-]{1,128})", directory)
    require(match is not None and match[1] != "." and ".." not in match[1])
    session = match[1]
    pid = initial.get("pid")
    require(type(pid) is int and 1 < pid < 2**31)

    def verify(trace):
        require(trace.get("session_dir") == directory and trace.get("running") is True
                and trace.get("state") == "running" and trace.get("backend") == "ahk"
                and type(trace.get("pid")) is int and trace["pid"] == pid)

    verify(initial)
    started = time.monotonic()
    for index in range(25):
        if index:
            time.sleep(5)
        discovery(observer, source)
        verify(expect(route, observer))
        verify(expect(f"{route}?session_id={session}", observer))
        require(request("/input/key", observer, {"keys": "must-not-be-delivered"})[0] == 403)
        require(effect.read_bytes() == before)
    require(time.monotonic() - started >= 120 and saved_text(effect) == TEXT)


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
        window = os.environ.get("WB_OBSERVER_PHASE")
        require(window in ("on1", "on2"))
        started = time.monotonic_ns()
        cpu_started = time.process_time_ns()
        observe(writer, observer, source, effect)
        cpu_us = (time.process_time_ns() - cpu_started) // 1000
        elapsed_ms = (time.monotonic_ns() - started) // 1_000_000
        require(120_000 <= elapsed_ms <= 300_000 and 0 <= cpu_us <= (elapsed_ms + 1) * 1000)
        print(f"WB_OBSERVER_CLIENT phase={window} elapsed_ms={elapsed_ms} cpu_us={cpu_us}", flush=True)
    elif phase == "shutdown":
        stage("shutdown")
        try:
            status, result = request("/lifecycle/shutdown?delay=1", writer, {})
        except (OSError, http.client.HTTPException, ValueError):
            print("WB_RETIREMENT_DIAG request_transport_error", flush=True)
            raise
        if status != 200:
            reason = ("request_auth_denied" if status in (401, 403)
                      else "request_policy_denied" if status == 423
                      else "request_http_other")
            print("WB_RETIREMENT_DIAG " + reason, flush=True)
        elif not isinstance(result, dict) or result.get("status") != "shutting_down":
            print("WB_RETIREMENT_DIAG request_receipt_invalid", flush=True)
        else:
            print("WB_RETIREMENT_DIAG request_accepted", flush=True)
        require(status == 200 and isinstance(result, dict) and result.get("status") == "shutting_down")
    else:
        raise ValueError("unsupported probe phase")


if __name__ == "__main__":
    try:
        run(sys.argv[1], sys.argv[2], Path(sys.argv[3]))
    except ObservationDeadline:
        print("WB_SERVICE_DIAGNOSTIC observation_deadline", flush=True)
        sys.exit(1)
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError):
        print("WB_SERVICE_DIAGNOSTIC api_journey_failed", flush=True)
        sys.exit(1)

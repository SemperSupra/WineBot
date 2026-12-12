"""Fail-closed oracle for the Wine 11 Windows sampler lifecycle.

The caller supplies authenticated requests scoped to the same isolated session
and independently checks sampler events and GUI effects.
"""

import re
import time

TRACE = "/input/trace/windows"


class SamplerWitnessError(ValueError):
    """Fixed safe failure, with no guest logs, paths, or credentials."""


class ObservationDeadline(TimeoutError):
    """A request or observation returned outside its admitted wall-clock budget."""


def _same_session(obj, session):
    return isinstance(obj, dict) and obj.get("session_dir") == f"/artifacts/sessions/{session}"


def _status(call, session, *, deadline=None):
    status, obj = call("observer", "GET", f"{TRACE}/status?session_id={session}", None, deadline=deadline)
    if status != 200 or not _same_session(obj, session):
        raise SamplerWitnessError("sampler_status_unavailable")
    return obj


def _pid(obj):
    pid = obj.get("pid")
    return pid if type(pid) is int and 1 < pid < 2**31 else None


def _running(obj, pid):
    return (obj.get("running") is True and obj.get("state") == "running"
            and obj.get("backend") == "ahk" and _pid(obj) == pid)


def _stopped(obj, pid):
    # The API's stop response may precede actual process exit. Do not trust the
    # state file alone. The readback must retain the tracked PID and mark it dead.
    return (obj.get("running") is False and obj.get("state") == "stopped"
            and obj.get("backend") == "ahk" and _pid(obj) == pid)


def _poll(call, session, predicate, *, attempts, sleep):
    deadline = time.monotonic() + 12
    for index in range(attempts):
        if time.monotonic() >= deadline:
            break
        matched = predicate(_status(call, session, deadline=deadline))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ObservationDeadline("sampler transition observation deadline")
        if matched:
            return
        if index < attempts - 1:
            sleep(min(0.25, remaining))
    raise SamplerWitnessError("sampler_transition_unverified")


def witness(call, session, *, attempts=32, sleep=time.sleep):
    """Verify same-session AHK sampler running -> exited -> fresh running.

    `call(role, method, path, body, *, deadline=None)` returns an (HTTP status, JSON object).
    The writer must already hold authorized control. Verify both observer
    refusals and issue one authorized stop and restart with bounded polling.
    Return the guest epoch milliseconds immediately before the restart request.
    """
    if (not isinstance(session, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", session)
            or session == "." or ".." in session):
        raise SamplerWitnessError("sampler_session_invalid")
    if type(attempts) is not int or not 1 <= attempts <= 50:
        raise SamplerWitnessError("sampler_poll_budget_invalid")
    before = _status(call, session)
    original_pid = _pid(before)
    if original_pid is None or not _running(before, original_pid):
        raise SamplerWitnessError("sampler_initial_state_invalid")

    stop_body = {"session_id": session}
    code, _ = call("observer", "POST", f"{TRACE}/stop", stop_body)
    if code != 403 or not _running(_status(call, session), original_pid):
        raise SamplerWitnessError("sampler_observer_stop_unprotected")
    sleep(0.2)
    stopped_code, stopped = call("writer", "POST", f"{TRACE}/stop", stop_body)
    if (stopped_code != 200 or not _same_session(stopped, session)
            or stopped.get("status") != "stopped"):
        raise SamplerWitnessError("sampler_stop_refused")
    _poll(call, session, lambda status: _stopped(status, original_pid), attempts=attempts, sleep=sleep)

    sleep(0.2)
    start_body = {"session_id": session, "backend": "ahk"}
    code, _ = call("observer", "POST", f"{TRACE}/start", start_body)
    if code != 403 or not _stopped(_status(call, session), original_pid):
        raise SamplerWitnessError("sampler_observer_start_unprotected")
    sleep(0.2)
    restart_ms = time.time_ns() // 1_000_000
    started_code, started = call("writer", "POST", f"{TRACE}/start", start_body)
    new_pid = _pid(started) if isinstance(started, dict) else None
    if (started_code != 200 or not _same_session(started, session)
            or started.get("status") != "started" or started.get("backend") != "ahk"
            or new_pid is None or new_pid == original_pid):
        raise SamplerWitnessError("sampler_restart_refused")
    _poll(call, session, lambda status: _running(status, new_pid),
          attempts=attempts, sleep=sleep)
    return restart_ms

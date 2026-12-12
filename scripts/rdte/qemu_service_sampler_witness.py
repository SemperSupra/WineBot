"""Fail-closed, source-only oracle for the Wine 11 Windows sampler lifecycle.

This is a control-plane transition oracle, NOT an input-delivery, CRE, or
losslessness oracle. The caller supplies authenticated requests scoped to the
same isolated session and independently checks GUI/file effects.
"""

import re
import time
from urllib.parse import quote
from pathlib import PurePosixPath


class SamplerWitnessError(ValueError):
    """Fixed safe failure, with no guest logs, paths, or credentials."""


def _same_session(obj, session):
    directory = obj.get("session_dir") if isinstance(obj, dict) else None
    if not isinstance(directory, str) or not directory.startswith("/"):
        return False
    parts = PurePosixPath(directory).parts
    return ".." not in directory.split("/") and parts[-1] == session


def _status(call, session):
    status, obj = call("observer", "GET", "/input/trace/windows/status?session_id=" + quote(session, safe=""), None)
    if status != 200 or not isinstance(obj, dict) or not _same_session(obj, session):
        raise SamplerWitnessError("sampler_status_unavailable")
    return obj


def _pid(obj):
    pid = obj.get("pid")
    return pid if type(pid) is int and 1 < pid < 2**31 else None


def _running(obj, pid):
    return (obj.get("running") is True and obj.get("state") == "running"
            and obj.get("backend") == "ahk" and _pid(obj) == pid)


def _stopped(obj):
    # The API's stop response may precede actual process exit. Do not trust the
    # state file alone: require independent live-PID observation to be false.
    return obj.get("running") is False and obj.get("state") == "stopped"


def _poll(call, session, predicate, *, attempts, sleep):
    if type(attempts) is not int or not 1 <= attempts <= 50:
        raise SamplerWitnessError("sampler_poll_budget_invalid")
    for index in range(attempts):
        status = _status(call, session)
        if predicate(status):
            return status
        if index < attempts - 1:
            sleep(0.1)
    raise SamplerWitnessError("sampler_transition_unverified")


def witness(call, session, *, attempts=20, sleep=time.sleep):
    """Verify same-session AHK sampler running -> exited -> fresh running.

    `call(role, method, path, body)` returns an (HTTP status, JSON object).
    The writer must already hold authorized control. One nonrepeated stop and
    one nonrepeated start; bounded observer-only polling between mutations.
    """
    if not isinstance(session, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", session):
        raise SamplerWitnessError("sampler_session_invalid")
    if type(attempts) is not int or not 1 <= attempts <= 50:
        raise SamplerWitnessError("sampler_poll_budget_invalid")
    before = _status(call, session)
    original_pid = _pid(before)
    if original_pid is None or not _running(before, original_pid):
        raise SamplerWitnessError("sampler_initial_state_invalid")

    stopped_code, stopped = call("writer", "POST", "/input/trace/windows/stop", {"session_id": session})
    if (stopped_code != 200 or not _same_session(stopped, session)
            or stopped.get("status") != "stopped"):
        raise SamplerWitnessError("sampler_stop_refused")
    _poll(call, session, _stopped, attempts=attempts, sleep=sleep)

    started_code, started = call("writer", "POST", "/input/trace/windows/start",
                                 {"session_id": session, "backend": "ahk"})
    new_pid = _pid(started) if isinstance(started, dict) else None
    if (started_code != 200 or not _same_session(started, session)
            or started.get("status") != "started" or started.get("backend") != "ahk"
            or new_pid is None or new_pid == original_pid):
        raise SamplerWitnessError("sampler_restart_refused")
    _poll(call, session, lambda status: _running(status, new_pid),
          attempts=attempts, sleep=sleep)
    # Fixed-only marker; no PID, title, raw key, path or secret is exported.
    return "sampler_lifecycle_verified"

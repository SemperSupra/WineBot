"""Authenticated, session-bound read-only projection of WinInspect events.

No HTTP ingestion or actuator is added. Opaque cursors are bound to the current
WineBot session and this API process, so handover/restart requires reopening.
The credential is an API role, not OS isolation from a same-UID Wine guest.
"""

import base64
import hmac
import json
import os
import secrets
import stat
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query

from api.core import runtime_modes, wininspect
from api.core.broker import broker
from api.utils import files
from api.utils.config import config
from api.utils.files import read_session_dir, read_session_state, session_transaction_fence
from api.utils.session_transaction import pending

router = APIRouter(prefix="/observation", tags=["observation"])
CONTRACT = "winebot.observation/1"
_CURSOR_KEY = secrets.token_bytes(32)


def _admit(api_key: str | None = Header(default=None, alias="X-API-Key")) -> None:
    tokens = [(os.getenv("API_TOKEN") or config.API_TOKEN or "").strip(),
              (os.getenv("API_READONLY_TOKEN") or "").strip()]
    provided = (api_key or "").strip().encode("utf-8")
    if not any(token and hmac.compare_digest(provided, token.encode("utf-8")) for token in tokens):
        raise HTTPException(status_code=401, detail="Observation requires a configured API token")
    if not runtime_modes.instrumented():
        raise HTTPException(status_code=409, detail="Observation requires instrumented mode")


router.dependencies.append(Depends(_admit))


def _session() -> tuple[str, str]:
    """Capture a process-scoped live observation receipt, not durable authority."""
    try:
        with session_transaction_fence() as acquired:
            if not acquired:
                raise HTTPException(status_code=409, detail="Session transaction busy; reopen observation")
            pointer = Path(files.SESSION_FILE)
            before = pointer.lstat()
            directory = read_session_dir()
            if not directory or not stat.S_ISREG(before.st_mode):
                raise ValueError("Invalid pointer")
            target = Path(directory).resolve(strict=True)
            identity = target.stat()
            if not stat.S_ISDIR(identity.st_mode) or pending(target):
                raise ValueError("Session not ready")
            if read_session_state(str(target)) != "active":
                raise ValueError("Session not active")
            session = target.name
            receipt = broker.admit_observer(session)
            after = pointer.lstat()
            pointer_id = (before.st_dev, before.st_ino, before.st_ctime_ns)
            if receipt is None or pointer_id != (after.st_dev, after.st_ino, after.st_ctime_ns):
                raise ValueError("Session changed")
            # Scope to both the cooperative broker occurrence and the concrete
            # pointer/target. A coherent volume rollback is not detectable here.
            material = json.dumps(
                [receipt[1], str(target), pointer_id, identity.st_dev, identity.st_ino],
                separators=(",", ":"),
            ).encode("utf-8")
            generation = hmac.digest(_CURSOR_KEY, material, "sha256").hex()
            return session, generation
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=409, detail="Session not admitted; reopen observation") from exc


def _check_session(expected: tuple[str, str]) -> None:
    if _session() != expected:
        raise HTTPException(status_code=409, detail="Session changed; reopen observation")


def _cursor(receipt: tuple[str, str], stream: str, after: int) -> str:
    session, generation = receipt
    payload = json.dumps({"session": session, "generation": generation, "stream": stream, "after": after},
                         separators=(",", ":")).encode("utf-8")
    signature = hmac.digest(_CURSOR_KEY, payload, "sha256")
    return base64.urlsafe_b64encode(signature + payload).decode("ascii")


def _decode_cursor(value: str, receipt: tuple[str, str]) -> tuple[str, int]:
    session, generation = receipt
    try:
        raw = base64.b64decode(value, altchars=b"-_", validate=True)
        signature, payload = raw[:32], raw[32:]
        if not hmac.compare_digest(signature, hmac.digest(_CURSOR_KEY, payload, "sha256")):
            raise ValueError("cursor authentication failed")
        data = json.loads(payload)
        if (not isinstance(data, dict) or set(data) != {"session", "generation", "stream", "after"}
                or data["session"] != session or data["generation"] != generation
                or not isinstance(data["stream"], str)
                or not 1 <= len(data["stream"]) <= 96 or type(data["after"]) is not int
                or not 0 <= data["after"] <= wininspect.MAX_OBSERVER_SEQUENCE):
            raise ValueError("cursor scope mismatch")
        return data["stream"], data["after"]
    except (ValueError, TypeError, KeyError, UnicodeError) as exc:
        raise HTTPException(status_code=409, detail="Invalid or stale cursor; reopen observation") from exc


def _rpc_error(exc: Exception) -> HTTPException:
    code = exc.code if isinstance(exc, wininspect.WinInspectRPCError) else "E_OBSERVER_UNAVAILABLE"
    return HTTPException(status_code=503, detail={"code": code, "reinspect_required": True,
                                                 "message": "Observation unavailable; reinspect and reopen"})


@router.get("/capabilities")
def capabilities():
    """Discovery only; a compatible hello does not prove event delivery."""
    provider = wininspect.provider_status()
    response: dict[str, Any] = {
        "contract": CONTRACT, "provider": provider,
        "scope": "current-session", "coverage": "window-lifecycle-subset",
        "actuation_authority": False, "event_delivery": "unverified",
        "cursor_lifetime": "current-session-and-api-process",
    }
    if provider["wire_compatible"]:
        try:
            response["observer"] = wininspect.observer_capabilities(start=False)
        except (wininspect.WinInspectError, OSError) as exc:
            raise _rpc_error(exc) from exc
    return response


@router.get("/open")
def open_observation():
    """Explicitly attach to the provider's current cursor without target input."""
    session = _session()
    try:
        opened = wininspect.observer_open()
    except (wininspect.WinInspectError, OSError) as exc:
        raise _rpc_error(exc) from exc
    _check_session(session)
    return {"contract": CONTRACT, "session_id": session[0],
            "cursor": _cursor(session, opened["stream"], opened["after_sequence"]),
            "after_sequence": opened["after_sequence"], "actuation_authority": False}


@router.get("/poll")
def poll(cursor: str = Query(min_length=1, max_length=1024),
         max_events: int = Query(default=32, ge=1, le=128)):
    session = _session()
    stream, after = _decode_cursor(cursor, session)
    try:
        observed = wininspect.observer_poll(stream, after, max_events)
    except (wininspect.WinInspectError, OSError) as exc:
        raise _rpc_error(exc) from exc
    _check_session(session)
    return {"contract": CONTRACT, "session_id": session[0],
            "cursor": _cursor(session, stream, observed["next_sequence"]),
            "observation": observed, "actuation_authority": False,
            "coverage": "window-lifecycle-subset", "provider_attestation": "not-established"}

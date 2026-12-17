"""Prepare startup session before publishing its pointer; preserve handover intent."""

import asyncio
import contextlib
import os
import stat
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextvars import copy_context
from functools import partial
from pathlib import Path

MARKER = "session.transition.json"


async def await_transaction_worker[**P, T](
    func: Callable[P, T], *args: P.args, **kwargs: P.kwargs
) -> T:
    """Keep the caller's transaction fence until the executor work is terminal."""
    context = copy_context()
    worker = asyncio.get_running_loop().run_in_executor(
        None, context.run, partial(func, *args, **kwargs)
    )
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(worker)
        except asyncio.CancelledError:
            if worker.cancelled():
                raise
            cancelled = True
            continue
        except Exception:
            if cancelled:
                raise asyncio.CancelledError from None
            raise
        if cancelled:
            raise asyncio.CancelledError
        return result


@contextlib.contextmanager
def session_transaction(pointer: Path) -> Iterator[bool]:
    """Cooperative, nonblocking session-pointer authority; never unlink the lock."""
    if os.name != "posix":  # Existing Windows host-test compatibility only.
        yield True
        return
    import fcntl

    lock = pointer.with_name(pointer.name + ".lock")
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise RuntimeError("Invalid session transaction lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            current = lock.lstat()
            if (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
                raise RuntimeError("Session transaction lock changed")
            yield True
    finally:
        os.close(fd)


def marker_exists(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def pending(path: Path) -> bool:
    return marker_exists(path / MARKER) or marker_exists(path / (MARKER + ".tmp"))


def _sync_directory(path: Path) -> None:
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _publish_text(path: Path, text: str, prefix: str) -> None:
    fd, temporary = tempfile.mkstemp(prefix=prefix, dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        _sync_directory(path.parent)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def publish(pointer: Path, selected: Path) -> None:
    _publish_text(pointer, str(selected) + "\n", "session-pointer-")


def _prepare_directory(selected: Path) -> list[Path]:
    # Record new directory entries for parent-directory synchronization before
    # publication. Existing sessions retain their lifecycle state verbatim.
    missing = []
    candidate = selected
    while not marker_exists(candidate):
        missing.append(candidate)
        candidate = candidate.parent
    try:
        selected.mkdir(parents=True)
    except FileExistsError:
        if not selected.is_dir():
            raise
        missing.clear()
    for name in ("logs", "screenshots", "scripts"):
        (selected / name).mkdir(parents=True, exist_ok=True)
    return missing


def check_field(value: str) -> None:
    if not value or value.strip() != value or "\n" in value or "\r" in value:
        raise RuntimeError("Invalid startup session field")


def _prepare_locked(
    pointer: Path, requested: Path, root: Path, fallback: Path,
    session_id: str, explicit: bool,
) -> tuple[Path, Path, str, bool]:
    current = None
    if marker_exists(pointer):
        if not stat.S_ISREG(pointer.lstat().st_mode):
            raise RuntimeError("Invalid existing session pointer")
        raw = pointer.read_text(encoding="utf-8").strip()
        check_field(raw)
        if not Path(raw).is_absolute():
            raise RuntimeError("Invalid existing session pointer")
        current = Path(raw).resolve(strict=True)
        if not current.is_dir():
            raise RuntimeError("Invalid existing session directory")
    roots = {root, fallback}
    if current is not None:
        roots.add(current.parent)
    recovering = current is not None and pending(current)
    if recovering and current is not None:
        marker = current / MARKER
        if (not marker_exists(marker) or not stat.S_ISREG(marker.lstat().st_mode)
                or marker_exists(current / (MARKER + ".tmp"))):
            raise RuntimeError("Incomplete active handover intent")
        if explicit and (requested.resolve() != current or session_id != current.name):
            raise RuntimeError("Requested session conflicts with pending handover")
        selected = current
        root = current.parent
        session_id = current.name
    else:
        for directory in roots:
            try:
                entries = directory.iterdir()
                for entry in entries:
                    if stat.S_ISDIR(entry.stat().st_mode) and pending(entry):
                        raise RuntimeError("Handover intent without active owner")
            except FileNotFoundError:
                if marker_exists(directory):
                    raise
        selected = requested
    for value in (str(selected), str(root), session_id):
        check_field(value)
    if not selected.is_absolute() or not root.is_absolute():
        raise RuntimeError("Session paths must be absolute")
    try:
        created = _prepare_directory(selected)
    except OSError:
        if recovering:
            raise
        root = fallback
        selected = root / session_id
        created = _prepare_directory(selected)
    if created:
        state = selected / "session.state"
        if marker_exists(state) or pending(selected):
            raise RuntimeError("Unexpected lifecycle state in new session")
        # Match the API-created session's initial state. This is selection
        # state, not Wine/provider readiness. Do not initialize old sessions.
        _publish_text(state, "active", "session-state-")
        for directory in created:
            _sync_directory(directory.parent)
    # A state or parent sync failure above must not trigger fallback or
    # publish a pointer to a session whose initialization is uncertain.
    publish(pointer, selected)
    return selected, root, session_id, explicit or recovering


def prepare(
    pointer: Path, requested: Path, root: Path, fallback: Path,
    session_id: str, explicit: bool,
) -> tuple[Path, Path, str, bool]:
    with session_transaction(pointer) as acquired:
        if not acquired:
            raise BlockingIOError("Session transaction busy")
        return _prepare_locked(pointer, requested, root, fallback, session_id, explicit)


if __name__ == "__main__":
    try:
        selected, root, session_id, resumed = prepare(
            Path("/tmp/winebot_current_session"), Path(sys.argv[1]),
            Path(sys.argv[2]), Path("/tmp/winebot-sessions"),
            sys.argv[3], sys.argv[4] == "1",
        )
    except (OSError, ValueError, RuntimeError):
        sys.exit("ERROR: Session preparation or handover recovery admission failed")
    print(selected)
    print(root)
    print(session_id)
    print(int(resumed))

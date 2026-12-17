import os
import runpy
from pathlib import Path
from unittest.mock import patch

import pytest

prepare = runpy.run_path(str(Path(__file__).resolve().parents[1] / "api/utils/session_transaction.py"))["prepare"]
MARKER = "session.transition.json"
pytestmark = pytest.mark.skipif(os.name != "posix", reason="Linux session transaction witness")


@pytest.mark.parametrize("mode", ["fresh", "ordinary", "recover-auto", "recover-explicit", "conflict", "partial", "orphan", "orphan-no-pointer", "invalid-pointer", "fallback", "recover-prepare-error", "sync-unknown", "sync-before-replace", "sync-new-unknown"])
def test_prepare(tmp_path, mode):
    root = tmp_path / "root"
    fallback = tmp_path / "fallback"
    pointer = tmp_path / "pointer"
    root.mkdir()
    old = root / "old"
    old.mkdir()
    (old / "data").write_bytes(b"old")
    requested = root / "new"
    sid = "new"
    explicit = False
    if mode not in {"fresh", "orphan-no-pointer"}:
        pointer.write_text(str(old) + "\n")
    if mode.startswith("recover") or mode in {"conflict", "sync-unknown", "sync-before-replace"}:
        (old / MARKER).write_text("{}")
    if mode == "recover-explicit":
        requested, sid, explicit = old, "old", True
    if mode == "conflict":
        explicit = True
    if mode == "partial":
        (old / (MARKER + ".tmp")).write_text("partial")
    if mode in {"orphan", "orphan-no-pointer"}:
        requested.mkdir()
        (requested / MARKER).write_text("{}")
    if mode == "invalid-pointer":
        pointer.write_text("")
    if mode == "fallback":
        requested.write_text("collision")
    if mode == "recover-prepare-error":
        (old / "logs").write_text("collision")
    original = pointer.read_bytes() if pointer.exists() else None
    error = mode in {"conflict", "partial", "orphan", "orphan-no-pointer", "invalid-pointer", "recover-prepare-error", "sync-unknown", "sync-before-replace", "sync-new-unknown"}
    original_fsync = os.fsync

    def fsync(fd):
        import stat
        opened = os.fstat(fd)
        if mode == "sync-before-replace" or (
            mode in {"sync-unknown", "sync-new-unknown"}
            and stat.S_ISDIR(opened.st_mode)
            and os.path.samestat(opened, pointer.parent.stat())
        ):
            raise OSError("synthetic fsync failure")
        original_fsync(fd)

    with patch.object(os, "fsync", side_effect=fsync):
        if error:
            with pytest.raises((OSError, RuntimeError)):
                prepare(pointer, requested, root, fallback, sid, explicit)
        else:
            selected, selected_root, selected_id, resumed = prepare(pointer, requested, root, fallback, sid, explicit)
            expected = old if mode.startswith("recover") else fallback / sid if mode == "fallback" else requested
            if selected != expected or pointer.read_text().strip() != str(expected):
                pytest.fail("pointer or selected target differs")
            if selected_id != ("old" if mode.startswith("recover") else sid) or resumed != mode.startswith("recover"):
                pytest.fail("identity or resume flag differs")
            if selected_root != (fallback if mode == "fallback" else root) or not all((expected / name).is_dir() for name in ("logs", "screenshots", "scripts")):
                pytest.fail("target was not prepared")
    if error and mode not in {"sync-unknown", "sync-new-unknown"} and (pointer.read_bytes() if pointer.exists() else None) != original:
        pytest.fail("failed operation changed original pointer")
    if mode == "sync-new-unknown" and (pointer.read_text().strip() != str(requested) or not (requested / "logs").is_dir() or fallback.exists()):
        pytest.fail("unknown publication outcome not preserved")
    if mode in {"fresh", "ordinary", "fallback", "sync-new-unknown"}:
        initialized = fallback / sid if mode == "fallback" else requested
        if (initialized / "session.state").read_bytes() != b"active":
            pytest.fail("fresh selection lacks initial lifecycle state")
    if (old / "session.state").exists():
        pytest.fail("existing session state was initialized implicitly")
    if (old / "data").read_bytes() != b"old":
        pytest.fail("original data changed")
    if mode.startswith("recover") or mode in {"conflict", "sync-unknown", "sync-before-replace"}:
        if (old / MARKER).read_text() != "{}":
            pytest.fail("handover intent changed")


@pytest.mark.parametrize("state", [None, "active", "suspended", "completed", "unknown"])
@pytest.mark.parametrize("explicit", [False, True])
def test_prepare_preserves_existing_lifecycle_state(tmp_path, state, explicit):
    root = tmp_path / "root"
    selected = root / "existing"
    selected.mkdir(parents=True)
    state_file = selected / "session.state"
    if state is not None:
        state_file.write_text(state, encoding="utf-8")
    pointer = tmp_path / "pointer"
    prepare(pointer, selected, root, tmp_path / "fallback", "existing", explicit)
    if pointer.read_text().strip() != str(selected):
        pytest.fail("existing session selection changed")
    if state is None:
        if state_file.exists():
            pytest.fail("legacy state was initialized implicitly")
    elif state_file.read_text(encoding="utf-8") != state:
        pytest.fail("existing lifecycle state was overwritten")


def test_fresh_state_and_parent_sync_precede_pointer(tmp_path):
    root = tmp_path / "nested" / "root"
    selected = root / "fresh"
    pointer = tmp_path / "pointer"
    real_replace = os.replace
    real_fsync = os.fsync
    synced = []

    def fsync(fd):
        opened = os.fstat(fd)
        real_fsync(fd)
        synced.append((opened.st_dev, opened.st_ino))

    def replace(src, dst):
        if Path(dst) == pointer:
            if (selected / "session.state").read_bytes() != b"active" or pointer.exists():
                pytest.fail("pointer published before initial state")
            for directory in (selected, root, root.parent, tmp_path):
                opened = directory.stat()
                if (opened.st_dev, opened.st_ino) not in synced:
                    pytest.fail("new directory entry was not synchronized")
        real_replace(src, dst)

    with patch.object(os, "fsync", side_effect=fsync), patch.object(os, "replace", side_effect=replace):
        prepare(pointer, selected, root, tmp_path / "fallback", "fresh", True)
    if pointer.read_text().strip() != str(selected):
        pytest.fail("fresh pointer not published")


@pytest.mark.parametrize("failure", ["state-file", "state-directory", "state-parent"])
def test_fresh_state_sync_failure_preserves_pointer(tmp_path, failure):
    import stat

    root = tmp_path / "root"
    old = root / "old"
    old.mkdir(parents=True)
    selected = root / "fresh"
    pointer = tmp_path / "pointer"
    pointer.write_text(str(old), encoding="utf-8")
    original = pointer.read_bytes()
    fallback = tmp_path / "fallback"
    real_fsync = os.fsync

    def fsync(fd):
        opened = os.fstat(fd)
        if failure == "state-file" and stat.S_ISREG(opened.st_mode):
            raise OSError("synthetic state file sync failure")
        directory = selected if failure == "state-directory" else root
        if failure != "state-file" and os.path.samestat(opened, directory.stat()):
            raise OSError("synthetic state directory sync failure")
        real_fsync(fd)

    with patch.object(os, "fsync", side_effect=fsync), pytest.raises(OSError):
        prepare(pointer, selected, root, fallback, "fresh", False)
    if pointer.read_bytes() != original or fallback.exists():
        pytest.fail("uncertain initial state caused pointer publication or fallback")
    state = selected / "session.state"
    if failure == "state-file":
        if state.exists():
            pytest.fail("state published after failed file sync")
    elif state.read_bytes() != b"active":
        pytest.fail("uncertain state publication was destructively removed")


def test_cross_root_contention_and_release(tmp_path):
    import asyncio
    import subprocess
    import sys

    authority = prepare.__globals__["session_transaction"]
    pointer = tmp_path / "pointer"
    root = tmp_path / "root"
    other = tmp_path / "other"
    root.mkdir()
    other.mkdir()
    old = root / "old"
    old.mkdir()
    pointer.write_text(str(old))

    async def holder():
        with authority(pointer) as acquired:
            if not acquired:
                pytest.fail("initial fence unavailable")
            with pytest.raises(BlockingIOError):
                prepare(pointer, other / "new", other, tmp_path / "fallback", "new", False)
            result = subprocess.run([sys.executable, "-c", "import fcntl,sys; f=open(sys.argv[1],'a'); fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)", str(pointer)+".lock"], capture_output=True, timeout=5)
            if result.returncode == 0 or b"BlockingIOError" not in result.stderr:
                pytest.fail("independent process was not refused")
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(holder())
    if pointer.read_text() != str(old) or list(other.iterdir()):
        pytest.fail("contending mutation occurred")
    selected, _, _, _ = prepare(pointer, other / "new", other, tmp_path / "fallback", "new", False)
    if selected != other / "new":
        pytest.fail("fence did not release on cancellation")


def test_lock_symlink_refusal(tmp_path):
    pointer = tmp_path / "pointer"
    root = tmp_path / "root"
    root.mkdir()
    sentinel = tmp_path / "sentinel"
    sentinel.write_bytes(b"preserve")
    (tmp_path / "pointer.lock").symlink_to(sentinel)
    with pytest.raises(OSError):
        prepare(pointer, root / "new", root, tmp_path / "fallback", "new", False)
    if sentinel.read_bytes() != b"preserve" or pointer.exists() or list(root.iterdir()):
        pytest.fail("symlink refusal changed data")


@pytest.mark.parametrize("cancellations", [0, 1, 3])
@pytest.mark.parametrize("worker_failure", [False, True])
def test_transaction_worker_retains_fence_until_terminal(tmp_path, cancellations, worker_failure):
    import asyncio
    import threading
    from contextvars import ContextVar

    authority = prepare.__globals__["session_transaction"]
    run_worker = prepare.__globals__["await_transaction_worker"]
    pointer = tmp_path / "pointer"
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    request = ContextVar("request", default="missing")

    def effect():
        entered.set()
        try:
            if not release.wait(5):
                raise RuntimeError("synthetic worker timed out")
            (tmp_path / "effect").write_text(request.get(), encoding="utf-8")
            if worker_failure:
                raise ValueError("synthetic worker failure")
            return 42
        finally:
            finished.set()

    async def holder():
        request.set("synthetic-context")
        with authority(pointer) as acquired:
            if not acquired:
                pytest.fail("initial transaction fence unavailable")
            return await run_worker(effect)

    async def exercise():
        task = asyncio.create_task(holder())
        try:
            if not await asyncio.to_thread(entered.wait, 2):
                pytest.fail("worker did not begin")
            for _ in range(cancellations):
                task.cancel()
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                with authority(pointer) as acquired:
                    if acquired or finished.is_set():
                        pytest.fail("transaction released while worker remained active")
            release.set()
            if cancellations:
                with pytest.raises(asyncio.CancelledError):
                    await task
            elif worker_failure:
                with pytest.raises(ValueError, match="synthetic worker failure"):
                    await task
            elif await task != 42:
                pytest.fail("worker result changed")
            if not finished.is_set():
                pytest.fail("caller returned before worker finished")
            with authority(pointer) as acquired:
                if not acquired:
                    pytest.fail("transaction fence not released")
            if (tmp_path / "effect").read_text(encoding="utf-8") != "synthetic-context":
                pytest.fail("worker context or effect changed")
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(exercise())

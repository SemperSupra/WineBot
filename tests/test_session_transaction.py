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
        if mode == "sync-before-replace" or (mode in {"sync-unknown", "sync-new-unknown"} and stat.S_ISDIR(os.fstat(fd).st_mode)):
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
    if (old / "data").read_bytes() != b"old":
        pytest.fail("original data changed")
    if mode.startswith("recover") or mode in {"conflict", "sync-unknown", "sync-before-replace"}:
        if (old / MARKER).read_text() != "{}":
            pytest.fail("handover intent changed")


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

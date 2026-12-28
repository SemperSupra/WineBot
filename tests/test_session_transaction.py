import errno
import json
import os
import runpy
import stat
import subprocess
import sys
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
    original_replace = os.replace
    pointer_replaced = False

    def replace(src, dst):
        nonlocal pointer_replaced
        original_replace(src, dst)
        if Path(dst) == pointer:
            pointer_replaced = True

    def fsync(fd):
        import stat
        opened = os.fstat(fd)
        if mode == "sync-before-replace" or (
            mode in {"sync-unknown", "sync-new-unknown"}
            and pointer_replaced
            and stat.S_ISDIR(opened.st_mode)
            and os.path.samestat(opened, pointer.parent.stat())
        ):
            raise OSError("synthetic fsync failure")
        original_fsync(fd)

    with patch.object(os, "fsync", side_effect=fsync), patch.object(os, "replace", side_effect=replace):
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
        directories = list(root.glob(".winebot-startup-*")) if failure == "state-directory" else [root]
        if failure != "state-file" and any(os.path.samestat(opened, directory.stat()) for directory in directories):
            raise OSError("synthetic state directory sync failure")
        real_fsync(fd)

    with patch.object(os, "fsync", side_effect=fsync), pytest.raises(OSError):
        prepare(pointer, selected, root, fallback, "fresh", False)
    if pointer.read_bytes() != original or fallback.exists():
        pytest.fail("uncertain initial state caused pointer publication or fallback")
    if failure == "state-parent":
        state = selected / "session.state"
    else:
        stages = list(root.glob(".winebot-startup-*"))
        if selected.exists() or len(stages) != 1:
            pytest.fail("incomplete target visible or uncertain stage lost")
        state = stages[0] / "session.state"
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


SOURCE = Path(__file__).resolve().parents[1] / "api/utils/session_transaction.py"
ns = prepare.__globals__


def require(condition, message):
    if not condition:
        pytest.fail(message)


@pytest.mark.parametrize('point', ['state', 'stage', 'rename', 'parent', 'ancestor', 'pointer'])
def test_restart_after_failed_preparation(tmp_path, point):
    root = tmp_path / 'nested' / 'root'
    old = tmp_path / 'old'
    old.mkdir()
    pointer = tmp_path / 'pointer'
    pointer.write_text(str(old))
    target = root / 'fresh'
    fallback = tmp_path / 'fallback'
    sync = ns['_sync_directory']
    publish_text = ns['_publish_text']
    rename = ns['_rename_new_directory']

    def inject_sync(path):
        if ((point == 'stage' and path.name.startswith(ns['STARTUP_STAGE_PREFIX']))
                or (point == 'parent' and path == root)
                or (point == 'ancestor' and path == root.parent)):
            raise OSError(errno.EIO, 'synthetic sync failure')
        sync(path)

    def inject_publish(path, text, prefix):
        if (point == 'state' and path.name == 'session.state') or (point == 'pointer' and path == pointer):
            raise OSError(errno.EIO, 'synthetic publication failure')
        publish_text(path, text, prefix)

    def inject_rename(src, dst):
        if point == 'rename':
            raise OSError(errno.EIO, 'synthetic rename failure')
        rename(src, dst)

    with patch.dict(ns, {'_sync_directory': inject_sync, '_publish_text': inject_publish,
                         '_rename_new_directory': inject_rename}), pytest.raises(OSError):
        prepare(pointer, target, root, fallback, 'fresh', True)
    require(pointer.read_text() == str(old) and not fallback.exists(), 'failed operation published or fell back')
    if point in {'state', 'stage', 'rename'}:
        require(not target.exists(), 'partial target visible')
        stages = list(root.glob(ns['STARTUP_STAGE_PREFIX'] + '*'))
        require(len(stages) == 1, 'uncertain stage not retained')
    else:
        require((target / 'session.state').read_text() == 'active', 'incomplete committed target')
    # Retry via an independent process and observe actual synchronized paths.
    script = '''import runpy,sys,json
from pathlib import Path
p=runpy.run_path(sys.argv[1])['prepare']; g=p.__globals__; sync=g['_sync_directory']; seen=[]
def trace(path):
    sync(path);seen.append(str(path))
g['_sync_directory']=trace
p(*(Path(a) for a in sys.argv[2:6]),'fresh',True)
print(json.dumps(seen))'''
    args = [sys.executable] + (['-O'] if sys.flags.optimize else [])
    result = subprocess.run(args + ['-c', script, str(SOURCE), str(pointer), str(target), str(root), str(fallback)], capture_output=True, text=True, timeout=10, check=True)
    seen = json.loads(result.stdout)
    require(pointer.read_text().strip() == str(target), 'retry pointer incorrect')
    require((target / 'session.state').read_text() == 'active', 'retry state incorrect')
    require(all((target / x).is_dir() for x in ('logs', 'screenshots', 'scripts')), 'missing subdirectories')
    require(str(root) in seen and str(root.parent) in seen, 'retry omitted ancestor sync')


def test_collision_does_not_replace_empty_target(tmp_path):
    root = tmp_path / 'root'
    target = root / 'fresh'
    pointer = tmp_path / 'pointer'
    rename = ns['_rename_new_directory']
    captured = []
    def collide(src, dst):
        dst.mkdir()
        captured.append(dst.stat().st_ino)
        rename(src, dst)
    with patch.dict(ns, {'_rename_new_directory': collide}), pytest.raises(FileExistsError):
        prepare(pointer, target, root, tmp_path / 'fallback', 'fresh', True)
    require(not pointer.exists() and target.stat().st_ino == captured[0] and not list(target.iterdir()), 'empty competing directory overwritten')


def test_reserved_namespace_and_alias(tmp_path):
    root = tmp_path / 'root'
    stage = root / (ns['STARTUP_STAGE_PREFIX'] + 'fixture')
    stage.mkdir(parents=True)
    alias = root / 'alias'
    alias.symlink_to(stage, target_is_directory=True)
    pointer = tmp_path / 'pointer'
    for target in (stage, alias):
        with pytest.raises(RuntimeError):
            prepare(pointer, target, root, tmp_path / 'fallback', target.name, True)
    require(not pointer.exists() and not list(stage.iterdir()), 'reserved stage modified')
    pointer.write_text(str(alias))
    with pytest.raises(RuntimeError):
        prepare(pointer, root / 'fresh', root, tmp_path / 'fallback', 'fresh', True)
    require(pointer.read_text() == str(alias), 'invalid stage pointer changed')


def test_fallback_and_umask(tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    target = root / 'fresh'
    target.write_text('collision')
    fallback = tmp_path / 'fallback'
    pointer = tmp_path / 'pointer'
    previous = os.umask(0o027)
    try:
        selected, _, _, _ = prepare(pointer, target, root, fallback, 'fresh', True)
    finally:
        os.umask(previous)
    require(selected == fallback / 'fresh' and stat.S_IMODE(selected.stat().st_mode) == 0o750, 'fallback mode differs from mkdir')
    require(target.read_text() == 'collision', 'primary collision changed')

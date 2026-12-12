#!/usr/bin/env python3
"""Guest-side fixed-label API startup evidence, independent of docker exec.

Only for the disposable QEMU service witness. No raw log data is emitted.
An absent/ambiguous/unreadable log is not evidence that the API failed.
"""

import os
import stat
import sys
import tempfile
from pathlib import Path


STATE = Path('/var/lib/wb-service')
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
TAIL_BYTES = 32768
MAX_ENTRIES = 32


def classify(state):
    """Read only a single fresh session's bounded regular API log tail."""
    fds = []

    def directory(name, parent=None):
        fd = os.open(name, DIR_FLAGS, dir_fd=parent)
        fds.append(fd)
        return fd

    try:
        root = directory(state)
        artifacts = directory('artifacts', root)
        sessions = directory('sessions', artifacts)
        names = []
        with os.scandir(sessions) as entries:
            for index, entry in enumerate(entries):
                if index >= MAX_ENTRIES:
                    return 'api_log_unavailable'
                if entry.name.startswith('session-'):
                    names.append(entry.name)
        if len(names) != 1:
            return 'api_log_unavailable'
        session = directory(names[0], sessions)
        logs = directory('logs', session)
        fd = os.open('api.log', FILE_FLAGS, dir_fd=logs)
        fds.append(fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return 'api_log_unavailable'
        tail = os.pread(fd, TAIL_BYTES, max(0, info.st_size - TAIL_BYTES))
        # A retained startup failure takes precedence over a completion marker.
        if b'Application startup failed' in tail:
            return 'api_startup_failed'
        if b'Application startup complete' in tail:
            return 'api_startup_complete'
        return 'api_startup_unknown'
    except OSError:
        return 'api_log_unavailable'
    finally:
        for fd in reversed(fds):
            os.close(fd)


def self_test():
    with tempfile.TemporaryDirectory() as tmp:
        state = Path(tmp) / 'state'
        logs = state / 'artifacts/sessions/session-synthetic/logs'
        logs.mkdir(parents=True)
        log = logs / 'api.log'
        assert classify(state) == 'api_log_unavailable'
        log.write_bytes(b'Application startup complete\nprivate marker\n')
        assert classify(state) == 'api_startup_complete'
        log.write_bytes(b'Application startup complete\nApplication startup failed\n')
        assert classify(state) == 'api_startup_failed'
        log.write_bytes(b'Application startup failed\n' + b'x' * TAIL_BYTES)
        assert classify(state) == 'api_startup_unknown'
        log.unlink()
        outside = Path(tmp) / 'outside'
        outside.write_bytes(b'Application startup complete\n')
        log.symlink_to(outside)
        assert classify(state) == 'api_log_unavailable'
        log.unlink()
        os.link(outside, log)
        assert classify(state) == 'api_log_unavailable'
        log.unlink()
        os.mkfifo(log)
        assert classify(state) == 'api_log_unavailable'
        log.unlink()
        log.write_bytes(b'Application startup complete\n')
        second = logs.parent.parent / 'session-other'
        second.mkdir()
        assert classify(state) == 'api_log_unavailable'
        second.rmdir()
        log.unlink()
        logs.rmdir()
        logs.symlink_to(outside.parent, target_is_directory=True)
        assert classify(state) == 'api_log_unavailable'
        logs.unlink()
        logs.mkdir()
        log.write_bytes(b'Application startup complete\n')
        for index in range(MAX_ENTRIES):
            (logs.parent.parent / f'other-{index}').touch()
        assert classify(state) == 'api_log_unavailable'
    print('WB_SERVICE_LOG_SELF_TEST cases=10 result=pass scope=synthetic')


if __name__ == '__main__':
    if sys.argv[1:] == ['--self-test']:
        self_test()
    elif len(sys.argv) == 1:
        print('WB_SERVICE_DIAGNOSTIC ' + classify(STATE), flush=True)
    else:
        raise SystemExit(2)

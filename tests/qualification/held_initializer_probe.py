#!/usr/bin/env python3
"""Public CI only: qualify Docker prepare/commit/EOF transport, not production authority."""

import json
import os
import re
import signal
import subprocess
import sys
import time

CHILD = r"""
import os, select, time
prepare = b"a" * 64 + b"\n"
expected = prepare + b"COMMIT\n"
prepared = False
data = b""
deadline = time.monotonic() + 15
print("HELD", flush=True)
while True:
    left = deadline - time.monotonic()
    if left <= 0 or not select.select([0], [], [], left)[0]:
        print("REFUSE_TIMEOUT", flush=True)
        raise SystemExit(1)
    part = os.read(0, len(expected) + 1 - len(data))
    if not part:
        if data == expected and time.monotonic() < deadline:
            print("EFFECT", flush=True)
            raise SystemExit(0)
        print("REFUSE_FRAME", flush=True)
        raise SystemExit(1)
    data += part
    if not expected.startswith(data):
        print("REFUSE_FRAME", flush=True)
        raise SystemExit(1)
    if not prepared and data.startswith(prepare):
        prepared = True
        print("FRAME", flush=True)
    if data == expected:
        print("COMMIT", flush=True)
"""
FRAME = b"a" * 64 + b"\n"
COMMIT = b"COMMIT\n"


def require(condition, stage):
    if not condition:
        raise RuntimeError(stage)


def docker(*args):
    return subprocess.run(
        ["docker", *args], check=True, capture_output=True, text=True, timeout=8
    ).stdout


def inspect(cid):
    return json.loads(docker("inspect", cid))[0]


def lines(cid):
    return docker("logs", cid).splitlines()


def birth(pid):
    with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
        raw = handle.read()
    return int(raw[raw.rindex(")") + 2:].split()[19])


def wait_marker(cid, marker, proc):
    end = time.monotonic() + 6
    while time.monotonic() < end:
        observed = lines(cid)
        require("EFFECT" not in observed, "premature_effect")
        require(proc.poll() is None, "attach_exited_while_held")
        if marker in observed:
            return
        time.sleep(0.05)
    raise RuntimeError("held_marker_missing")


def same_process(cid, pid, started):
    state = inspect(cid)["State"]
    return state["Running"] and state["Pid"] == pid and birth(pid) == started


def wait_terminal(cid):
    end = time.monotonic() + 25
    while time.monotonic() < end:
        state = inspect(cid)["State"]
        if not state["Running"]:
            require(state["Status"] == "exited", "container_not_exited")
            return state["ExitCode"], lines(cid)
        time.sleep(0.05)
    raise RuntimeError("container_exit_missing")


def crash_outcome(case, status, observed):
    prefix = ["HELD", "FRAME"]
    if case == "crash_commit":
        prefix.append("COMMIT")
        if status == 0 and observed == prefix + ["EFFECT"]:
            return "ambiguous_postcommit_effect"
        require(status == 1 and observed == prefix + ["REFUSE_TIMEOUT"],
                "postcommit_crash_oracle")
        return "postcommit_timeout"
    require(case == "crash_prepare", "crash_case")
    require(status == 1 and observed in (prefix + ["REFUSE_FRAME"],
                                        prefix + ["REFUSE_TIMEOUT"]),
            "precommit_crash_oracle")
    return "precommit_refused"


def experiment(image, case):
    cid = docker(
        "create", "-i", "--network", "none", "--read-only",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--user", "1000:1000", "--entrypoint", "python3",
        image, "-u", "-c", CHILD,
    ).strip()
    require(re.fullmatch(r"[0-9a-f]{64}", cid), "container_identity")
    proc = None
    try:
        info = inspect(cid)
        require(info["Id"] == cid and info["Image"] == image, "image_identity")
        require(not info["Mounts"] and info["HostConfig"]["NetworkMode"] == "none"
                and info["HostConfig"]["ReadonlyRootfs"], "fixture_isolation")
        proc = subprocess.Popen(
            ["docker", "start", "-ai", cid], stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        wait_marker(cid, "HELD", proc)
        pid = inspect(cid)["State"]["Pid"]
        require(pid > 0, "missing_host_pid")
        started = birth(pid)
        require(same_process(cid, pid, started), "initial_process_identity")
        require(proc.stdin is not None, "missing_pipe")
        proc.stdin.write(b"b" * 64 + b"\n" if case == "wrong" else FRAME)
        proc.stdin.flush()
        if case != "wrong":
            wait_marker(cid, "FRAME", proc)
            require(same_process(cid, pid, started), "held_process_identity")
            require("EFFECT" not in lines(cid), "effect_before_commit")
            if case not in ("abort", "crash_prepare"):
                proc.stdin.write(b"X\n" if case == "wrong_commit" else COMMIT)
                proc.stdin.flush()
                if case != "wrong_commit":
                    wait_marker(cid, "COMMIT", proc)
                    require(same_process(cid, pid, started), "commit_process_identity")
                    require("EFFECT" not in lines(cid), "effect_before_eof")
                    if case == "extra":
                        proc.stdin.write(b"x")
                        proc.stdin.flush()
        if case in ("crash_prepare", "crash_commit"):
            proc.kill()
            require(proc.wait(timeout=5) == -signal.SIGKILL, "attach_kill_status")
            proc.stdin.close()
            status, observed = wait_terminal(cid)
            # Docker may deliver EOF on detach or leave stdin open until timeout.
            # The postcommit result is deliberately not a safe-retry receipt.
            return crash_outcome(case, status, observed)
        if case in ("exact", "abort"):
            proc.stdin.close()
        # For other negative cases leave stdin open until the child exits.
        expected = 0 if case == "exact" else 1
        require(proc.wait(timeout=25) == expected, "attach_exit_status")
        status, observed = wait_terminal(cid)
        require(status == expected, "container_exit_status")
        expected_lines = {
            "exact": ["HELD", "FRAME", "COMMIT", "EFFECT"],
            "wrong": ["HELD", "REFUSE_FRAME"],
            "extra": ["HELD", "FRAME", "COMMIT", "REFUSE_FRAME"],
            "no_eof": ["HELD", "FRAME", "COMMIT", "REFUSE_TIMEOUT"],
            "abort": ["HELD", "FRAME", "REFUSE_FRAME"],
            "wrong_commit": ["HELD", "FRAME", "REFUSE_FRAME"],
        }[case]
        require(observed == expected_lines, "effect_or_refusal_oracle")
        return None
    finally:
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdin is not None and not proc.stdin.closed:
                proc.stdin.close()
        docker("rm", "-f", cid)


def main():
    require(os.environ.get("GITHUB_ACTIONS") == "true", "runner_required")
    require(len(sys.argv) == 3, "arguments")
    image, mode = sys.argv[1:]
    require(re.fullmatch(r"sha256:[0-9a-f]{64}", image), "image_argument")
    require(mode in ("runtime", "instrumented"), "mode_argument")
    for case in ("exact", "wrong", "extra", "no_eof", "abort", "wrong_commit",
                 "crash_prepare", "crash_commit"):
        try:
            outcome = experiment(image, case)
        except (RuntimeError, OSError, subprocess.SubprocessError, ValueError,
                KeyError, IndexError) as exc:
            # Do not publish raw process, host or Docker output.
            stage = str(exc) if type(exc) is RuntimeError else type(exc).__name__
            if not re.fullmatch(r"[A-Za-z_]+", stage):
                stage = "unclassified"
            print(f"WINE11_HELD_START mode={mode} case={case} stage={stage} result=fail")
            return 1
        detail = f" outcome={outcome}" if outcome else ""
        print(f"WINE11_HELD_START mode={mode} case={case}{detail} result=pass")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

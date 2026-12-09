#!/usr/bin/env python3
"""Public CI only: qualify Docker stdin/EOF transport, not production authority."""

import json
import os
import re
import subprocess
import sys
import time

CHILD = r"""
import os, select, time
expected = b"a" * 64 + b"\n"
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
    if data == expected:
        print("FRAME", flush=True)
"""
FRAME = b"a" * 64 + b"\n"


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
            require("EFFECT" not in lines(cid), "effect_before_eof")
            if case == "extra":
                proc.stdin.write(b"x")
                proc.stdin.flush()
        if case == "exact":
            proc.stdin.close()
        # For the negative cases leave stdin open until the child exits.
        expected = 0 if case == "exact" else 1
        require(proc.wait(timeout=25) == expected, "attach_exit_status")
        state = inspect(cid)["State"]
        require(not state["Running"] and state["ExitCode"] == expected,
                "container_exit_status")
        observed = lines(cid)
        expected_lines = {
            "exact": ["HELD", "FRAME", "EFFECT"],
            "wrong": ["HELD", "REFUSE_FRAME"],
            "extra": ["HELD", "FRAME", "REFUSE_FRAME"],
            "no_eof": ["HELD", "FRAME", "REFUSE_TIMEOUT"],
        }[case]
        require(observed == expected_lines, "effect_or_refusal_oracle")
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
    for case in ("exact", "wrong", "extra", "no_eof"):
        try:
            experiment(image, case)
        except (RuntimeError, OSError, subprocess.SubprocessError, ValueError,
                KeyError, IndexError) as exc:
            # Do not publish raw process, host or Docker output.
            stage = str(exc) if type(exc) is RuntimeError else type(exc).__name__
            if not re.fullmatch(r"[A-Za-z_]+", stage):
                stage = "unclassified"
            print(f"WINE11_HELD_START mode={mode} case={case} stage={stage} result=fail")
            return 1
        print(f"WINE11_HELD_START mode={mode} case={case} result=pass")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

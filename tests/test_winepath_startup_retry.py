"""Fail-closed Wine trace-path retries without native Wine or private fixtures."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path("scripts/init/winepath-with-retry.sh")


@pytest.mark.parametrize(
    ("mode", "expected_rc", "expected_count"),
    [("recover", 0, 3), ("fail", 1, 4), ("multiline", 1, 4)],
)
def test_bounded_trace_path_retry(
    tmp_path: Path, mode: str, expected_rc: int, expected_count: int
) -> None:
    tool = tmp_path / "winepath"
    tool.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        'count="$(cat "$WINEPATH_COUNTER" 2>/dev/null || printf 0)"\n'
        'count=$((count + 1))\n'
        'printf "%s" "$count" > "$WINEPATH_COUNTER"\n'
        'if [ "$WINEPATH_MODE" = recover ] && [ "$count" -ge 3 ]; then\n'
        "  printf 'Z:\\\\trace.jsonl\\n'\n"
        "  exit 0\n"
        "fi\n"
        'if [ "$WINEPATH_MODE" = multiline ]; then\n'
        "  printf 'Z:\\\\trace.jsonl\\nSYNTHETIC_PRIVATE_MARKER\\n'\n"
        "  exit 0\n"
        "fi\n"
        "echo SYNTHETIC_PRIVATE_MARKER >&2\n"
        "exit 1\n",
        encoding="utf-8",
    )
    tool.chmod(0o755)
    sleep = tmp_path / "sleep"
    sleep.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    sleep.chmod(0o755)
    counter = tmp_path / "counter"
    env = os.environ.copy()
    env.update(
        PATH=f"{tmp_path}:{env['PATH']}",
        WINEPATH_COUNTER=str(counter),
        WINEPATH_MODE=mode,
    )
    result = subprocess.run(
        ["bash", str(SCRIPT), "/synthetic/trace.jsonl"],
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    assert result.returncode == expected_rc
    assert int(counter.read_text(encoding="utf-8")) == expected_count
    assert "SYNTHETIC_PRIVATE_MARKER" not in result.stdout + result.stderr
    if expected_rc == 0:
        assert result.stdout == "Z:\\trace.jsonl\n"
    else:
        assert not result.stdout


def test_no_input_rejected_without_wine_process() -> None:
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert result.returncode == 2
    assert result.stdout == ""


@pytest.mark.parametrize(
    ("mode", "reason"),
    [
        ("cold", None),
        ("stuck", "timeout_or_killed"),
        ("missing", "unavailable"),
        ("empty", "invalid_output"),
        ("error", "command_failed"),
    ],
)
def test_cold_start_and_sanitized_reason(tmp_path: Path, mode: str, reason: str | None) -> None:
    fake = tmp_path / "timeout"
    fake.write_text(
        r"""#!/bin/sh
set -eu
[ "$1" = -k ] && [ "$2" = 2s ] && [ "$4" = winepath ] && [ "$5" = -w ] || exit 3
echo "$3" >> "$COUNTER"
echo SYNTHETIC_PRIVATE_MARKER >&2
case "$MODE" in
  cold) [ "$3" = 32s ] || exit 124; printf '%s\n' 'Z:\trace.jsonl' ;;
  stuck) exit 124 ;;
  missing) exit 127 ;;
  empty) exit 0 ;;
  error) exit 1 ;;
esac
""",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    sleep = tmp_path / "sleep"
    sleep.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    sleep.chmod(0o755)
    counter = tmp_path / "counter"
    result = subprocess.run(
        ["bash", str(SCRIPT), "/synthetic/trace.jsonl"],
        env=dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}", COUNTER=str(counter), MODE=mode),
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert counter.read_text().splitlines() == ["8s", "8s", "16s", "32s"]
    if reason is None:
        assert (result.returncode, result.stdout, result.stderr) == (0, "Z:\\trace.jsonl\n", "")
        return
    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr == f"WINEBOT_WINEPATH_ERROR reason={reason}\n"
    diagnostic = subprocess.run(
        ["python3", "scripts/ci/classify-startup-logs.py"],
        input="SYNTHETIC_PRIVATE_MARKER\n" + result.stderr
        + "WINEBOT_STARTUP_ERROR stage=services/trace-log-path rc=1\n",
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    )
    assert diagnostic.stdout == (
        "STARTUP_DIAGNOSTIC stage=failed_trace_log_path\n"
        f"STARTUP_DIAGNOSTIC winepath={reason}\n"
    )

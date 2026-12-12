"""Classify synthetic guest AHK receipts; never emit raw command output."""

PROBE_SCRIPT = '#NoEnv\n#NoTrayIcon\nFileAppend, WB_AHK_EXEC_OK`n, *\nExitApp, 0\n'
PROBE_OUTPUT = ("WB_AHK_EXEC_OK",)
EDITOR_OUTPUT = ("winebot-candidate-probe.txt", "winebot-candidate-probe.txt - Notepad")
EDITOR_FAILURES = {
    41: "editor_launch_failed",
    42: "editor_window_timeout",
    43: "editor_title_ambiguous",
    44: "editor_identity_mismatch",
}


def classify(status, body, *, editor=False):
    """Return a fixed diagnostic label, not a causal or delivery assertion."""
    if type(status) is not int:
        return "ahk_http_invalid"
    if status in (401, 403, 423):
        return "ahk_access_denied"
    if status != 200:
        return "ahk_http_failure"
    if not isinstance(body, dict):
        return "ahk_receipt_invalid"
    stdout, stderr = body.get("stdout"), body.get("stderr")
    if not isinstance(stdout, str) or not isinstance(stderr, str):
        return "ahk_receipt_invalid"
    if body.get("status") == "ok":
        if "exit_code" in body and (type(body["exit_code"]) is not int or body["exit_code"] != 0):
            return "ahk_receipt_invalid"
        expected = EDITOR_OUTPUT if editor else PROBE_OUTPUT
        return "ahk_receipt_ok" if stdout.strip() in expected else "ahk_output_unexpected"
    if body.get("status") != "failed" or "exit_code" not in body:
        return "ahk_receipt_invalid"
    code = body["exit_code"]
    if code is None:
        # Pinned safe_command emits these exact fallback strings for exceptions.
        if stderr == "timeout" and not stdout:
            return "ahk_command_timeout"
        if stderr == "command not found" and not stdout:
            return "ahk_command_missing"
        return "ahk_failure_without_exit"
    if type(code) is not int or code == 0:
        return "ahk_receipt_invalid"
    if editor and code in EDITOR_FAILURES:
        return EDITOR_FAILURES[code]
    return "ahk_process_signaled" if code < 0 else "ahk_nonzero_exit"


def self_test():
    ok = {"status": "ok", "stdout": PROBE_OUTPUT[0], "stderr": ""}
    fail = {"status": "failed", "stdout": "", "stderr": "", "exit_code": None}
    cases = [
        (200, ok, False, "ahk_receipt_ok"),
        (200, {**ok, "stdout": EDITOR_OUTPUT[1]}, True, "ahk_receipt_ok"),
        (200, {**ok, "stdout": EDITOR_OUTPUT[0]}, True, "ahk_receipt_ok"),
        (200, {**ok, "stdout": "private unexpected output"}, True, "ahk_output_unexpected"),
        (200, {**ok, "exit_code": True}, False, "ahk_receipt_invalid"),
        (200, {**ok, "exit_code": 1}, False, "ahk_receipt_invalid"),
        (200, {**ok, "stderr": None}, False, "ahk_receipt_invalid"),
        (200, {**ok, "status": "unknown"}, False, "ahk_receipt_invalid"),
        (200, None, False, "ahk_receipt_invalid"),
        (200, {**fail, "stderr": "timeout"}, True, "ahk_command_timeout"),
        (200, {**fail, "stderr": "command not found"}, True, "ahk_command_missing"),
        (200, {**fail, "stderr": "other"}, True, "ahk_failure_without_exit"),
        (200, {**fail, "stderr": "timeout", "stdout": "nonempty"}, True, "ahk_failure_without_exit"),
        (200, {**fail, "exit_code": -9}, True, "ahk_process_signaled"),
        (200, {**fail, "exit_code": 1}, True, "ahk_nonzero_exit"),
        (200, {**fail, "exit_code": 41}, False, "ahk_nonzero_exit"),
        (200, {**fail, "exit_code": 0}, True, "ahk_receipt_invalid"),
        (200, {**fail, "exit_code": "42"}, True, "ahk_receipt_invalid"),
        (200, {**fail, "exit_code": False}, True, "ahk_receipt_invalid"),
        (200, {k: v for k, v in fail.items() if k != "exit_code"}, True, "ahk_receipt_invalid"),
        (423, None, True, "ahk_access_denied"),
        (403, None, True, "ahk_access_denied"),
        (401, None, True, "ahk_access_denied"),
        (500, None, True, "ahk_http_failure"),
        (302, ok, True, "ahk_http_failure"),
        (True, ok, False, "ahk_http_invalid"),
    ]
    cases += [(200, {**fail, "exit_code": code}, True, label) for code, label in EDITOR_FAILURES.items()]
    for status, body, editor, expected in cases:
        if classify(status, body, editor=editor) != expected:
            raise ValueError("synthetic AHK receipt control failed")
    print(f"WB_SERVICE_AHK_SELF_TEST count={len(cases)} scope=synthetic")


if __name__ == "__main__":
    import sys

    if sys.argv[1:] != ["--self-test"]:
        raise SystemExit(2)
    self_test()

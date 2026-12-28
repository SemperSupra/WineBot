"""Validate immutable candidate subjects against independent Docker inspection."""

import json
import os
import re
import stat
import sys
from pathlib import Path

RECEIPT_PATH = Path("/evidence/qualification.json")
MAX_RECEIPT_BYTES = 65536
REQUIRED_CHECKS = frozenset({
    "wine11-version",
    "read-only-uid1000",
    "mode-capabilities",
    "internal-workload-network",
    "host-published-api-viewer",
    "read-only-token-denial",
    "actual-windows-notepad-save",
    "brokered-ahk-input",
    "independent-windows-input-sensor",
    "windows-tracer-stop-restart",
    "post-stop-input-denial",
    "bounded-stop-observer-contention",
    "55-minute-post-stop-observation-per-mode",
    "effective-cgroup-resource-envelope-through-recreation",
    "synthetic-desktop-screenshot",
    "live-dashboard-rfb-pixels",
    "human-cv-viewer-geometry",
    "sigkill-recreate-state-replay",
    "local-image-launcher-start-stop-restart",
    "launcher-persistent-byte-and-volume-retention",
    "launcher-failed-alternate-start-isolation",
    "launcher-previous-image-reopened-retained-state",
    "paired-create-only-copyup-control",
    "resolved-initializer-nocopy",
    "held-initializer-installed-bytes-mode-and-missing-generation-refusal",
    "launcher-wrong-image-mode-source-and-foreign-volume-denial",
    "instrumented-capture-bound-recording-and-independent-frame-decode",
})


class ReceiptError(Exception):
    """Fixed, non-sensitive receipt refusal reason."""


def require(condition, reason):
    if not condition:
        raise ReceiptError(reason)


def no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate_key")
        result[key] = value
    return result


def no_nonfinite_number(_value):
    raise ReceiptError("nonfinite_number")


def read_receipt(path):
    # Reject symlinks/non-regular files and bound actual bytes, not just stat size.
    # O_NONBLOCK prevents waiting on a hostile FIFO before fstat can refuse it.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        metadata = os.fstat(fd)
        require(stat.S_ISREG(metadata.st_mode), "nonregular_receipt")
        require(metadata.st_size <= MAX_RECEIPT_BYTES, "receipt_too_large")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(MAX_RECEIPT_BYTES + 1)
    finally:
        os.close(fd)
    require(len(raw) <= MAX_RECEIPT_BYTES, "receipt_too_large")
    return json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=no_duplicate_keys,
        parse_constant=no_nonfinite_number,
    )


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def validate(report, args):
    require(len(args) == 7, "argument_count")
    source, runtime_id, instrumented_id, runtime_bytes, instrumented_bytes, run_id, run_attempt = args
    require(matches(r"[0-9a-f]{40}", source), "source_argument")
    require(matches(r"[1-9][0-9]{0,19}", run_id), "run_argument")
    require(matches(r"[1-9][0-9]{0,5}", run_attempt), "attempt_argument")
    require(runtime_id != instrumented_id, "duplicate_image_identity")
    expected = {
        "runtime": (runtime_id, runtime_bytes),
        "instrumented": (instrumented_id, instrumented_bytes),
    }
    for image_id, image_bytes in expected.values():
        require(matches(r"sha256:[0-9a-f]{64}", image_id), "image_argument")
        require(matches(r"[1-9][0-9]{0,19}", image_bytes), "size_argument")

    require(isinstance(report, dict), "receipt_type")
    require(report.get("schema") == "winebot.candidate-images/1", "schema")
    require(report.get("qualification") == "pass", "qualification")
    require(report.get("source_revision") == source, "source_mismatch")
    require(report.get("envelope") == "single-operator-disposable-linux-oci", "envelope")
    require(report.get("hosted_runner") == "ubuntu-24.04", "runner")
    require(report.get("run_id") == run_id, "run_mismatch")
    require(report.get("run_attempt") == run_attempt, "attempt_mismatch")
    require(report.get("wininspect_provider_bundled") is False, "provider_boundary")
    require(report.get("hostile_actor_containment_qualified") is False, "containment_boundary")
    require(report.get("physical_hardware_qualified") is False, "hardware_boundary")
    checks = report.get("checks")
    require(isinstance(checks, list), "checks_type")
    require(all(isinstance(check, str) and check for check in checks), "check_type")
    require(len(checks) == len(set(checks)), "duplicate_check")
    require(set(checks) >= REQUIRED_CHECKS, "mandatory_check_missing")
    require(set(checks) == REQUIRED_CHECKS, "unexpected_check")
    images = report.get("images")
    require(isinstance(images, list) and len(images) == 2, "images")
    require(set(report) == {
        "schema", "qualification", "source_revision", "envelope", "hosted_runner",
        "run_id", "run_attempt", "images", "checks", "wininspect_provider_bundled",
        "hostile_actor_containment_qualified", "physical_hardware_qualified",
    }, "unexpected_field")
    seen_modes = set()
    for image in images:
        require(isinstance(image, dict), "image_type")
        require(set(image) == {"mode", "local_image_id", "bytes"}, "image_fields")
        mode = image.get("mode")
        require(isinstance(mode, str) and mode in expected, "image_mode")
        require(mode not in seen_modes, "duplicate_image_mode")
        seen_modes.add(mode)
        image_id, image_bytes = expected[mode]
        require(image.get("local_image_id") == image_id, "image_mismatch")
        size = image.get("bytes")
        require(type(size) is int and size == int(image_bytes), "size_mismatch")


def main(args=None, path=RECEIPT_PATH):
    try:
        validate(read_receipt(path), sys.argv[1:] if args is None else args)
    except ReceiptError as error:
        print(f"WINE11_CANDIDATE stage=receipt_custody result=fail reason={error}", file=sys.stderr)
        return 1
    except (OSError, UnicodeError, ValueError, RecursionError):
        print("WINE11_CANDIDATE stage=receipt_custody result=fail reason=unreadable_receipt", file=sys.stderr)
        return 1
    print("WINE11_CANDIDATE stage=receipt_custody result=pass")
    return 0


if __name__ == "__main__":
    sys.exit(main())

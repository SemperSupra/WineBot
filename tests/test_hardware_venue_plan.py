"""Offline negative tests for the non-promoting hardware/VM venue plan."""
import copy
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "ci"))
from verify_hardware_venue_plan import validate  # noqa: E402

PLAN_PATH = ROOT / "docs" / "hardware" / "venue-plan-v1.json"
VALIDATOR = ROOT / "scripts" / "ci" / "verify_hardware_venue_plan.py"


def plan():
    return json.loads(PLAN_PATH.read_text(encoding="utf-8"))


def test_initial_manifest_is_valid_but_not_ready():
    assert validate(plan()) == []
    draft = subprocess.run(
        [sys.executable, str(VALIDATOR), str(PLAN_PATH)],
        capture_output=True, text=True, timeout=10, check=False
    )
    assert draft.returncode == 0
    assert "valid-draft" in draft.stdout
    denied = subprocess.run(
        [sys.executable, str(VALIDATOR), str(PLAN_PATH), "--require-ready"],
        capture_output=True, text=True, timeout=10, check=False
    )
    assert denied.returncode == 3
    assert "independent-authority" in denied.stdout


def test_ready_label_is_rejected_without_external_admission():
    data = plan()
    data["disposition"] = "READY_FOR_HARDWARE_TEST"
    assert "unapproved-disposition" in validate(data)


def test_wine_10_downgrade_fails():
    data = plan()
    data["wine_major_floor"] = 10
    assert "wine11-floor" in validate(data)


def test_invalid_or_unbound_oci_digests_fail():
    data = plan()
    data["image_digests"]["runtime"] = "sha256:unknown"
    assert "image-digest-runtime" in validate(data)
    data["image_digests"]["runtime"] = "sha256:" + "a" * 64
    assert "image-digest-runtime" not in validate(data)


def test_missing_or_duplicate_required_gate_fails():
    data = plan()
    data["gates"].pop()
    assert "gate-inventory" in validate(data)
    data = plan()
    data["gates"][1]["id"] = data["gates"][0]["id"]
    assert "gate-identity" in validate(data)


def test_malformed_gate_and_evidence_are_rejected():
    data = plan()
    data["gates"][0]["status"] = "PASSED"
    assert "unbound-gate-pass" in validate(data)
    data["gates"][0]["receipt"] = {
        "reference_source_sha": "0" * 40,
        "executor": "public hosted runner",
        "evidence_sha256": "a" * 64,
    }
    assert "unbound-gate-pass" in validate(data)
    data["gates"][0]["receipt"]["reference_source_sha"] = data["reference_source_sha"]
    assert "unbound-gate-pass" not in validate(data)
    # A bound shape is NOT independent verification; --require-ready remains denied.
    data["gates"][0]["status"] = "NOT_RUN"
    assert "nonpass-gate-receipt" in validate(data)


def test_unsafe_execution_and_live_prefix_are_rejected():
    for field in ("physical_execution_authorized", "publication_authorized",
                  "private_data_on_public_runners", "modify_live_prefix",
                  "untrusted_host_mounts"):
        data = plan()
        data["controls"][field] = True
        assert "unsafe-controls" in validate(data)


def test_rollback_cannot_be_claimed_without_receipt():
    data = plan()
    data["rollback"]["use_isolated_prefix_clone"] = False
    assert "rollback-not-qualified" in validate(data)
    data = plan()
    data["rollback"]["restore_receipt"] = "self-asserted"
    assert "rollback-not-qualified" in validate(data)


def test_missing_venue_or_unverified_capability_fails():
    data = plan()
    data["venues"][0]["id"] = "made-up-host"
    assert "venue-identity" in validate(data)
    data = plan()
    data["venues"][0]["device_capabilities"]["gpu"] = "PHYSICAL_PASSED"
    assert "ungrounded-device-capability" in validate(data)
    data = plan()
    data["venues"][0]["device_capabilities"].pop("usb")
    assert "device-inventory" in validate(data)


def test_physical_and_virtual_results_cannot_be_self_approved():
    data = plan()
    physical = next(v for v in data["venues"] if v["kind"] == "physical")
    physical["status"] = "PASSED"
    assert "unapproved-physical-pass" in validate(data)
    assert "unbound-venue-pass" in validate(data)
    virtual = next(v for v in data["venues"] if v["kind"] == "emulated")
    virtual["status"] = "PASSED"
    assert "unbound-venue-pass" in validate(data)


def test_malformed_nested_types_fail_closed_without_traceback():
    for section in ("gates", "venues"):
        data = plan()
        data[section][0]["id"] = {"not": "hashable"}
        result = validate(data)
        assert result
    data = plan()
    data["gates"][0]["status"] = {"not": "hashable"}
    assert validate(data)
    data = plan()
    data["venues"][0]["kind"] = {"not": "hashable"}
    assert validate(data)


def test_mutating_source_does_not_modify_original_fixture():
    first = plan()
    second = copy.deepcopy(first)
    second["gates"][0]["status"] = "FAILED"
    assert first["gates"][0]["status"] == "NOT_RUN"

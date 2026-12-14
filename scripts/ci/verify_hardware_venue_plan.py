#!/usr/bin/env python3
"""Offline, non-promoting WineBot hardware/virtual-venue plan validator.

This checks the shape and fail-closed semantics of a planning artifact.
It does NOT validate evidence bytes, authorize hardware, or approve a release.
"""
import argparse
import json
import re
import sys
from pathlib import Path

SCHEMA = "winebot.hardware-venue-plan.v1"
NOT_READY = "NOT_READY_FOR_HARDWARE_TEST"
GATES = (
    "source-and-immutable-image",
    "wine11-soak-and-recovery",
    "disposable-state-and-rollback",
    "real-application-and-game",
    "installer-capture-and-replay",
    "human-agent-control-and-accessibility",
    "supply-chain-and-custody",
    "bounded-hardware-test-manifest",
)
VENUES = {
    "linux-amd64-container": "container",
    "truenas-kvm-linux-vm": "vm",
    "qemu-tcg-device-emulation": "emulated",
    "winbot-native-windows-oracle": "native-windows",
    "physical-gpu-audio-input-at": "physical",
}
DEVICES = frozenset(("gpu", "display", "audio", "gamepad", "usb", "assistive_technology"))
STATES = frozenset(("NOT_RUN", "UNSUPPORTED", "FAILED", "PASSED"))
HEX40 = re.compile(r"^[a-f0-9]{40}$")
DIGEST = re.compile(r"^sha256:[a-f0-9]{64}$")
SHA256 = re.compile(r"^[a-f0-9]{64}$")


def validate(plan):
    """Return static diagnostics only, never input data or local paths."""
    problems = []
    if not isinstance(plan, dict):
        return ["root-not-object"]
    if plan.get("schema") != SCHEMA:
        problems.append("schema")
    # This draft validator cannot authorize promotion, even with fabricated PASS data.
    if plan.get("disposition") != NOT_READY:
        problems.append("unapproved-disposition")
    baseline = plan.get("reference_source_sha")
    if not isinstance(baseline, str) or not HEX40.fullmatch(baseline):
        problems.append("reference-source")
    images = plan.get("image_digests")
    if not isinstance(images, dict) or set(images) != {"runtime", "instrumented"}:
        problems.append("image-digest-shape")
    else:
        for mode in ("runtime", "instrumented"):
            val = images[mode]
            if val is not None and (not isinstance(val, str) or not DIGEST.fullmatch(val)):
                problems.append("image-digest-" + mode)
    if plan.get("wine_major_floor") != 11:
        problems.append("wine11-floor")
    controls = plan.get("controls")
    required_controls = {
        "physical_execution_authorized": False,
        "publication_authorized": False,
        "private_data_on_public_runners": False,
        "modify_live_prefix": False,
        "untrusted_host_mounts": False,
    }
    if not isinstance(controls, dict) or controls != required_controls:
        problems.append("unsafe-controls")
    rollback = plan.get("rollback")
    required_rollback = {
        "use_isolated_prefix_clone": True,
        "backup_receipt": None,
        "restore_receipt": None,
        "cleanup_receipt": None,
        "external_side_effects_not_rollbackable": True,
    }
    if not isinstance(rollback, dict) or rollback != required_rollback:
        problems.append("rollback-not-qualified")

    gate_rows = plan.get("gates")
    if not isinstance(gate_rows, list) or len(gate_rows) != len(GATES):
        problems.append("gate-inventory")
    else:
        ids = [row.get("id") if isinstance(row, dict) else None for row in gate_rows]
        if not all(isinstance(item, str) for item in ids) or len(ids) != len(set(ids)) or set(ids) != set(GATES):
            problems.append("gate-identity")
        for row in gate_rows:
            if not isinstance(row, dict) or not isinstance(row.get("status"), str) or row.get("status") not in STATES:
                problems.append("gate-status")
                continue
            receipt = row.get("receipt")
            if row["status"] == "PASSED":
                if not _receipt_ok(receipt, baseline):
                    problems.append("unbound-gate-pass")
            elif receipt is not None:
                problems.append("nonpass-gate-receipt")

    venue_rows = plan.get("venues")
    if not isinstance(venue_rows, list) or len(venue_rows) != len(VENUES):
        problems.append("venue-inventory")
    else:
        ids = [row.get("id") if isinstance(row, dict) else None for row in venue_rows]
        if not all(isinstance(item, str) for item in ids) or len(ids) != len(set(ids)) or set(ids) != set(VENUES):
            problems.append("venue-identity")
        for row in venue_rows:
            if not isinstance(row, dict):
                problems.append("venue-shape")
                continue
            if not isinstance(row.get("id"), str) or row.get("kind") != VENUES.get(row["id"]):
                problems.append("venue-kind")
            if not isinstance(row.get("status"), str) or row.get("status") not in STATES:
                problems.append("venue-status")
            dev = row.get("device_capabilities")
            if not isinstance(dev, dict) or set(dev) != DEVICES:
                problems.append("device-inventory")
            elif any(v not in ("UNKNOWN", "UNSUPPORTED") for v in dev.values()):
                # Actual capability observations live in separately reviewed evidence,
                # never asserted by a synthetic planning template.
                problems.append("ungrounded-device-capability")
            if row.get("status") == "PASSED" and not _receipt_ok(row.get("receipt"), baseline):
                problems.append("unbound-venue-pass")
            if row.get("status") != "PASSED" and row.get("receipt") is not None:
                problems.append("nonpass-venue-receipt")
            if not isinstance(row.get("acceptance"), list) or not row["acceptance"]:
                problems.append("missing-venue-acceptance")
            if row.get("kind") == "physical" and row.get("status") == "PASSED":
                problems.append("unapproved-physical-pass")
    return sorted(set(problems))


def _receipt_ok(receipt, baseline):
    return (
        isinstance(receipt, dict)
        and set(receipt) == {"reference_source_sha", "executor", "evidence_sha256"}
        and receipt.get("reference_source_sha") == baseline
        and isinstance(receipt.get("executor"), str)
        and 1 <= len(receipt["executor"]) <= 128
        and isinstance(receipt.get("evidence_sha256"), str)
        and SHA256.fullmatch(receipt["evidence_sha256"]) is not None
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("--require-ready", action="store_true")
    args = parser.parse_args()
    try:
        with args.plan.open("r", encoding="utf-8") as handle:
            plan = json.load(handle)
    except (OSError, ValueError):
        print("VENUE_PLAN invalid: unreadable-or-invalid-json")
        return 2
    errors = validate(plan)
    if errors:
        print("VENUE_PLAN invalid: " + ",".join(errors))
        return 2
    if args.require_ready:
        # By design, no untrusted planning file is an independent reviewer.
        print("VENUE_PLAN blocked: independent-authority-and-hardware-evidence-required")
        return 3
    print("VENUE_PLAN valid-draft: NOT_READY_FOR_HARDWARE_TEST")
    return 0


if __name__ == "__main__":
    sys.exit(main())

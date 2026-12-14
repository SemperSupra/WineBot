"""Offline hardware gate receipt consistency check; never authorizes publication.

The review ledger digest must come from an independent trusted authority.
A digest supplied by the submitter is NOT a trust anchor. This tool checks
consistency only: it neither verifies CI via GitHub nor establishes reviewer
identity, security clearance, or authority to release. Publication stays closed.
"""
import argparse
import hashlib
import hmac
import json
import re
from pathlib import Path

GATES = frozenset({
    "immutable_images", "wine_recovery_soak", "layer_state_restore",
    "real_app_game", "installer_replay", "control_accessibility",
    "security_supply_chain", "hardware_test_manifest",
})
LIMIT = 65536


class InvalidReview(ValueError):
    """A fixed, public-safe error category."""


def require(condition, reason):
    if not condition:
        raise InvalidReview(reason)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate_json_key")
        result[key] = value
    return result


def read_json(path):
    with Path(path).open("rb") as stream:
        data = stream.read(LIMIT + 1)
    require(len(data) <= LIMIT, "oversize")
    return data


def decode(data):
    require(len(data) <= LIMIT, "oversize")
    return json.loads(data, object_pairs_hook=unique_object)


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def is_digest(value):
    return isinstance(value, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", value)


def exact_keys(value, keys):
    return isinstance(value, dict) and set(value) == set(keys)


def positive_int(value):
    return type(value) is int and value > 0


def validate(ledger_bytes, receipts_bytes, trusted_ledger_digest, source,
             runtime, instrumented, app_manifest):
    require(is_digest(trusted_ledger_digest), "missing_review_anchor")
    require(hmac.compare_digest(digest(ledger_bytes), trusted_ledger_digest),
            "untrusted_review_ledger")
    require(isinstance(source, str) and re.fullmatch(r"[0-9a-f]{40}", source),
            "invalid_source")
    require(all(is_digest(item) for item in (runtime, instrumented, app_manifest))
            and runtime != instrumented, "invalid_subject")
    subjects = {"runtime_image_id": runtime, "instrumented_image_id": instrumented,
                "app_manifest_sha256": app_manifest}
    ledger = decode(ledger_bytes)
    require(exact_keys(ledger, {"schema", "source", "subjects", "gate_receipts",
                                "security_review"}), "invalid_ledger")
    require(ledger["schema"] == "winebot.hardware-review-ledger/1", "schema")
    require(ledger["source"] == source and ledger["subjects"] == subjects,
            "stale_review")
    require(ledger["security_review"] == "approved", "security_hold")
    approved = ledger["gate_receipts"]
    require(exact_keys(approved, GATES) and all(is_digest(v) for v in approved.values()),
            "incomplete_review")
    require(len(set(approved.values())) == len(GATES), "duplicate_review_receipt")
    receipts = decode(receipts_bytes)
    require(isinstance(receipts, list) and len(receipts) == len(GATES),
            "incomplete_receipts")
    seen = set()
    for record in receipts:
        require(exact_keys(record, {"schema", "gate", "source", "subjects", "result",
                                    "evidence_class", "run_id", "job_id",
                                    "evidence_sha256"}), "invalid_receipt")
        gate = record["gate"]
        require(isinstance(gate, str) and gate in GATES and gate not in seen,
                "unknown_or_duplicate_gate")
        seen.add(gate)
        require(record["schema"] == "winebot.hardware-gate-receipt/1", "schema")
        require(record["source"] == source and record["subjects"] == subjects,
                "stale_receipt")
        require(record["result"] == "pass", "gate_not_passed")
        require(record["evidence_class"] in ("PRODUCT_QUALIFICATION",
                                             "RELEASE_QUALIFICATION"),
                "insufficient_evidence_class")
        require(positive_int(record["run_id"]) and positive_int(record["job_id"])
                and is_digest(record["evidence_sha256"]), "invalid_evidence_identity")
        canonical = json.dumps(record, sort_keys=True, separators=(",", ":"),
                               ensure_ascii=True).encode("ascii")
        require(hmac.compare_digest(digest(canonical), approved[gate]),
                "unreviewed_receipt")
    require(seen == GATES, "incomplete_receipts")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("ledger", "receipts", "trusted-ledger-digest", "source",
                 "runtime", "instrumented", "app-manifest"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    try:
        validate(read_json(args.ledger), read_json(args.receipts),
                 args.trusted_ledger_digest, args.source, args.runtime,
                 args.instrumented, args.app_manifest)
    except InvalidReview as exc:
        print("HARDWARE_REVIEW_CONSISTENCY result=fail reason=" + str(exc))
        return 1
    except (OSError, ValueError, TypeError, RecursionError):
        print("HARDWARE_REVIEW_CONSISTENCY result=fail reason=invalid_input")
        return 1
    print("HARDWARE_REVIEW_CONSISTENCY result=pass publication=blocked")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

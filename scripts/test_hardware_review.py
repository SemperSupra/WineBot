"""Synthetic negative and positive consistency fixtures, not product proof."""
import copy
import json
import unittest

import hardware_review as review


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


class ReviewTest(unittest.TestCase):
    def setUp(self):
        self.source = "a" * 40
        self.runtime = "sha256:" + "b" * 64
        self.instrumented = "sha256:" + "c" * 64
        self.app = "sha256:" + "d" * 64
        self.subjects = {"runtime_image_id": self.runtime,
                         "instrumented_image_id": self.instrumented,
                         "app_manifest_sha256": self.app}
        self.receipts = [
            {"schema": "winebot.hardware-gate-receipt/1", "gate": gate,
             "source": self.source, "subjects": copy.deepcopy(self.subjects),
             "result": "pass", "evidence_class": "PRODUCT_QUALIFICATION",
             "run_id": i + 1, "job_id": i + 101, "evidence_sha256": self.app}
            for i, gate in enumerate(sorted(review.GATES))
        ]
        self.ledger = {"schema": "winebot.hardware-review-ledger/1",
                       "source": self.source, "subjects": self.subjects,
                       "security_review": "approved",
                       "gate_receipts": {r["gate"]: review.digest(encode(r))
                                         for r in self.receipts}}
        self.anchor = review.digest(encode(self.ledger))

    def check(self):
        review.validate(encode(self.ledger), encode(self.receipts), self.anchor,
                        self.source, self.runtime, self.instrumented, self.app)

    def reanchor(self):
        self.anchor = review.digest(encode(self.ledger))

    def reject(self, reason):
        with self.assertRaisesRegex(review.InvalidReview, "^" + reason + "$"):
            self.check()

    def test_complete_synthetic_review_consistency(self):
        self.check()

    def test_missing_anchor(self):
        self.anchor = ""
        self.reject("missing_review_anchor")

    def test_untrusted_ledger(self):
        self.ledger["security_review"] = "pending"
        self.reject("untrusted_review_ledger")

    def test_security_hold_even_with_matching_anchor(self):
        self.ledger["security_review"] = "pending"
        self.reanchor()
        self.reject("security_hold")

    def test_stale_source(self):
        self.source = "e" * 40
        self.reject("stale_review")

    def test_other_image(self):
        self.runtime = "sha256:" + "f" * 64
        self.reject("stale_review")

    def test_missing_gate(self):
        self.receipts.pop()
        self.reject("incomplete_receipts")

    def test_duplicate_gate(self):
        self.receipts[-1] = self.receipts[0]
        self.reject("unknown_or_duplicate_gate")

    def test_synthetic_evidence_not_admissible(self):
        self.receipts[0]["evidence_class"] = "MOCKED_BEHAVIOR"
        self.reject("insufficient_evidence_class")

    def test_failed_receipt(self):
        self.receipts[0]["result"] = "fail"
        self.reject("gate_not_passed")

    def test_mismatched_receipt_subject(self):
        self.receipts[0]["subjects"]["runtime_image_id"] = self.app
        self.reject("stale_receipt")

    def test_unreviewed_receipt(self):
        self.receipts[0]["job_id"] = 9999
        self.reject("unreviewed_receipt")

    def test_duplicate_json_keys(self):
        with self.assertRaisesRegex(review.InvalidReview, "duplicate_json_key"):
            review.decode(b'{"schema":1,"schema":2}')

    def test_bool_not_job_id(self):
        self.receipts[0]["job_id"] = True
        self.reject("invalid_evidence_identity")


if __name__ == "__main__":
    unittest.main()

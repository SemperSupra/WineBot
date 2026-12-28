"""Exercise the actual candidate receipt validator without Docker or network."""

import contextlib
import copy
import io
import json
import os
import re
import runpy
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VALIDATOR = runpy.run_path(str(ROOT / "scripts/ci/validate-candidate-receipt.py"))
PRODUCER = (ROOT / "scripts/ci/qualify-candidate-images.sh").read_text()
CHECKS = json.loads(re.search(
    r'"checks":(\[[^\n]*?\]),"wininspect_provider_bundled"', PRODUCER
).group(1))
ARGS = ["a" * 40, "sha256:" + "b" * 64, "sha256:" + "c" * 64, "100", "101", "123", "2"]


def fixture():
    return {
        "schema": "winebot.candidate-images/1",
        "qualification": "pass",
        "source_revision": ARGS[0],
        "envelope": "single-operator-disposable-linux-oci",
        "hosted_runner": "ubuntu-24.04",
        "run_id": ARGS[5],
        "run_attempt": ARGS[6],
        "images": [
            {"mode": "runtime", "local_image_id": ARGS[1], "bytes": 100},
            {"mode": "instrumented", "local_image_id": ARGS[2], "bytes": 101},
        ],
        "checks": CHECKS.copy(),
        "wininspect_provider_bundled": False,
        "hostile_actor_containment_qualified": False,
        "physical_hardware_qualified": False,
    }


class CandidateReceiptTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "qualification.json"

    def run_validator(self, args=ARGS, path=None):
        output = io.StringIO()
        errors = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            result = VALIDATOR["main"](args, self.path if path is None else path)
        return result, output.getvalue(), errors.getvalue()

    def check_refused(self, report, reason, args=ARGS):
        self.path.write_text(json.dumps(report))
        self.check_path_refused(reason, args)

    def check_path_refused(self, reason, args=ARGS, path=None):
        result, output, errors = self.run_validator(args, path)
        self.assertEqual(result, 1)
        self.assertEqual(output, "")
        self.assertEqual(errors, f"WINE11_CANDIDATE stage=receipt_custody result=fail reason={reason}\n")

    def test_exact_producer_check_contract(self):
        self.assertEqual(VALIDATOR["REQUIRED_CHECKS"], set(CHECKS))

    def test_only_declared_public_data(self):
        report = fixture()
        report["extra"] = "unused"
        self.check_refused(report, "unexpected_field")
        report = fixture()
        report["images"][1]["extra"] = "unused"
        self.check_refused(report, "image_fields")
        report = fixture()
        report["checks"].append("undeclared")
        self.check_refused(report, "unexpected_check")

    def test_valid(self):
        self.path.write_text(json.dumps(fixture()))
        self.assertEqual(self.run_validator(), (
            0, "WINE11_CANDIDATE stage=receipt_custody result=pass\n", ""
        ))

    def test_exact_run_attempt_and_candidate_identity(self):
        for field, value, reason in [
            ("run_id", "124", "run_mismatch"),
            ("run_attempt", "3", "attempt_mismatch"),
            ("run_id", 123, "run_mismatch"),
            ("source_revision", "d" * 40, "source_mismatch"),
            ("schema", "unexpected", "schema"),
            ("qualification", "fail", "qualification"),
            ("envelope", "unexpected", "envelope"),
            ("hosted_runner", "unexpected", "runner"),
        ]:
            with self.subTest(field=field, value=value):
                report = fixture()
                report[field] = value
                self.check_refused(report, reason)

    def test_missing_fields(self):
        for field, reason in [
            ("run_id", "run_mismatch"),
            ("run_attempt", "attempt_mismatch"),
            ("checks", "checks_type"),
            ("images", "images"),
            ("hosted_runner", "runner"),
        ]:
            with self.subTest(field=field):
                report = fixture()
                del report[field]
                self.check_refused(report, reason)

    def test_every_mandatory_check_required(self):
        for check in CHECKS:
            with self.subTest(check=check):
                report = fixture()
                report["checks"].remove(check)
                self.check_refused(report, "mandatory_check_missing")

    def test_check_values_and_duplicates(self):
        report = fixture()
        report["checks"].append(CHECKS[0])
        self.check_refused(report, "duplicate_check")
        report = fixture()
        report["checks"].append(42)
        self.check_refused(report, "check_type")

    def test_image_modes_ids_and_sizes(self):
        for field, value, reason in [
            ("mode", "instrumented", "image_mismatch"),
            ("mode", [], "image_mode"),
            ("local_image_id", "sha256:" + "d" * 64, "image_mismatch"),
            ("bytes", "100", "size_mismatch"),
            ("bytes", 101, "size_mismatch"),
            ("bytes", True, "size_mismatch"),
        ]:
            with self.subTest(field=field, value=value):
                report = fixture()
                report["images"][0][field] = value
                self.check_refused(report, reason)

    def test_duplicate_image_mode_and_cli_identity(self):
        report = fixture()
        report["images"][1] = copy.deepcopy(report["images"][0])
        self.check_refused(report, "duplicate_image_mode")
        args = ARGS.copy()
        args[2] = args[1]
        self.check_refused(fixture(), "duplicate_image_identity", args)

    def test_scope_claims_are_exact_false(self):
        for field, reason in [
            ("wininspect_provider_bundled", "provider_boundary"),
            ("hostile_actor_containment_qualified", "containment_boundary"),
            ("physical_hardware_qualified", "hardware_boundary"),
        ]:
            for value in (True, 0, None):
                with self.subTest(field=field, value=value):
                    report = fixture()
                    report[field] = value
                    self.check_refused(report, reason)

    def test_invalid_cli_arguments(self):
        self.check_refused(fixture(), "argument_count", ARGS[:-1])
        for offset, value, reason in [
            (0, "wrong", "source_argument"),
            (1, "wrong", "image_argument"),
            (3, "-1", "size_argument"),
            (5, "", "run_argument"),
            (6, "0", "attempt_argument"),
        ]:
            with self.subTest(offset=offset):
                args = ARGS.copy()
                args[offset] = value
                self.check_refused(fixture(), reason, args)

    def test_duplicate_json_keys(self):
        raw = json.dumps(fixture())
        self.path.write_text(raw[:-1] + ', "qualification":"pass"}')
        self.check_path_refused("duplicate_key")
        self.path.write_text(raw.replace('"bytes": 100', '"bytes": 100, "bytes": 100'))
        self.check_path_refused("duplicate_key")

    def test_invalid_json_and_nonfinite_value(self):
        self.path.write_text("{unclosed")
        self.check_path_refused("unreadable_receipt")
        self.path.write_text(json.dumps(fixture())[:-1] + ', "x": NaN}')
        self.check_path_refused("nonfinite_number")
        self.path.write_bytes(b"\xff")
        self.check_path_refused("unreadable_receipt")
        self.path.write_text("[]")
        self.check_path_refused("receipt_type")

    def test_bounded_file_and_no_symlink(self):
        self.path.write_bytes(b" " * 65537)
        self.check_path_refused("receipt_too_large")
        self.path.write_text(json.dumps(fixture()))
        link = self.path.with_name("link")
        link.symlink_to(self.path)
        self.check_path_refused("unreadable_receipt", path=link)
        fifo = self.path.with_name("fifo")
        os.mkfifo(fifo)
        self.check_path_refused("nonregular_receipt", path=fifo)
        self.check_path_refused("nonregular_receipt", path=self.path.parent)


if __name__ == "__main__":
    unittest.main()

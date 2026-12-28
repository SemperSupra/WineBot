"""Offline admission and frozen deployment receipt controls; no Docker or network."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class PublishedDeploymentReceiptTests(unittest.TestCase):
    def test_exact_harness_parser_and_reporter(self):
        harness = (
            Path(__file__).resolve().parents[1]
            / "scripts/ci/qualify-published-candidates.sh"
        ).read_text(encoding="utf-8")
        emit_start = (
            '        if python3 -E - "$source_sha" "$publication_sha256" '
            '"$runtime_image" "$instrumented_image" "$GITHUB_RUN_ID" '
            '"$GITHUB_RUN_ATTEMPT" <<\'PY\'\n'
        )
        admit_start = (
            'if ! python3 -E - "$source_sha" >"$work/subjects" '
            '2>"$work/receipt.log" <<\'PY\'\n'
        )
        emit = harness.split(emit_start, 1)[1].split("\nPY\n", 1)[0]
        admit = harness.split(admit_start, 1)[1].split("\nPY\n", 1)[0]
        preflight = harness.split(
            "# Existing receipts must not silently survive a new qualification attempt.\n",
            1,
        )[1].split("\nlauncher=", 1)[0]

        source_sha = "1" * 40
        runtime = "ghcr.io/sempersupra/winebot@sha256:" + "2" * 64
        instrumented = "ghcr.io/sempersupra/winebot@sha256:" + "3" * 64
        run_id, run_attempt = "123456", "2"
        base = {
            "schema": "winebot.candidate-publication/1",
            "source_revision": source_sha,
            "repository": "ghcr.io/sempersupra/winebot",
            "runtime": runtime,
            "instrumented": instrumented,
            "public_pull_verified": {
                "runtime": True,
                "instrumented": "not-verified",
            },
            "pulled_identity_verified": True,
            "signatures_verified": True,
            "sbom_attestations_verified": True,
            "stable_promoted": False,
        }
        valid = json.dumps(base).encode("utf-8")

        def receipt(**changes):
            return json.dumps(dict(base, **changes)).encode("utf-8")

        bad = {
            "wrong_source": receipt(source_revision="4" * 40),
            "wrong_schema": receipt(schema="winebot.candidate-publication/2"),
            "false_signatures": receipt(signatures_verified=False),
            "same_manifest": receipt(instrumented=runtime),
            "wrong_registry": receipt(
                instrumented="ghcr.io/other/test@sha256:" + "3" * 64
            ),
            "wrong_repository": receipt(repository="ghcr.io/other/test"),
            "duplicate_top": valid.replace(
                b'"signatures_verified": true',
                b'"signatures_verified": false, "signatures_verified": true',
            ),
            "duplicate_nested": valid.replace(
                b'"runtime": true', b'"runtime": false, "runtime": true'
            ),
            "nonbool_identity": receipt(pulled_identity_verified=1),
            "wrong_public_pull": receipt(
                public_pull_verified={"runtime": False, "instrumented": True}
            ),
            "extra_public_pull": receipt(
                public_pull_verified={
                    "runtime": True,
                    "instrumented": True,
                    "typo": True,
                }
            ),
            "stable_promoted": receipt(stable_promoted=True),
            "unexpected_field": receipt(typo=True),
            "missing_key": json.dumps(
                {key: value for key, value in base.items() if key != "public_pull_verified"}
            ).encode("utf-8"),
            "empty": b"",
            "unterminated": valid[:-1],
            "oversized": valid + b" " * 65537,
            "bad_utf8": b"\xff",
            "array": b"[]",
            "null_image": receipt(runtime=None),
        }

        for options in (("-E",), ("-E", "-O")):
            with self.subTest(options=options), tempfile.TemporaryDirectory() as work:
                directory = Path(work) / "artifacts/candidate-images"
                directory.mkdir(parents=True)
                publication = directory / "publication.json"
                deployment = directory / "deployment.json"

                def run(code, *args, interpreter_options=options):
                    return subprocess.run(
                        [sys.executable, *interpreter_options, "-c", code, *args],
                        cwd=work,
                        capture_output=True,
                        text=True,
                        timeout=5,
                        check=False,
                    )

                def preflight_receipt():
                    return subprocess.run(
                        ["bash", "-euc", "fail() { exit 7; }; " + preflight],
                        cwd=work,
                        capture_output=True,
                        text=True,
                        timeout=5,
                        check=False,
                    )

                self.assertEqual(preflight_receipt().returncode, 0)
                deployment.write_bytes(b"stale")
                self.assertEqual(preflight_receipt().returncode, 7)
                self.assertEqual(deployment.read_bytes(), b"stale")
                deployment.unlink()
                deployment.symlink_to(directory / "dangling")
                self.assertEqual(preflight_receipt().returncode, 7)
                self.assertTrue(deployment.is_symlink())
                deployment.unlink()
                target = directory / "old"
                target.write_bytes(b"old")
                deployment.symlink_to(target)
                self.assertEqual(preflight_receipt().returncode, 7)
                self.assertEqual(target.read_bytes(), b"old")
                deployment.unlink()

                publication.write_bytes(valid)
                good = run(admit, source_sha)
                expected = [
                    hashlib.sha256(valid).hexdigest(),
                    runtime,
                    instrumented,
                ]
                self.assertEqual(good.returncode, 0, good.stderr)
                self.assertEqual(good.stdout.splitlines(), expected)

                for name, data in bad.items():
                    with self.subTest(case=name):
                        publication.write_bytes(data)
                        result = run(admit, source_sha)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertEqual(result.stdout, "")

                publication.unlink()
                target = directory / "target.json"
                target.write_bytes(valid)
                publication.symlink_to(target)
                result = run(admit, source_sha)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                publication.unlink()
                os.mkfifo(publication)
                result = run(admit, source_sha)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                publication.unlink()
                result = run(admit, source_sha)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                publication.write_bytes(valid)
                result = run(admit, "short-source")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")

                # Changing publication.json after admission cannot switch the
                # frozen digest pair; an existing deployment remains untouched.
                publication.write_bytes(
                    receipt(runtime="ghcr.io/sempersupra/winebot@sha256:" + "9" * 64)
                )
                result = run(emit, source_sha, *expected, run_id, run_attempt)
                self.assertEqual(result.returncode, 0, result.stderr)
                output_bytes = deployment.read_bytes()
                report = json.loads(output_bytes)
                self.assertEqual(
                    (
                        report["source_revision"],
                        report["publication_receipt_sha256"],
                        report["runtime"],
                        report["instrumented"],
                    ),
                    (source_sha, *expected),
                )
                self.assertIs(report["physical_hardware_qualified"], False)
                self.assertEqual(report["run_id"], run_id)
                self.assertEqual(report["run_attempt"], run_attempt)
                result = run(emit, source_sha, *expected, run_id, run_attempt)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(deployment.read_bytes(), output_bytes)
                deployment.unlink()

                result = run(
                    emit, source_sha, expected[0], runtime, runtime, run_id, run_attempt
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(deployment.exists())

                for bad_id, bad_attempt in (
                    ("x", run_attempt),
                    ("1" * 21, run_attempt),
                    (run_id, "abc"),
                    (run_id, "1" * 7),
                ):
                    result = run(emit, source_sha, *expected, bad_id, bad_attempt)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(deployment.exists())


if __name__ == "__main__":
    unittest.main()

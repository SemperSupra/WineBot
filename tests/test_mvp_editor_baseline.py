"""Check the real editor producer and broker use the same exact baseline."""

import ast
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class EditorBaselineTests(unittest.TestCase):
    def test_exact_producer_and_broker_agree(self):
        producer = (ROOT / "scripts/ci/qualify-mvp-windows-workloads.sh").read_text(
            encoding="utf-8"
        )
        start = "    if cmp -s /userdata/ic1-editor.txt "
        self.assertEqual(producer.count(start), 1)
        # Execute the actual admission predicate; substitute only the fixture path.
        shell = start + producer.split(start, 1)[1].split("\n    fi", 1)[0] + "\n    fi\nexit 1"
        self.assertEqual(shell.count("/userdata/ic1-editor.txt"), 2)
        shell = shell.replace("/userdata/ic1-editor.txt", '"$1"')

        consumer = (ROOT / "scripts/ci/qualify-mvp-broker-real-keyboard.py").read_text(
            encoding="utf-8"
        )
        node = next(
            item for item in ast.parse(consumer).body
            if isinstance(item, ast.FunctionDef) and item.name == "exact_append"
        )
        namespace = {}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "<exact_append>", "exec"), namespace)
        baseline = b"ic1-before\nIC1-APP-INPUT-PROOF"
        cases = [
            (baseline, True),
            (baseline.replace(b"\n", b"\r\n"), True),
            (b"wrong\nIC1-APP-INPUT-PROOF", False),
            (baseline + b"\n", False),
            (baseline + b"IC1-APP-INPUT-PROOF", False),
            (b"ic1-before\n", False),
            (b"", False),
            (b"\xef\xbb\xbf" + baseline, False),
            (baseline + b"\0", False),
        ]
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "proof"
            for data, accepted in cases:
                with self.subTest(data=data):
                    path.write_bytes(data)
                    result = subprocess.run(
                        ["bash", "-euo", "pipefail", "-c",
                         shell, "test", str(path)],
                        capture_output=True, timeout=5, check=False,
                    )
                    self.assertEqual(result.returncode == 0, accepted)
                    self.assertEqual(namespace["exact_append"](data, data, b""), accepted)
            path.unlink()
            result = subprocess.run(
                ["bash", "-euo", "pipefail", "-c",
                 shell, "test", str(path)],
                capture_output=True, timeout=5, check=False,
            )
            self.assertNotEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()

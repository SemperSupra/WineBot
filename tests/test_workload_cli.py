"""Exercise workload receipt boundaries through the real WineBot CLI."""

import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

CLI = Path(__file__).resolve().parents[1] / "scripts/bin/winebotctl"


class WorkloadCliTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.cache = Path(scratch.name) / "cli-cache.json"
        self.effects = effects = []

        class Fixture(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def reply(self, body):
                content = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                work_id = self.headers.get("X-WineBot-Work-ID")
                receipt = {"work_id": work_id, "operation_id": f"fixture-{len(effects) + 1}"}
                effects.append(receipt)
                if work_id == "lost-receipt":
                    self.close_connection = True
                    return
                self.reply(receipt)

            def do_GET(self):
                query = urlsplit(self.path)
                if query.path != "/operations":
                    self.send_error(404)
                    return
                work_id = parse_qs(query.query)["work_id"][0]
                self.reply({"operations": [item for item in effects if item["work_id"] == work_id]})

        server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.base = f"http://127.0.0.1:{server.server_port}"

    def cli(self, work_id, *args):
        return subprocess.run(
            ["bash", str(CLI), "--base-url", self.base, "--cache-file", str(self.cache), "api", *args],
            env={**os.environ, "WINEBOT_WORK_ID": work_id, "WINEBOT_IDEMPOTENT": "1",
                 "WINEBOT_API_TOKEN": "synthetic-fixture-token", "NO_PROXY": "127.0.0.1"},
            capture_output=True, text=True, timeout=10, check=False,
        )

    def submit(self, work_id):
        return self.cli(work_id, "POST", "/fixture", "--json", '{"fixture":true}')

    def test_distinct_work_ids_reach_api_despite_prior_identical_cached_response(self):
        for work_id in ("", "work-one", "work-two"):
            result = self.submit(work_id)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["work_id"], work_id or None)
        self.assertEqual([item["work_id"] for item in self.effects], [None, "work-one", "work-two"])

    def test_lost_reply_is_recovered_by_readback_with_one_observed_submission(self):
        self.assertNotEqual(self.submit("lost-receipt").returncode, 0)
        result = self.cli("", "GET", "/operations?work_id=lost-receipt")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"operations": self.effects})
        self.assertEqual(self.effects, [{"work_id": "lost-receipt", "operation_id": "fixture-1"}])

    def test_invalid_explicit_work_id_is_refused_before_transport(self):
        result = self.submit("invalid work id")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Invalid WINEBOT_WORK_ID", result.stderr)
        self.assertEqual(self.effects, [])

    def test_uncorrelated_requests_reuse_the_legacy_cache(self):
        first, second = self.submit(""), self.submit("")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(json.loads(first.stdout), json.loads(second.stdout))
        self.assertEqual(len(self.effects), 1)

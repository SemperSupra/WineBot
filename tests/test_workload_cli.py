"""Exercise workload receipt boundaries through the real WineBot CLI."""

import hashlib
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
        self.effects = []
        self.attempts = []
        self.policy = {"allow": True}
        self.base = self.fixture_server(self.effects, self.attempts, self.policy)
        self.other_effects = []
        self.other_attempts = []
        self.other = self.fixture_server(
            self.other_effects, self.other_attempts, {"allow": False}
        )

    def fixture_server(self, effects, attempts, policy):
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
                attempts.append(self.path)
                if (not policy["allow"] or
                        self.headers.get("X-API-Key") != "synthetic-fixture-token"):
                    self.send_error(423)
                    return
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
        return f"http://127.0.0.1:{server.server_port}"

    def cli(self, work_id, *args, base=None, token="synthetic-fixture-token", legacy=None):
        env = {**os.environ, "WINEBOT_WORK_ID": work_id,
               "WINEBOT_API_TOKEN": token, "NO_PROXY": "127.0.0.1"}
        env.pop("WINEBOT_IDEMPOTENT", None)
        if legacy is not None:
            env["WINEBOT_IDEMPOTENT"] = legacy
        return subprocess.run(
            ["bash", str(CLI), "--base-url", base or self.base,
             "--cache-file", str(self.cache), "api", *args],
            env=env,
            capture_output=True, text=True, timeout=10, check=False,
        )

    def submit(self, work_id, **kwargs):
        return self.cli(work_id, "POST", "/fixture", "--json", '{"fixture":true}', **kwargs)

    def test_distinct_work_ids_reach_api(self):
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

    def test_each_uncorrelated_invocation_submits_once(self):
        first, second = self.submit(""), self.submit("")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertNotEqual(json.loads(first.stdout), json.loads(second.stdout))
        self.assertEqual(len(self.effects), 2)
        self.assertEqual(len(self.attempts), 2)
        self.assertFalse(self.cache.exists())

    def seed_legacy_receipt(self):
        key = hashlib.sha256(b'POST|/fixture|{"fixture":true}').hexdigest()
        body = json.dumps({"work_id": None, "operation_id": "obsolete"})
        data = json.dumps({"__entries__": {key: {"status": 200, "body": body}}})
        self.cache.write_text(data, encoding="utf-8")
        return data

    def test_old_receipt_does_not_replace_current_endpoint_or_authority(self):
        self.assertEqual(self.submit("").returncode, 0)
        cache_bytes = self.seed_legacy_receipt()
        first = self.submit("", base=self.other)
        second = self.submit("", token="different-synthetic-token")
        self.policy["allow"] = False
        third = self.submit("")
        for result in (first, second, third):
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("HTTP 423", result.stderr)
            self.assertEqual(result.stdout, "")
        self.assertEqual(len(self.effects), 1)
        self.assertEqual(self.other_effects, [])
        self.assertEqual(len(self.attempts), 3)
        self.assertEqual(len(self.other_attempts), 1)
        self.assertEqual(self.cache.read_text(encoding="utf-8"), cache_bytes)

    def test_explicit_legacy_replay_refused_without_transport(self):
        cache_bytes = self.seed_legacy_receipt()
        via_env = self.submit("", legacy="1")
        via_flag = self.cli("", "POST", "/fixture", "--json", '{"fixture":true}',
                            "--idempotent")
        for result in (via_env, via_flag):
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Legacy mutation response caching is unavailable", result.stderr)
            self.assertEqual(result.stdout, "")
        self.assertEqual(self.attempts, [])
        self.assertEqual(self.cache.read_text(encoding="utf-8"), cache_bytes)
        # A correlated call remains a single fresh attempt, not a replay.
        result = self.submit("new-work-id", legacy="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.attempts), 1)
        self.assertEqual(json.loads(result.stdout)["work_id"], "new-work-id")


class ConfigApplyCliTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.attempts = []
        self.reply = 200
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                fixture.attempts.append(self.path)
                if fixture.reply == "lost":
                    self.close_connection = True
                    return
                body = json.dumps({
                    "status": "shutting_down" if fixture.reply == 200 else "refused",
                    "operation_id": "synthetic-shutdown" if fixture.reply == 200 else None,
                }).encode()
                self.send_response(fixture.reply)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{server.server_port}"

    def cli(self, *args, approved=False):
        env = {
            "PATH": os.environ["PATH"], "HOME": str(self.root),
            "WINEBOT_CONFIG_ROOT": str(self.root),
            "WINEBOT_API_TOKEN": "synthetic-fixture-token", "NO_PROXY": "127.0.0.1",
        }
        if approved:
            env["WINEBOT_CONFIRM_SHUTDOWN"] = "YES"
        return subprocess.run(
            ["bash", str(CLI), "--base-url", self.base, "config", "apply", *args],
            env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=10, check=False,
        )

    def test_apply_refuses_unconfirmed_shutdown(self):
        result = self.cli()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("requires confirmation", result.stderr)
        self.assertEqual(self.attempts, [])

    def test_apply_acceptance_is_only_shutdown_receipt(self):
        result = self.cli("--instance", "--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["operation_id"], "synthetic-shutdown")
        self.assertIn("Apply remains unverified", result.stderr)
        self.assertEqual(self.attempts, ["/lifecycle/shutdown"])

    def test_apply_denied_unavailable_and_redirect_are_not_success(self):
        for status in (401, 423, 503, 307):
            with self.subTest(status=status):
                self.reply = status
                self.attempts.clear()
                result = self.cli("--yes")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertIn(f"HTTP {status}", result.stderr)
                self.assertEqual(self.attempts, ["/lifecycle/shutdown"])

    def test_apply_lost_reply_is_unknown_and_not_retried(self):
        self.reply = "lost"
        result = self.cli(approved=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("reconcile", result.stderr)
        self.assertEqual(self.attempts, ["/lifecycle/shutdown"])

    def test_apply_unknown_option_refused_before_transport(self):
        result = self.cli("--not-an-option")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.attempts, [])

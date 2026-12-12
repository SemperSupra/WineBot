"""Synthetic regression tests for the QEMU guest's editor window receipt."""

import io
import unittest
import urllib.error
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

from scripts.rdte import qemu_service_journey as probe

CONTROL = "/sessions/synthetic-session"


def responses(window):
    return [
        (200, {"sessions": [{"active": True, "session_id": "synthetic-session"}]}),
        (200, {"token": "challenge"}),
        (200, {}),
        window,
    ]


class EditorJourneyTests(unittest.TestCase):
    def test_native_window_receipt_drives_targeted_keys(self):
        title = f"{probe.TITLE} - Notepad"
        effect = Mock()
        effect.read_bytes.side_effect = [b"seed\n", probe.TEXT.encode(), probe.TEXT.encode()]
        reply = responses((200, {"status": "ok", "stdout": title + "\r\n"}))
        reply.extend([
            *((200, {"backend": "ahk", "status": "sent", "keys": keys,
                      "trace_id": f"{i:032x}"})
              for i, keys in enumerate(("ctrl+a", probe.TEXT, "ctrl+s"), 1)),
            (200, {"events": [
                {"tool": "ahk_hook", "window_title": title, "event": event,
                 "session_id": "synthetic-session", "source": "windows",
                 "origin": "unknown", "vk": "vk41", "timestamp_epoch_ms": 1000}
                for event in ("keydown", "keyup")
            ] + [
                {"event": "key_sent", "source": "windows", "origin": "agent",
                 "backend": "ahk", "keys": keys, "trace_id": f"{i:032x}",
                 "timestamp_epoch_ms": 1000}
                for i, keys in enumerate(("ctrl+a", probe.TEXT, "ctrl+s"), 1)
            ]}),
            (200, {}),
            (423, None),
        ])
        with patch.object(probe, "request", side_effect=reply) as request, patch.object(
            probe.time, "sleep"
        ), patch.object(probe.time, "time_ns", return_value=1_000_000_000), redirect_stdout(io.StringIO()) as output:
            probe.journey("writer", "observer", effect)

        calls = request.call_args_list
        self.assertEqual([call.args[0] for call in calls[:4]], [
            "/sessions", CONTROL + "/control/challenge", CONTROL + "/control/grant", "/run/ahk",
        ])
        self.assertEqual(calls[3].args[1], "writer")
        self.assertEqual(calls[3].args[2], {"script": probe.VERIFY_EDITOR})
        self.assertNotRegex(calls[3].args[2]["script"], r"(?mi)^\s*Run(?:Wait)?\s*,")
        self.assertEqual([call.args[2] for call in calls[4:7]], [
            {"keys": key, "window_title": title, "backend": "ahk"}
            for key in ("ctrl+a", probe.TEXT, "ctrl+s")
        ])
        self.assertEqual(calls[7].args[0],
                         "/input/events?source=windows&limit=200&session_id=synthetic-session&since_epoch_ms=1000")
        self.assertEqual(output.getvalue().splitlines()[:4], [
            "WB_SERVICE_API_STAGE lease", "WB_SERVICE_API_STAGE window",
            "WB_SERVICE_API_STAGE window_verified", "WB_SERVICE_API_STAGE keyboard",
        ])

    def test_failed_or_unexpected_window_never_sends_input(self):
        for window, reason in (
            ((200, {"status": "failed", "exit_code": 42}), "editor_window_timeout"),
            ((200, {"status": "failed", "exit_code": 43}), "editor_title_ambiguous"),
            ((200, {"status": "failed", "exit_code": 44}), "editor_identity_mismatch"),
            ((200, {"status": "failed", "exit_code": 45}), "editor_title_unexpected"),
            ((401, None), "editor_api_auth_rejected"),
            ((403, None), "editor_api_auth_rejected"),
            ((404, None), "editor_api_route_unavailable"),
            ((409, None), "editor_api_preflight_failed"),
            ((422, None), "editor_api_request_rejected"),
            ((423, None), "editor_api_policy_denied"),
            ((500, None), "editor_api_server_error"),
            ((503, None), "editor_api_unavailable"),
            ((302, None), "editor_api_unexpected_status"),
            ((200, {"status": "failed", "exit_code": -9}), "editor_process_signaled"),
            ((200, {"status": "failed", "exit_code": 2, "stderr": "PRIVATE"}), "editor_process_nonzero"),
            ((200, {"status": "failed", "exit_code": None, "stderr": "timeout"}), "editor_process_timeout"),
            ((200, {"status": "failed", "stderr": "command not found"}), "editor_process_unavailable"),
            ((200, {"status": "failed", "stderr": "timeout PRIVATE"}), "editor_process_failure_unknown"),
            ((200, {"status": "ok", "stdout": f"{probe.TITLE}\nPRIVATE"}), "editor_title_unexpected"),
            ((200, "PRIVATE"), "editor_receipt_malformed"),
            (ValueError("PRIVATE"), "editor_receipt_malformed"),
            (TimeoutError("PRIVATE"), "editor_client_timeout"),
            (urllib.error.URLError(TimeoutError("PRIVATE")), "editor_client_timeout"),
            (urllib.error.URLError("PRIVATE"), "editor_client_transport_failed"),
        ):
            with self.subTest(reason=reason):
                effect = Mock()
                effect.read_bytes.return_value = b"seed\n"
                with patch.object(probe, "request", side_effect=responses(window)) as request, patch.object(
                    probe.time, "sleep"
                ), redirect_stdout(io.StringIO()) as output, self.assertRaises(ValueError):
                    probe.journey("writer", "observer", effect)

                self.assertEqual(request.call_count, 4)
                self.assertTrue(output.getvalue().endswith(f"WB_SERVICE_DIAGNOSTIC {reason}\n"))
                self.assertNotIn("PRIVATE", output.getvalue())


if __name__ == "__main__":
    unittest.main()

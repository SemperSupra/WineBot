"""Synthetic regression tests for the QEMU guest's editor window receipt."""

import io
import socketserver
import threading
import time
import unittest
import urllib.error
from contextlib import contextmanager, redirect_stdout, suppress
from unittest.mock import Mock, patch

from scripts.rdte import qemu_service_journey as probe

SESSION = "synthetic-session"
CONTROL = f"/sessions/{SESSION}"
SESSION_DIR = f"/artifacts/sessions/{SESSION}"
KEYS = ("ctrl+a", probe.TEXT, "ctrl+s")


def responses(window):
    return [
        (200, {"sessions": [{"active": True, "session_id": SESSION}]}),
        (200, {"token": "challenge"}),
        (200, {}),
        window,
    ]


def key_reply(index, keys):
    return (200, {"backend": "ahk", "status": "sent", "keys": keys, "trace_id": f"{index:032x}"})


def events_reply(title, receipts, sample_ms, api_ms, vk):
    return (200, {"events": [
        {"tool": "ahk_hook", "window_title": title, "event": event,
         "session_id": SESSION, "source": "windows", "origin": "unknown",
         "vk": vk, "timestamp_epoch_ms": sample_ms}
        for event in ("keydown", "keyup")
    ] + [
        {"event": "key_sent", "source": "windows", "origin": "agent",
         "backend": "ahk", "keys": keys, "trace_id": f"{index:032x}", "timestamp_epoch_ms": api_ms}
        for index, keys in receipts
    ]})


def sampler_replies():
    initial = {"session_dir": SESSION_DIR, "pid": 30, "running": True, "state": "running", "backend": "ahk"}
    stopped = (200, initial | {"running": False, "state": "stopped"})
    return [
        (200, initial), (403, None), (200, initial),
        (200, {"status": "stopped", "session_dir": SESSION_DIR}),
        stopped, (403, None), stopped,
        (200, {"status": "started", "pid": 31, "backend": "ahk", "session_dir": SESSION_DIR}),
        (200, initial | {"pid": 31}),
    ]


def pointer_reply(sample_ms, session=SESSION):
    return (200, {"events": [
        {"tool": "ahk_hook", "event": "mouse_move", "session_id": session,
         "source": "windows", "origin": "unknown", "timestamp_epoch_ms": sample_ms},
    ]})


def verify_observation_once(predicate, _seconds):
    if not predicate(time.monotonic() + _seconds):
        raise probe.ConditionDeadline("synthetic event missing")


class LoopbackTransportTests(unittest.TestCase):
    @contextmanager
    def endpoint(self, reply):
        requests = []

        class Fixture(socketserver.StreamRequestHandler):
            def handle(self):
                self.request.settimeout(2)
                start = self.rfile.readline()
                length = 0
                while header := self.rfile.readline().strip():
                    if header.lower().startswith(b"content-length:"):
                        length = int(header.partition(b":")[2])
                requests.append((start, self.rfile.read(length)))
                with suppress(ConnectionError):
                    reply(self.wfile)

        with socketserver.TCPServer(("127.0.0.1", 0), Fixture) as server:
            server.timeout = 2
            runner = threading.Thread(target=server.handle_request)
            runner.start()
            try:
                with patch.object(probe, "API_PORT", server.server_address[1]):
                    yield requests
            finally:
                runner.join(3)
                self.assertFalse(runner.is_alive())

    def test_trickling_headers_and_body_cannot_exceed_an_absolute_deadline(self):
        payload = b'{"ok":true}' + b" " * 60
        prefix = b"HTTP/1.1 200 OK\r\n"
        headers = f"Content-Length: {len(payload)}\r\n\r\n".encode()
        for trickle_headers in (True, False):
            def reply(stream, *, trickle_headers=trickle_headers):
                # Byte progress would repeatedly refresh an inactivity timeout.
                stream.write(prefix + (b"X-Test: " if trickle_headers else headers))
                for byte in (b"x" * 70 if trickle_headers else payload):
                    stream.write(bytes([byte]))
                    time.sleep(0.025)
                if trickle_headers:
                    stream.write(b"\r\n" + headers + payload)

            with self.subTest(trickle_headers=trickle_headers), self.endpoint(reply) as requests:
                started = time.monotonic()
                with self.assertRaises(probe.ObservationDeadline):
                    probe.request("/fixture", "fixture-token", {"fixture": True},
                                  timeout=2, deadline=started + 0.25)
                self.assertLess(time.monotonic() - started, 1)
            self.assertEqual(requests, [(b"POST /fixture HTTP/1.1\r\n", b'{"fixture": true}')])

    def test_timely_status_and_json_are_preserved_without_redirects(self):
        for status, headers, payload, expected in (
            (200, b"", b'{"ok":true}', {"ok": True}),
            (403, b"", b"fixture refusal", None),
            (423, b"", b"fixture policy", None),
            (302, b"Location: http://127.0.0.1:9/no-retry\r\n", b"fixture redirect", None),
        ):
            response = (f"HTTP/1.1 {status} Fixture\r\nContent-Length: {len(payload)}\r\n".encode()
                        + headers + b"\r\n" + payload)

            def reply(stream, *, response=response):
                stream.write(response)

            with self.subTest(status=status), self.endpoint(reply) as requests:
                self.assertEqual(probe.request("/fixture", "fixture-token", timeout=1), (status, expected))
            self.assertEqual(requests, [(b"GET /fixture HTTP/1.1\r\n", b"")])


    def test_only_exact_keyboard_target_refusal_is_projected(self):
        exact = b'{"detail":"Key injection failed: ahk_target_unresolved_or_inactive"}'
        for path, body, payload, expected in (
            ("/input/key", {}, exact, "keyboard_target_unresolved_or_inactive"),
            ("/input/key", {}, exact + b" " * 4097, None),
            ("/input/key", {}, exact.replace(b'"}', b' private"}'), None),
            ("/input/key", {}, b'{"detail":"private-value"}', None),
            ("/input/key", {}, b'invalid json', None),
            ("/input/key", {}, b'{"detail":["private-value"]}', None),
            ("/other", {}, exact, None),
            ("/input/key", None, exact, None),
        ):
            response = (f"HTTP/1.1 500 Fixture\r\nContent-Length: {len(payload)}\r\n\r\n".encode()
                        + payload)

            def reply(stream, *, response=response):
                stream.write(response)

            with self.subTest(path=path, expected=expected), self.endpoint(reply) as requests:
                self.assertEqual(probe.request(path, "fixture-token", body, timeout=1),
                                 (500, expected))
            self.assertEqual(len(requests), 1)


class EditorJourneyTests(unittest.TestCase):
    def test_positive_condition_at_or_after_deadline_is_refused(self):
        for end in (112, 113):
            predicate = Mock(return_value="observed")
            with (
                self.subTest(end=end),
                patch.object(probe.time, "monotonic", side_effect=[100, 100, end]),
                self.assertRaises(probe.ObservationDeadline),
            ):
                probe.wait_for(predicate, 12)
            predicate.assert_called_once_with(112)

    def test_positive_condition_before_deadline_qualifies(self):
        predicate = Mock(return_value="observed")
        with patch.object(probe.time, "monotonic", side_effect=[100, 100, 111.999]):
            self.assertEqual(probe.wait_for(predicate, 12), "observed")
        predicate.assert_called_once_with(112)

    def test_keyboard_failure_projection_is_fixed_and_never_retries(self):
        cases = (
            ((423, None), "keyboard_policy_denied", ValueError),
            ((403, None), "keyboard_auth_denied", ValueError),
            ((500, None), "keyboard_server_error", ValueError),
            ((500, "keyboard_target_unresolved_or_inactive"), "keyboard_target_unresolved_or_inactive", ValueError),
            ((500, "private-value"), "keyboard_server_error", ValueError),
            ((503, "keyboard_target_unresolved_or_inactive"), "keyboard_server_error", ValueError),
            ((429, None), "keyboard_http_other", ValueError),
            ((200, None), "keyboard_receipt_invalid", ValueError),
            ((200, {"private": "do-not-project"}), "keyboard_receipt_invalid", ValueError),
            (OSError("do-not-project"), "keyboard_transport_failed", OSError),
            (probe.ObservationDeadline("do-not-project"), "keyboard_deadline", probe.ObservationDeadline),
            (ValueError("do-not-project"), "keyboard_response_invalid", ValueError),
        )
        for result, label, error in cases:
            with (
                self.subTest(label=label),
                patch.object(probe, "request", side_effect=[result]) as request,
                redirect_stdout(io.StringIO()) as output,
                self.assertRaises(error),
            ):
                probe.send_key("writer", "private-title", "private-keys")
            self.assertEqual(request.call_count, 1)
            self.assertEqual(output.getvalue(), "WB_SERVICE_DIAGNOSTIC " + label + "\n")

    def test_keyboard_duplicate_receipt_stops_before_save(self):
        title = f"{probe.TITLE} - Notepad"
        effect = Mock()
        effect.read_bytes.return_value = b"seed\n"
        replies = responses((200, {"status": "ok", "stdout": title + "\r\n"}))
        replies.extend([key_reply(1, KEYS[0]), key_reply(1, KEYS[1])])
        with (
            patch.object(probe, "request", side_effect=replies) as request,
            patch.object(probe.time, "sleep"),
            redirect_stdout(io.StringIO()) as output,
            self.assertRaises(ValueError),
        ):
            probe.journey("writer", "observer", effect)
        self.assertEqual(request.call_count, 6)
        self.assertIn("WB_SERVICE_DIAGNOSTIC keyboard_trace_reused\n", output.getvalue())
        self.assertNotIn("WB_SERVICE_API_STAGE save", output.getvalue())

    def test_native_window_receipt_drives_targeted_keys(self):
        title = f"{probe.TITLE} - Notepad"
        effect = Mock()
        effect.read_bytes.side_effect = [b"seed\n", *([probe.TEXT.encode()] * 5)]
        reply = responses((200, {"status": "ok", "stdout": title + "\r\n"}))
        reply.extend([
            *(key_reply(i, keys) for i, keys in enumerate(KEYS, 1)),
            events_reply(title, enumerate(KEYS, 1), 1000, 1000, "vk41"),
            *sampler_replies(),
            pointer_reply(2000),
            key_reply(4, "ctrl+s"),
            events_reply(title, [(4, "ctrl+s")], 3000, 3000, "vk53"),
            (200, {}),
            (423, None),
        ])
        with (
            patch.object(probe, "request", side_effect=reply) as request,
            patch.object(probe.time, "sleep"),
            patch.object(probe.time, "time_ns", side_effect=[10**9] * 2 + [2 * 10**9] * 2 + [3 * 10**9] * 2),
            redirect_stdout(io.StringIO()) as output,
        ):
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
            for key in KEYS
        ])
        self.assertEqual(calls[7].args[0],
                         "/input/events?source=windows&limit=200&session_id=synthetic-session&since_epoch_ms=1000")
        self.assertEqual([(call.args[0].rsplit("/", 1)[-1], call.args[1]) for call in calls[8:17]], [
            (f"status?session_id={SESSION}", "observer"), ("stop", "observer"),
            (f"status?session_id={SESSION}", "observer"), ("stop", "writer"),
            (f"status?session_id={SESSION}", "observer"), ("start", "observer"),
            (f"status?session_id={SESSION}", "observer"), ("start", "writer"),
            (f"status?session_id={SESSION}", "observer"),
        ])
        self.assertEqual(calls[17].args[0],
                         "/input/events?source=windows&limit=200&session_id=synthetic-session&since_epoch_ms=2000")
        self.assertEqual(calls[18].args[2], {"keys": "ctrl+s", "window_title": title, "backend": "ahk"})
        self.assertEqual(calls[19].args[0],
                         "/input/events?source=windows&limit=200&session_id=synthetic-session&since_epoch_ms=3000")
        self.assertEqual(calls[20].args[0], CONTROL + "/user_intent")
        self.assertEqual(output.getvalue().splitlines()[:4], [
            "WB_SERVICE_API_STAGE lease", "WB_SERVICE_API_STAGE window",
            "WB_SERVICE_API_STAGE window_verified", "WB_SERVICE_API_STAGE keyboard",
        ])
        self.assertEqual([line for line in output.getvalue().splitlines()
                          if line.startswith("WB_TRACE_SCREEN ")], [
            "WB_TRACE_SCREEN scope=initial result=observed response_events=5 receipts=3 vk_types=1 pairs=1",
            "WB_TRACE_SCREEN scope=restart1 result=observed response_events=3 receipts=1 vk_types=1 pairs=1",
        ])
        self.assertEqual([line for line in output.getvalue().splitlines()
                          if line.startswith("WB_SERVICE_API_STAGE ")][-6:], [
            "WB_SERVICE_API_STAGE sampler_lifecycle", "WB_SERVICE_API_STAGE sampler_lifecycle_verified",
            "WB_SERVICE_API_STAGE sampler_ready", "WB_SERVICE_API_STAGE sampler_event",
            "WB_SERVICE_API_STAGE sampler_event_verified",
            "WB_SERVICE_API_STAGE stop",
        ])

    def test_sampler_restart_retries_for_fresh_evidence_after_a_missed_stroke(self):
        title = f"{probe.TITLE} - Notepad"
        saved = probe.TEXT.encode()
        effect = Mock()
        effect.read_bytes.return_value = saved
        reply = sampler_replies() + [
            pointer_reply(2000),
            key_reply(4, "ctrl+s"), events_reply(title, [(4, "ctrl+s")], 2000, 3000, "vk53"),
            key_reply(5, "ctrl+s"), events_reply(title, [(5, "ctrl+s")], 5100, 5200, "vk53"),
        ]
        clock = [2000, 2000, 3000, 3500, 4000, 5000, 5500]
        with (
            patch.object(probe, "request", side_effect=reply) as request,
            patch.object(probe.time, "sleep"),
            patch.object(probe.time, "time_ns", side_effect=[tick * 1_000_000 for tick in clock]),
            patch.object(probe, "wait_for", side_effect=verify_observation_once) as wait_for,
            redirect_stdout(io.StringIO()) as output,
        ):
            probe.verify_sampler_restart("writer", "observer", SESSION, title, effect, 1000, {})

        writes = [call.args[1:] for call in request.call_args_list if call.args[0] == "/input/key"]
        self.assertEqual(writes, [("writer", {"keys": "ctrl+s", "window_title": title, "backend": "ahk"})] * 2)
        reads = [call.args[0] for call in request.call_args_list if call.args[0].startswith("/input/events?")]
        self.assertEqual([path.rsplit("=", 1)[-1] for path in reads], ["2000", "3000", "5000"])
        self.assertEqual([call.args[1] for call in wait_for.call_args_list], [12, 6, 6])
        self.assertEqual(effect.read_bytes.call_count, 4)
        self.assertIn("WB_SERVICE_API_STAGE sampler_event_verified\n", output.getvalue())

    def test_sampler_retry_exhausts_three_writes_with_only_stale_events(self):
        title = f"{probe.TITLE} - Notepad"
        effect = Mock()
        effect.read_bytes.return_value = probe.TEXT.encode()
        reply = sampler_replies() + [pointer_reply(2000)]
        for index, start_ms in ((4, 3000), (5, 5000), (6, 7000)):
            reply += [key_reply(index, "ctrl+s"), events_reply(title, [(index, "ctrl+s")],
                                                               start_ms - 1000, start_ms, "vk53")]
        clock = [2000, 2000, 3000, 3000, 4000, 5000, 5000, 6000, 7000, 7000, 8000]
        with (
            patch.object(probe, "request", side_effect=reply) as request,
            patch.object(probe.time, "sleep"),
            patch.object(probe.time, "time_ns", side_effect=[tick * 1_000_000 for tick in clock]),
            patch.object(probe, "wait_for", side_effect=verify_observation_once),
            redirect_stdout(io.StringIO()) as output,
            self.assertRaises(probe.ConditionDeadline),
        ):
            probe.verify_sampler_restart("writer", "observer", SESSION, title, effect, 1000, {})
        self.assertEqual(sum(call.args[0] == "/input/key" for call in request.call_args_list), 3)
        self.assertIn("WB_SERVICE_DIAGNOSTIC sampler_event_attempts_exhausted\n", output.getvalue())
        self.assertNotIn("sampler_event_verified", output.getvalue())

    def test_sampler_retry_rejects_reused_trace_receipt(self):
        title = f"{probe.TITLE} - Notepad"
        effect = Mock()
        effect.read_bytes.return_value = probe.TEXT.encode()
        reply = sampler_replies() + [
            pointer_reply(2000),
            key_reply(4, "ctrl+s"), events_reply(title, [(4, "ctrl+s")], 2000, 3000, "vk53"),
            key_reply(4, "ctrl+s"),
        ]
        clock = [2000, 2000, 3000, 3500, 4000, 5000]
        with (
            patch.object(probe, "request", side_effect=reply) as request,
            patch.object(probe.time, "sleep"),
            patch.object(probe.time, "time_ns", side_effect=[tick * 1_000_000 for tick in clock]),
            patch.object(probe, "wait_for", side_effect=verify_observation_once),
            redirect_stdout(io.StringIO()) as output,
            self.assertRaises(ValueError),
        ):
            probe.verify_sampler_restart("writer", "observer", SESSION, title, effect, 1000, {})
        self.assertEqual(request.call_args.args[0], "/input/key")
        self.assertNotIn("sampler_event_verified", output.getvalue())

    def test_sampler_does_not_repeat_a_failed_request_or_read(self):
        title = f"{probe.TITLE} - Notepad"
        effect = Mock()
        effect.read_bytes.return_value = probe.TEXT.encode()
        cases = (
            ([(423, None)], ValueError),
            ([key_reply(4, "ctrl+s"), TimeoutError("synthetic read timeout")], TimeoutError),
            ([key_reply(4, "ctrl+s"), probe.ObservationDeadline("late receipt")], probe.ObservationDeadline),
        )
        for tail, error in cases:
            reply = sampler_replies() + [pointer_reply(2000), *tail]
            with (
                self.subTest(error=error),
                patch.object(probe, "request", side_effect=reply) as request,
                patch.object(probe.time, "sleep"),
                patch.object(probe.time, "time_ns", side_effect=[2 * 10**9, 2 * 10**9, 3 * 10**9]),
                patch.object(probe, "wait_for", side_effect=verify_observation_once),
                redirect_stdout(io.StringIO()),
                self.assertRaises(error),
            ):
                probe.verify_sampler_restart("writer", "observer", SESSION, title, effect, 1000, {})
            self.assertEqual(sum(call.args[0] == "/input/key" for call in request.call_args_list), 1)

    def test_sampler_stops_after_saved_bytes_change_even_if_evidence_is_missing(self):
        title = f"{probe.TITLE} - Notepad"
        saved = probe.TEXT.encode()
        for sample_ms in (2000, 3000):
            with self.subTest(sample_ms=sample_ms):
                effect = Mock()
                effect.read_bytes.side_effect = [saved, saved, b"private change"]
                reply = sampler_replies() + [
                    pointer_reply(2000), key_reply(4, "ctrl+s"),
                    events_reply(title, [(4, "ctrl+s")], sample_ms, 3000, "vk53"),
                ]
                with (
                    patch.object(probe, "request", side_effect=reply),
                    patch.object(probe.time, "sleep"),
                    patch.object(probe.time, "time_ns", side_effect=[2 * 10**9] * 2 + [3 * 10**9] * 3),
                    patch.object(probe, "wait_for", side_effect=verify_observation_once),
                    redirect_stdout(io.StringIO()) as output,
                    self.assertRaises(ValueError),
                ):
                    probe.verify_sampler_restart("writer", "observer", SESSION, title, effect, 1000, {})
                self.assertNotIn("sampler_event_verified", output.getvalue())
                self.assertIn("WB_SERVICE_DIAGNOSTIC sampler_event_bytes_changed\n", output.getvalue())
                self.assertNotIn("private change", output.getvalue())

    def test_sampler_readiness_rejects_stale_and_other_session_events(self):
        for reply in (pointer_reply(1000), pointer_reply(2000, "other-session"), pointer_reply(3000)):
            with (
                self.subTest(reply=reply),
                patch.object(probe, "request", return_value=reply),
                patch.object(probe.time, "time_ns", return_value=2 * 10**9),
                patch.object(probe, "wait_for", side_effect=verify_observation_once),
                self.assertRaises(TimeoutError),
            ):
                probe.wait_for_sampler_ready("observer", SESSION, 2000)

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


class ObserverLivenessTests(unittest.TestCase):
    def exercise(self, *, change=None, refused=True, changed_bytes=False, elapsed=120, writer=None):
        effect = Mock()
        data = probe.TEXT.encode()
        effect.read_bytes.side_effect = lambda: data
        initial = {"session_dir": SESSION_DIR, "pid": 31, "state": "running",
                   "running": True, "backend": "ahk"}
        trace_reads = 0

        def request(path, token, _body=None, **_kwargs):
            nonlocal trace_reads
            self.assertEqual(token, "observer")
            if path == "/health/runtime":
                return 200, {"contract": "winebot.runtime/1", "mode": "instrumented",
                             "source_revision": "source", "release_channel": "candidate"}
            if path in ("/input/trace/windows/status", f"/input/trace/windows/status?session_id={SESSION}"):
                trace_reads += 1
                return 200, initial | (change if change and trace_reads == 3 else {})
            self.assertEqual(path, "/input/key")
            if changed_bytes:
                effect.read_bytes.side_effect = lambda: b"changed"
            return (403 if refused else 200), None

        with (
            patch.object(probe, "request", side_effect=request) as calls,
            patch.object(probe.time, "sleep") as sleep,
            patch.object(probe.time, "monotonic", side_effect=[0, elapsed]),
            redirect_stdout(io.StringIO()),
        ):
            probe.observe(writer, "observer", "source", effect)
        self.assertEqual(trace_reads, 51)
        self.assertEqual(sleep.call_count, 24)
        self.assertEqual(calls.call_count, 101)

    def test_scoped_sustained_observer(self):
        self.exercise()

    def test_refuses_pid_replacement_session_switch_and_stopped_sampler(self):
        for change in ({"pid": 32}, {"pid": True}, {"session_dir": "/artifacts/sessions/foreign"},
                       {"running": False}, {"state": "stopped"}, {"backend": "other"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.exercise(change=change)

    def test_refuses_effect_change_unprotected_writer_and_short_window(self):
        for options in ({"refused": False}, {"changed_bytes": True}, {"elapsed": 119}, {"writer": "writer"}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.exercise(**options)


if __name__ == "__main__":
    unittest.main()

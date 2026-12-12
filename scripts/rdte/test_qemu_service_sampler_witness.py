"""Synthetic negative and positive controls for same-session sampler transitions."""

import unittest
from collections import deque
from unittest.mock import patch

from scripts.rdte import qemu_service_sampler_witness as subject

SESSION = "fixture-1"


def status(*, pid=40, running=True, state="running", backend="ahk"):
    return (200, {"session_dir": "/artifacts/sessions/" + SESSION,
                  "pid": pid, "running": running, "state": state, "backend": backend})


class Scripted:
    def __init__(self, replies):
        self.replies = deque(replies)
        self.calls = []
        self.deadlines = []

    def __call__(self, role, method, path, body, *, deadline=None):
        self.calls.append((role, method, path, body))
        self.deadlines.append(deadline)
        if not self.replies:
            raise AssertionError("unscripted request")
        return self.replies.popleft()


def valid_replies():
    stopped = status(running=False, state="stopped")
    return [
        status(), (403, None), status(),
        (200, {"status": "stopped", "session_dir": "/artifacts/sessions/" + SESSION}),
        stopped, (403, None), stopped,
        (200, {"status": "started", "pid": 41, "backend": "ahk",
               "session_dir": "/artifacts/sessions/" + SESSION}),
        status(pid=41),
    ]


class LifecycleTests(unittest.TestCase):
    def test_exact_lifecycle(self):
        call = Scripted(valid_replies())
        with patch.object(subject.time, "time_ns", return_value=2 * 10**9):
            self.assertEqual(subject.witness(call, SESSION, sleep=lambda _: None), 2000)
        self.assertFalse(call.replies)
        self.assertEqual([x[:2] for x in call.calls], [
            ("observer", "GET"), ("observer", "POST"), ("observer", "GET"),
            ("writer", "POST"), ("observer", "GET"), ("observer", "POST"),
            ("observer", "GET"), ("writer", "POST"), ("observer", "GET")])
        self.assertEqual(call.calls[1][2:], call.calls[3][2:])
        self.assertEqual(call.calls[5][2:], call.calls[7][2:])
        self.assertEqual(call.calls[3][3], {"session_id": SESSION})
        self.assertEqual(call.calls[7][3], {"session_id": SESSION, "backend": "ahk"})

    def test_stop_must_wait_for_actual_exit(self):
        replies = valid_replies()
        replies.insert(4, status(running=True, state="stopped"))
        call = Scripted(replies)
        with patch.object(subject.time, "time_ns", return_value=2 * 10**9):
            self.assertEqual(subject.witness(call, SESSION, sleep=lambda _: None), 2000)
        self.assertEqual(len(call.calls), 10)

    def test_running_without_transition_refuses_start(self):
        call = Scripted(valid_replies()[:4] + [status(running=True, state="stopped")])
        with self.assertRaisesRegex(subject.SamplerWitnessError, "transition_unverified"):
            subject.witness(call, SESSION, attempts=1, sleep=lambda _: None)
        self.assertFalse(any(x[2].endswith("/start") for x in call.calls))

    def test_slow_stop_readback_cannot_use_more_than_the_poll_deadline(self):
        call = Scripted(valid_replies()[:4] + [status(running=True, state="stopped")])
        with patch.object(subject.time, "monotonic", side_effect=[100, 100, 112]), self.assertRaises(
            subject.ObservationDeadline
        ):
            subject.witness(call, SESSION, sleep=lambda _: None)
        self.assertEqual(len(call.calls), 5)
        self.assertEqual(call.deadlines[-1], 112)

    def test_positive_stop_readback_at_or_after_deadline_never_restarts(self):
        for end in (112, 113):
            call = Scripted(valid_replies())
            with (
                self.subTest(end=end),
                patch.object(subject.time, "monotonic", side_effect=[100, 100, end]),
                self.assertRaises(subject.ObservationDeadline),
            ):
                subject.witness(call, SESSION, sleep=lambda _: None)
            self.assertEqual(len(call.calls), 5)
            self.assertFalse(any(x[2].endswith("/start") for x in call.calls))

    def test_positive_readback_before_deadline_qualifies(self):
        call = Scripted([status(running=False, state="stopped")])
        with patch.object(subject.time, "monotonic", side_effect=[100, 100, 111.999]):
            subject._poll(call, SESSION, lambda obj: obj["state"] == "stopped",
                          attempts=1, sleep=lambda _: None)
        self.assertEqual(len(call.calls), 1)

    def test_invalid_sessions_do_not_contact_guest(self):
        for value in ("", ".", "..", "a..b", "../escape", "a b", "a?b", "x" * 129, None, 7):
            call = Scripted([])
            with self.subTest(value=value), self.assertRaises(subject.SamplerWitnessError):
                subject.witness(call, value)
            self.assertFalse(call.calls)

    def test_invalid_attempts_refused_before_retry(self):
        for value in (0, 51, True, 1.0):
            call = Scripted(valid_replies())
            with self.subTest(value=value), self.assertRaises(subject.SamplerWitnessError):
                subject.witness(call, SESSION, attempts=value, sleep=lambda _: None)
            self.assertEqual(call.calls, [])

    def test_invalid_initial_statuses_never_write(self):
        bad = [status(pid=0), status(pid=True), status(pid="40"), status(pid=40, running=1),
               status(pid=40, state="stopped"), status(pid=40, backend="hook"),
               (403, None), (200, []), (200, {})]
        for case in bad:
            call = Scripted([case])
            with self.subTest(case=case), self.assertRaises(subject.SamplerWitnessError):
                subject.witness(call, SESSION)
            self.assertEqual(len(call.calls), 1)

    def test_stop_errors_never_restart(self):
        for case in ((403, None), (503, None), (200, {}), (200, {"status": "already_stopped"})):
            call = Scripted(valid_replies()[:3] + [case])
            with self.subTest(case=case), self.assertRaises(subject.SamplerWitnessError):
                subject.witness(call, SESSION)
            self.assertEqual(len(call.calls), 4)

    def test_status_ambiguity_refuses_restart(self):
        for case in ((200, {}), status(running=True, state="stopped"),
                     status(running=0, state="stopped"), (503, None),
                     status(running=False, state="stopped", pid=None),
                     status(running=False, state="stopped", pid=41)):
            call = Scripted(valid_replies()[:4] + [case])
            with self.subTest(case=case), self.assertRaises(subject.SamplerWitnessError):
                subject.witness(call, SESSION, attempts=1, sleep=lambda _: None)
            self.assertFalse(any(x[2].endswith("/start") for x in call.calls))

    def test_other_session_status_refused_before_mutation(self):
        foreign = dict(status()[1], session_dir="/artifacts/sessions/other")
        traversal = dict(status()[1], session_dir="/artifacts/../sessions/" + SESSION)
        wrong_root = dict(status()[1], session_dir="/tmp/" + SESSION)
        for case in ((200, foreign), (200, traversal), (200, wrong_root),
                     (200, dict(status()[1], session_dir=None))):
            call = Scripted([case])
            with self.subTest(case=case), self.assertRaises(subject.SamplerWitnessError):
                subject.witness(call, SESSION)
            self.assertEqual(len(call.calls), 1)

    def test_other_session_stop_receipt_refused(self):
        call = Scripted(valid_replies()[:3] + [(200, {"status": "stopped", "session_dir": "/artifacts/sessions/other"})])
        with self.assertRaises(subject.SamplerWitnessError):
            subject.witness(call, SESSION)
        self.assertEqual(len(call.calls), 4)

    def test_restart_negative_controls(self):
        for case in ((403, None), (200, {"status": "already_running", "pid": 41, "backend": "ahk"}),
                     (200, {"status": "started", "pid": 40, "backend": "ahk", "session_dir": "/artifacts/sessions/" + SESSION}),
                     (200, {"status": "started", "pid": True, "backend": "ahk", "session_dir": "/artifacts/sessions/" + SESSION}),
                     (200, {"status": "started", "pid": 41, "backend": "hook", "session_dir": "/artifacts/sessions/" + SESSION}),
                     (200, {"status": "started", "pid": 41, "session_dir": "/artifacts/sessions/" + SESSION}), (200, []) ):
            call = Scripted(valid_replies()[:7] + [case])
            with self.subTest(case=case), self.assertRaises(subject.SamplerWitnessError):
                subject.witness(call, SESSION, sleep=lambda _: None)
            self.assertEqual(len(call.calls), 8)

    def test_restart_ambiguous_live_status(self):
        for case in (status(pid=40), status(pid=41, backend="hook"),
                     status(pid=41, state="stopped"), status(pid=41, running=False),
                     (200, []), (503, None)):
            call = Scripted(valid_replies()[:8] + [case])
            with self.subTest(case=case), self.assertRaises(subject.SamplerWitnessError):
                subject.witness(call, SESSION, attempts=1, sleep=lambda _: None)
            self.assertEqual(len(call.calls), 9)

    def test_denial_and_same_pid_required_before_writer_stop(self):
        for suffix in ([(200, {})], [(403, None), status(pid=30)]):
            call = Scripted([status(), *suffix])
            with self.subTest(suffix=suffix), self.assertRaisesRegex(subject.SamplerWitnessError, "stop_unprotected"):
                subject.witness(call, SESSION, sleep=lambda _: None)
            self.assertFalse(any(x[0] == "writer" for x in call.calls))

    def test_denial_and_stopped_state_required_before_writer_start(self):
        for suffix in ([(200, {})], [(403, None), status(pid=41)]):
            call = Scripted(valid_replies()[:5] + suffix)
            with self.subTest(suffix=suffix), self.assertRaisesRegex(subject.SamplerWitnessError, "start_unprotected"):
                subject.witness(call, SESSION, sleep=lambda _: None)
            self.assertFalse(any(x[0] == "writer" and x[2].endswith("/start") for x in call.calls))


if __name__ == "__main__":
    unittest.main()

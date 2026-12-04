"""Cloud-only behavior regressions for read recovery decisions; no provider I/O."""
from __future__ import annotations

from datetime import datetime, timezone
import email.utils
import http.client
import json
from pathlib import Path
import socket
import ssl
import sys
import unittest
import urllib.error

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import resume_backoff as rb


class ClassificationTests(unittest.TestCase):
    def test_real_transient_types_and_nested_url_error_are_network_waits(self):
        errors = [TimeoutError(), ConnectionResetError(), ConnectionRefusedError(),
                  ConnectionAbortedError(), BrokenPipeError(),
                  http.client.RemoteDisconnected("private message"),
                  http.client.IncompleteRead(b"private response", 20), ssl.SSLEOFError(),
                  urllib.error.URLError(http.client.RemoteDisconnected("private proxy"))]
        for error in errors:
            with self.subTest(error=type(error).__name__):
                result = rb.classify_error(error)
                self.assertEqual(result["kind"], "waiting_network")
                self.assertNotIn("private", json.dumps(result))

    def test_authentication_errors_need_auth_without_any_account_action(self):
        for code in (401, 403):
            error = urllib.error.HTTPError("https://unused.example", code, "secret", {}, None)
            result = rb.classify_error(error)
            self.assertEqual(result["kind"], "needs_auth")
            self.assertEqual(result["http_status"], code)
            self.assertNotIn("secret", json.dumps(result))

    def test_actual_requests_exceptions_and_nested_typed_proxy_cause(self):
        for error in (requests.exceptions.ReadTimeout("private timeout"),
                      requests.exceptions.ProxyError(http.client.RemoteDisconnected("private proxy"))):
            self.assertEqual(rb.classify_error(error)["kind"], "waiting_network")
        unknown_proxy = requests.exceptions.ProxyError("RemoteDisconnected is only a message")
        self.assertEqual(rb.classify_error(unknown_proxy)["kind"], "permanent_error")
        response = requests.Response()
        response.status_code = 429
        response.headers["Retry-After"] = "150"
        response._content = b"private response must not be inspected or retained"
        event = rb.classify_error(requests.exceptions.HTTPError("private error", response=response))
        self.assertEqual(event["retry_after_seconds"], 150)
        self.assertNotIn("private", json.dumps(event))

    def test_real_http429_header_and_date_retry_after(self):
        error = urllib.error.HTTPError("https://unused.example", 429, "private", {"Retry-After": "120"}, None)
        self.assertEqual(rb.classify_error(error)["retry_after_seconds"], 120.0)
        date = email.utils.format_datetime(datetime.fromtimestamp(1120, timezone.utc), usegmt=True)
        event = rb.classify_error(http_status=429, retry_after=date, now=1000)
        self.assertEqual(event["retry_after_seconds"], 120.0)

    def test_certificates_dns_and_plain_valueerror_are_permanent(self):
        errors = [ssl.SSLCertVerificationError("private cert"), socket.gaierror("dns"),
                  ValueError("ownership read failed TimeoutError attempts=2"),
                  ssl.SSLError("RemoteDisconnected is merely untrusted text")]
        for error in errors:
            with self.subTest(error=type(error).__name__):
                self.assertEqual(rb.classify_error(error)["kind"], "permanent_error")

    def test_json_failure_does_not_inherit_retryability_from_stale_cause(self):
        error = json.JSONDecodeError("malformed response", "", 0)
        error.__cause__ = TimeoutError("earlier, unrelated error")
        self.assertEqual(rb.classify_error(error)["kind"], "permanent_error")

    def test_raise_valueerror_from_none_preserves_typed_network_and_http_context(self):
        def wrapped(original):
            try:
                try:
                    raise original
                except Exception:
                    raise ValueError("redacted ownership read failure") from None
            except ValueError as error:
                return error
        for original in (ssl.SSLEOFError("private"),
                         urllib.error.URLError(http.client.RemoteDisconnected("private"))):
            error = wrapped(original)
            self.assertTrue(error.__suppress_context__)
            self.assertIs(error.__context__, original)
            self.assertEqual(rb.classify_error(error)["kind"], "waiting_network")
        error = wrapped(urllib.error.HTTPError("https://unused.example", 429, "private",
                                               {"Retry-After": "90"}, None))
        event = rb.classify_error(error)
        self.assertEqual(event["kind"], "rate_limited")
        self.assertEqual(event["retry_after_seconds"], 90)
        decoded = wrapped(json.JSONDecodeError("private", "", 0))
        self.assertEqual(rb.classify_error(decoded)["kind"], "permanent_error")
        self.assertEqual(rb.classify_error(wrapped(ValueError("TimeoutError is text")))["kind"], "permanent_error")

    def test_retryable_http_and_unrelated_business_errors_remain_separate(self):
        for code in (408, 425, 500, 502, 503, 504):
            self.assertEqual(rb.classify_error(http_status=code)["kind"], "waiting_network")
        for code in (400, 404, 409, 422):
            self.assertEqual(rb.classify_error(http_status=code)["kind"], "permanent_error")
        for invalid in ("403", True, 999):
            self.assertEqual(rb.classify_error(http_status=invalid)["kind"], "permanent_error")
        self.assertEqual(rb.classify_error(http_status=200)["kind"], "online")

    def test_controlled_core_adapter_tags_survive_exception_redaction(self):
        wrapped = ValueError("safe redacted core error")
        wrapped.safe_error_kind = "transient_transport"
        self.assertEqual(rb.classify_error(wrapped)["kind"], "waiting_network")
        wrapped.safe_error_kind = "certificate"
        self.assertEqual(rb.classify_error(wrapped)["kind"], "permanent_error")
        wrapped.safe_error_kind = "TimeoutError is only an unrecognized tag"
        self.assertEqual(rb.classify_error(wrapped)["kind"], "permanent_error")
        wrapped.http_status = 429
        wrapped.retry_after = "90"
        self.assertEqual(rb.classify_error(wrapped)["retry_after_seconds"], 90)


class BudgetTests(unittest.TestCase):
    def error(self):
        return rb.classify_error(TimeoutError("offline"))

    def step(self, state=None, event=None, *, now=100, deadline=1000, **kwargs):
        return rb.advance(state, self.error() if event is None else event,
                          now=now, wall_deadline=deadline, **kwargs)

    def test_offline_then_online_preserves_failed_read_budget(self):
        first = self.step()
        self.assertEqual(first["status"], "waiting_network")
        self.assertEqual(first["attempts"], 1)
        self.assertEqual(first["next_retry_at"], 105)
        online = self.step(first, {"kind": "online"}, now=105)
        self.assertEqual(online["status"], "ready")
        self.assertEqual(online["attempts"], 1)
        again = self.step(online, now=110)
        self.assertEqual(again["attempts"], 2)
        self.assertEqual(again["next_retry_at"], 120)

    def test_repeated_flapping_never_replenishes_the_offline_budget(self):
        state, now = None, 100.0
        for _ in range(4):
            state = self.step(state, now=now, max_attempts=4)
            if state["status"] == "quiet_paused":
                break
            now = state["next_retry_at"]
            state = self.step(state, {"kind": "online"}, now=now, max_attempts=4)
        self.assertEqual(state["status"], "quiet_paused")
        self.assertEqual(state["attempts"], 4)
        self.assertEqual(state["reason"], "attempt_budget_exhausted")

    def test_restart_retains_next_retry_attempts_and_original_deadline(self):
        initial = self.step()
        restored = json.loads(json.dumps(initial))
        early = self.step(restored, {"kind": "resume"}, now=102, deadline=5000)
        self.assertEqual(early["status"], "waiting_network")
        self.assertEqual(early["next_retry_at"], initial["next_retry_at"])
        self.assertEqual(early["attempts"], initial["attempts"])
        self.assertEqual(early["wall_deadline"], 1000)
        due = self.step(early, {"kind": "resume"}, now=105, deadline=5000)
        self.assertEqual(due["status"], "ready")
        self.assertEqual(due["attempts"], 1)

    def test_jitter_is_bounded_and_cannot_create_a_tight_retry_loop(self):
        first = self.step()
        low = self.step(first, now=105, jitter=0)
        high = self.step(first, now=105, jitter=1)
        self.assertEqual(low["next_retry_at"], 113)
        self.assertEqual(high["next_retry_at"], 117)
        state, now = None, 100.0
        for _ in range(10):
            state = self.step(state, now=now, deadline=100000, jitter=1)
            self.assertLessEqual(state["next_retry_at"] - now, 300)
            self.assertGreaterEqual(state["next_retry_at"] - now, 5)
            now = state["next_retry_at"]

    def test_429_honors_retry_after_without_jitter_shortening(self):
        event = rb.classify_error(http_status=429, retry_after="120")
        state = self.step(event=event, jitter=0)
        self.assertEqual(state["next_retry_at"], 220)
        self.assertEqual(state["status"], "waiting_network")

    def test_429_beyond_cap_or_remaining_budget_quietly_pauses_instead_of_retrying_early(self):
        beyond_cap = self.step(event=rb.classify_error(http_status=429, retry_after="600"))
        self.assertEqual(beyond_cap["status"], "quiet_paused")
        self.assertEqual(beyond_cap["reason"], "retry_after_exceeds_cap")
        beyond_budget = self.step(event=rb.classify_error(http_status=429, retry_after="120"), deadline=200)
        self.assertEqual(beyond_budget["status"], "quiet_paused")
        self.assertEqual(beyond_budget["reason"], "retry_after_exceeds_budget")
        self.assertIsNone(beyond_budget["next_retry_at"])

    def test_auth_refusal_and_certificate_error_never_schedule_a_retry(self):
        for event in (rb.classify_error(http_status=403), rb.classify_error(ssl.SSLCertVerificationError())):
            state = self.step(event=event)
            self.assertIn(state["status"], ("needs_auth", "permanent_error"))
            self.assertIsNone(state["next_retry_at"])
            restored = self.step(state, {"kind": "resume"}, now=110)
            self.assertEqual(restored["status"], state["status"])
            self.assertEqual(restored["attempts"], 0)

    def test_expired_budget_is_sticky_across_restart_and_online_events(self):
        state = self.step(now=100, deadline=100)
        self.assertEqual(state["status"], "quiet_paused")
        self.assertEqual(state["reason"], "deadline_expired")
        state = self.step(state, {"kind": "online"}, now=101, deadline=5000)
        self.assertEqual(state["status"], "quiet_paused")
        self.assertEqual(state["wall_deadline"], 100)

    def test_clock_rollback_pauses_without_resetting_budget_or_releasing_occupancy(self):
        first = self.step()
        rollback = self.step(first, {"kind": "resume"}, now=99, deadline=5000)
        self.assertEqual(rollback["status"], "quiet_paused")
        self.assertEqual(rollback["reason"], "clock_rollback")
        self.assertEqual(rollback["high_water_at"], 100)
        self.assertEqual(rollback["attempts"], 1)
        self.assertEqual(rollback["wall_deadline"], 1000)
        self.assertNotIn("claim", rollback)

    def test_callers_cannot_extend_a_saved_attempt_limit(self):
        first = self.step(max_attempts=2)
        exhausted = self.step(first, now=105, max_attempts=12)
        self.assertEqual(exhausted["max_attempts"], 2)
        self.assertEqual(exhausted["attempts"], 2)
        self.assertEqual(exhausted["status"], "quiet_paused")


if __name__ == "__main__":
    unittest.main(verbosity=2)

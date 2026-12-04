"""Background team synchronization behavior with offline fake transports only."""

import copy
import base64
import io
import json
from pathlib import Path
import ssl
import sys
from tempfile import TemporaryDirectory
import unittest
import urllib.error
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_team_tasks import BASE, BLOB, HEAD, NEXT, REPO, FakeGitHub, setup_payload
import team_tasks
import team_watch
import github_sync


class JsonResponse:
    """Only the urllib response boundary is replaced in default-adapter tests."""
    def __init__(self, value, status=200):
        self.payload = json.dumps(value).encode()
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *unused):
        return False

    def read(self):
        return self.payload

    def getcode(self):
        return self.status


def http_error(request, status, *, retry_after=None, message="request failed"):
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    return urllib.error.HTTPError(request.full_url, status, "request failed", headers,
                                  io.BytesIO(json.dumps({"message": message}).encode()))


class Transport(FakeGitHub):
    def __init__(self, data=None):
        super().__init__(data)
        self.read_error = None
        self.unknown_put = False
        self.unknown_put_accepted = True

    def __call__(self, method, path, body=None):
        if method == "GET" and self.read_error is not None:
            raise self.read_error
        if method == "PUT" and self.unknown_put:
            if self.unknown_put_accepted:
                super().__call__(method, path, body)
            else:
                self.calls.append((method, path, copy.deepcopy(body)))
            return None, "connection ended without a response", 0
        return super().__call__(method, path, body)

    def puts(self):
        return [call for call in self.calls if call[0] == "PUT"]


class TeamWatchTests(unittest.TestCase):
    def setUp(self):
        self.home = self.enterContext(TemporaryDirectory())
        self.task = team_tasks.TeamTasks(REPO, "watch-task", self.home)
        self.task.init(**setup_payload())
        self.api = Transport()
        self.watch = team_watch.TeamWatch(REPO, "watch-task", self.home, api=self.api)

    def prepare(self, write=False):
        return self.watch.prepare(actor="alice", branch="main", interval_seconds=60,
                                  deadline_seconds=600, authorize_remote_write=write, now=1000)

    def test_prepare_is_local_binding_is_immutable_and_interval_is_bounded(self):
        result = self.prepare()
        self.assertEqual(self.api.calls, [])
        self.assertEqual(result["state"]["deadline_at"], 1600)
        self.assertEqual(self.prepare()["state"]["deadline_at"], 1600)
        with self.assertRaisesRegex(team_tasks.TeamTaskError, "immutable"):
            self.watch.prepare(actor="bob", branch="main", interval_seconds=60,
                               deadline_seconds=600, now=1001)
        with self.assertRaisesRegex(team_tasks.TeamTaskError, "between 60"):
            self.watch.prepare(actor="alice", branch="main", interval_seconds=59, now=1001)

    def test_typed_offline_backoff_recovers_without_model_work(self):
        self.prepare()
        self.api.read_error = TimeoutError("offline")
        state = self.watch.tick(now=1000)
        self.assertEqual(state["phase"], "waiting_network")
        self.assertEqual(state["backoff"]["attempts"], 1)
        self.assertGreaterEqual(state["next_check_at"], 1060)
        self.api.read_error = None
        state = self.watch.tick(now=1060)
        self.assertEqual(state["phase"], "pending_sync")
        self.assertEqual(state["backoff"]["attempts"], 1)
        self.assertFalse(state["needs_online"])
        self.assertEqual(self.api.puts(), [])

    def test_serialized_network_zero_pauses_without_string_guessing(self):
        self.prepare()
        self.api.offline = True
        self.assertEqual(self.watch.tick(now=1000)["phase"], "unknown_read")
        count = len(self.api.calls)
        self.api.offline = False
        self.watch.tick(now=1060)
        self.assertEqual(len(self.api.calls), count)

    def test_default_github_api_typed_timeout_enters_backoff_and_recovers_via_get_only(self):
        self.prepare()
        watch = team_watch.TeamWatch(REPO, "watch-task", self.home)
        calls = []
        def open_request(request, timeout):
            calls.append(request.get_method())
            if len(calls) == 1:
                raise urllib.error.URLError(TimeoutError("offline"))
            raise http_error(request, 404, message="Not Found")
        with patch.object(github_sync, "resolve_token", return_value=("test-only-token", "test")), \
                patch.object(github_sync.urllib.request, "urlopen", side_effect=open_request):
            first = watch.tick(now=1000)
            self.assertEqual(first["phase"], "waiting_network")
            self.assertEqual(first["backoff"]["attempts"], 1)
            watch.tick(now=1001)
            self.assertEqual(calls, ["GET"])
            restored = team_watch.TeamWatch(REPO, "watch-task", self.home)
            resumed = restored.tick(now=first["next_check_at"])
        self.assertEqual(resumed["phase"], "pending_sync")
        self.assertEqual(resumed["backoff"]["attempts"], 1)
        self.assertFalse(resumed["needs_online"])
        self.assertEqual(calls, ["GET", "GET"])

    def test_default_http429_retains_retry_after_through_string_api_boundary(self):
        self.prepare()
        watch = team_watch.TeamWatch(REPO, "watch-task", self.home)
        calls = []
        def open_request(request, timeout):
            calls.append(request.get_method())
            raise http_error(request, 429, retry_after="120", message="rate limited")
        with patch.object(github_sync, "resolve_token", return_value=("test-only-token", "test")), \
                patch.object(github_sync.urllib.request, "urlopen", side_effect=open_request):
            state = watch.tick(now=1000)
            self.assertEqual(state["phase"], "waiting_network")
            self.assertGreaterEqual(state["next_check_at"], 1120)
            self.assertGreaterEqual(state["backoff"]["next_retry_at"], 1120)
            watch.tick(now=1119)
        self.assertEqual(calls, ["GET"])

    def test_slow_default_get_starts_retry_after_from_actual_failure_time(self):
        self.prepare()
        watch = team_watch.TeamWatch(REPO, "watch-task", self.home)
        clock = [1000.0]
        def open_request(request, timeout):
            clock[0] += 45
            raise http_error(request, 429, retry_after="120", message="rate limited")
        with patch.object(github_sync, "resolve_token", return_value=("test-only-token", "test")), \
                patch.object(github_sync.urllib.request, "urlopen", side_effect=open_request), \
                patch.object(team_watch.time, "time", side_effect=lambda: clock[0]):
            state = watch.tick()
        self.assertEqual(state["phase"], "waiting_network")
        self.assertEqual(state["backoff"]["next_retry_at"], 1165)
        self.assertEqual(state["next_check_at"], 1165)
        self.assertEqual(state["deadline_at"], 1600)

    def test_explicit_synthetic_now_keeps_deterministic_error_timing(self):
        self.prepare()
        watch = team_watch.TeamWatch(REPO, "watch-task", self.home)
        def open_request(request, timeout):
            raise http_error(request, 429, retry_after="120", message="rate limited")
        with patch.object(github_sync, "resolve_token", return_value=("test-only-token", "test")), \
                patch.object(github_sync.urllib.request, "urlopen", side_effect=open_request), \
                patch.object(team_watch.time, "time", return_value=5000):
            state = watch.tick(now=1000)
        self.assertEqual(state["backoff"]["next_retry_at"], 1120)
        self.assertEqual(state["deadline_at"], 1600)

    def test_real_api_error_string_json_does_not_serialize_typed_metadata(self):
        request = github_sync.urllib.request.Request("https://api.github.com/unused")
        original = http_error(request, 429, retry_after="75", message="rate limited")
        original.headers["Authorization"] = "Bearer private-token-value"
        original.private_body_marker = "private-body-value"
        with patch.object(github_sync.urllib.request, "urlopen", side_effect=original):
            data, error, status = github_sync.api("GET", "/unused", token="test-only-token")
        self.assertEqual(data, {"message": "rate limited"})
        self.assertEqual(status, 429)
        self.assertIsInstance(error, str)
        self.assertEqual(error, "rate limited")
        self.assertIs(error.original_error, original)
        encoded = json.dumps({"error": error})
        self.assertEqual(json.loads(encoded), {"error": "rate limited"})
        for forbidden in ("Authorization", "private-token-value", "private-body-value", "original_error", "Retry-After"):
            self.assertNotIn(forbidden, encoded)

    def test_default_api_unknown_put_remains_readback_only_after_restart(self):
        self.prepare(write=True)
        watch = team_watch.TeamWatch(REPO, "watch-task", self.home)
        methods, remote = [], [None]
        def open_request(request, timeout):
            method = request.get_method()
            methods.append(method)
            if request.full_url.endswith("/user"):
                return JsonResponse({"login": "alice"})
            if method == "PUT":
                payload = json.loads(request.data)
                remote[0] = json.loads(base64.b64decode(payload["content"]))
                raise urllib.error.URLError(TimeoutError("reply lost"))
            if remote[0] is None:
                raise http_error(request, 404, message="Not Found")
            return JsonResponse({"sha": NEXT, "content": base64.b64encode(json.dumps(remote[0]).encode()).decode()})
        with patch.object(github_sync, "resolve_token", return_value=("test-only-token", "test")), \
                patch.object(github_sync.urllib.request, "urlopen", side_effect=open_request):
            first = watch.tick(now=1000)
            self.assertEqual(first["phase"], "write_unknown")
            restarted = team_watch.TeamWatch(REPO, "watch-task", self.home)
            state = restarted.tick(now=1060)
            restarted.tick(now=1120)
        self.assertEqual(state["phase"], "watching")
        self.assertIsNone(state["write_intent"])
        self.assertEqual(methods.count("PUT"), 1)

    def test_unknown_put_readback_confirms_once_after_restart(self):
        self.prepare(write=True)
        self.api.unknown_put = True
        state = self.watch.tick(now=1000)
        self.assertEqual(state["phase"], "write_unknown")
        self.assertIsNotNone(state["write_intent"])
        self.assertEqual(len(self.api.puts()), 1)
        restarted = team_watch.TeamWatch(REPO, "watch-task", self.home, api=self.api)
        state = restarted.tick(now=1060)
        self.assertEqual(state["phase"], "watching")
        self.assertIsNone(state["write_intent"])
        self.assertEqual(state["last_remote_sha"], NEXT)
        self.assertEqual(len(self.api.puts()), 1)
        events = json.loads(self.task.events_path.read_text())
        self.assertEqual(events["outbox"]["revision-1"]["status"], "published")

    def test_unknown_put_different_readback_never_sends_second_put(self):
        self.prepare(write=True)
        self.api.unknown_put = True
        self.api.unknown_put_accepted = False
        self.watch.tick(now=1000)
        self.assertEqual(self.watch.tick(now=1060)["phase"], "needs_reconciliation")
        self.watch.tick(now=1120)
        self.assertEqual(len(self.api.puts()), 1)
        events = json.loads(self.task.events_path.read_text())
        self.assertEqual(events["outbox"]["revision-1"]["status"], "pending")

    def test_duplicate_poll_and_unchanged_ledger_produce_no_put(self):
        self.api.data = self.task.inspect()
        self.api.sha = BLOB
        self.prepare(write=True)
        self.watch.tick(now=1000)
        reads = len(self.api.calls)
        self.watch.tick(now=1001)
        self.assertEqual(len(self.api.calls), reads)
        self.watch.tick(now=1060)
        self.assertEqual(self.api.puts(), [])

    def test_cas_409_pauses_without_overwriting_or_retrying(self):
        self.prepare(write=True)
        self.api.conflict = True
        state = self.watch.tick(now=1000)
        self.assertEqual(state["phase"], "needs_reconciliation")
        self.assertEqual(state["last_http_status"], 409)
        self.assertTrue(state["summary"]["pending_merge"])
        before = len(self.api.calls)
        self.watch.tick(now=1060)
        self.assertEqual(len(self.api.calls), before)
        self.assertEqual(len(self.api.puts()), 1)
        self.assertIsNone(self.api.data)

    def test_remote_progress_event_is_summarized_once(self):
        self.api.data = self.task.inspect()
        self.api.sha = BLOB
        self.prepare()
        self.watch.tick(now=1000)
        self.api.data["revision"] = 2
        self.api.data["work_items"]["code"].update(owner="dev", revision=1, status="in_progress")
        self.api.sha = NEXT
        state = self.watch.tick(now=1060)
        self.assertEqual(self.task.inspect()["revision"], 2)
        self.assertEqual(state["summary"]["new_events"], ["remote-" + NEXT])
        self.assertEqual(self.watch.tick(now=1120)["summary"]["new_events"], [])
        self.assertEqual(self.api.puts(), [])

    def test_duplicate_owner_lock_and_creation_identity_prevent_restart(self):
        result = self.prepare()
        with team_watch._owner_lock(self.watch.directory):
            with self.assertRaisesRegex(RuntimeError, "already has an owner"):
                self.watch.tick(now=1000)
        identity = {"pid": 12345, "status": "live", "start_token": "creation-1", "platform": "test"}
        team_tasks._atomic(self.watch.directory / "spawn.json", identity)
        with patch.object(team_watch, "process_identity", return_value=identity), patch.object(team_watch.subprocess, "Popen") as spawn:
            status = self.watch.start(expected_config_sha256=result["state"]["config_sha256"])
        self.assertFalse(status["started"])
        self.assertTrue(status["already_running"])
        spawn.assert_not_called()

    def test_auth_certificate_deadline_and_no_implicit_workflow_actions(self):
        self.prepare()
        with patch.object(team_tasks.TeamTasks, "claim", side_effect=AssertionError("claim forbidden")), patch.object(team_tasks.TeamTasks, "approve", side_effect=AssertionError("approve forbidden")), patch.object(team_tasks.TeamTasks, "record_merge", side_effect=AssertionError("merge forbidden")), patch.object(team_watch.subprocess, "Popen", side_effect=AssertionError("no model or commands")):
            self.watch.tick(now=1000)
        self.assertEqual(self.api.puts(), [])
        self.assertTrue(self.watch.tick(now=1600)["terminal"])
        empty_home = self.enterContext(TemporaryDirectory())
        unqueued = team_tasks.TeamTasks(REPO, "unqueued", empty_home)
        unqueued.init(**setup_payload())
        events = json.loads(unqueued.events_path.read_text())
        events["outbox"]["revision-1"]["status"] = "published"
        team_tasks._atomic(unqueued.events_path, events)
        api = Transport()
        watch = team_watch.TeamWatch(REPO, "unqueued", empty_home, api=api)
        watch.prepare(actor="alice", branch="main", interval_seconds=60,
                      authorize_remote_write=True, now=1000)
        watch.tick(now=1000)
        self.assertEqual(api.puts(), [])
        for error, expected in ((team_watch.TypedTransportError(http_status=401), "needs_auth"),
                                (ssl.SSLCertVerificationError("bad certificate"), "permanent_error")):
            home = self.enterContext(TemporaryDirectory())
            task = team_tasks.TeamTasks(REPO, "network", home)
            task.init(**setup_payload())
            api = Transport()
            api.read_error = error
            watch = team_watch.TeamWatch(REPO, "network", home, api=api)
            watch.prepare(actor="alice", branch="main", interval_seconds=60, now=1000)
            self.assertEqual(watch.tick(now=1000)["phase"], expected)
            self.assertEqual(api.puts(), [])


if __name__ == "__main__":
    unittest.main()

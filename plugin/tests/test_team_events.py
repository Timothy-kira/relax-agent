"""Structured worker notifications remain notifications, never executable authority."""
import copy
import base64
import hashlib
import hmac
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_team_tasks import REPO, HEAD, BASE, setup_payload
import team_events
import team_tasks


class TeamEventTests(unittest.TestCase):
    def setUp(self):
        self.home = self.enterContext(TemporaryDirectory())
        self.task = team_tasks.TeamTasks(REPO, "shared", self.home)
        self.task.init(**setup_payload())
        self.events = team_events.TeamEvents(REPO, "shared", self.home)

    def emit(self, **overrides):
        payload = {"sender": {"agent_id": "dev-worker", "github_login": "dev", "role": "worker"},
                   "recipient": "alice-reviewer", "kind": "progress", "work_item": "code",
                   "task_revision": 1, "source_binding": {"head_sha": HEAD,
                   "integration_base_sha": BASE, "requirements_revision": "requirements@v1", "policy_revision": 1}}
        payload.update(overrides)
        return self.events.emit(**payload)

    def test_hook_outbox_survives_restart_and_deduplicates(self):
        first = self.emit(event_id="a" * 32)
        restored = team_events.TeamEvents(REPO, "shared", self.home)
        self.assertEqual(restored.pending(), [first])
        self.assertEqual(self.emit(event_id="a" * 32), first)
        with self.assertRaisesRegex(team_tasks.TeamTaskError, "different content"):
            self.emit(event_id="a" * 32, kind="blocked")
        self.assertEqual(len(restored.pending()), 1)

    def test_sender_identity_and_explicit_review_roles_are_enforced(self):
        event = self.emit()["event"]
        with self.assertRaisesRegex(team_tasks.TeamTaskError, "actor"):
            self.events.receive(event, authenticated_actor="alice")
        with self.assertRaisesRegex(team_tasks.TeamTaskError, "assert a review"):
            self.emit(kind="reviewed")
        with self.assertRaisesRegex(team_tasks.TeamTaskError, "leader"):
            self.emit(kind="reviewed", sender={"agent_id": "dev-review", "github_login": "dev", "role": "reviewer"})

    def test_member_can_be_worker_or_reviewer_but_never_adds_approval_votes(self):
        for role, agent in (("worker", "alice-worker"), ("reviewer", "alice-reviewer")):
            row = self.emit(kind="reviewed" if role == "reviewer" else "progress",
                            sender={"agent_id": agent, "github_login": "alice", "role": role})
            delivered = self.events.receive(row["event"], authenticated_actor="alice")
            self.assertFalse(delivered["merge_authorized"])
        self.assertEqual(self.task.inspect()["approvals"], {})
        self.assertEqual(len(self.events.read()["agents"]), 2)

    def test_local_cursor_replays_missed_events_without_duplicate_execution(self):
        event = self.emit()["event"]
        self.events.receive(event, authenticated_actor="dev")
        self.assertTrue(self.events.receive(event, authenticated_actor="dev")["duplicate"])
        first = self.events.read(limit=1)
        restored = team_events.TeamEvents(REPO, "shared", self.home)
        self.assertEqual(restored.read(after_cursor=first["next_cursor"])["events"], [])
        self.assertFalse(first["events"][0]["executes_work"])
        self.assertEqual(first["model_calls"], 0)

    def test_sequence_not_wall_clock_controls_latest_progress(self):
        early = self.emit(kind="claimed")["event"]
        late = self.emit(kind="submitted")["event"]
        early["occurred_at"] = "2099-01-01T00:00:00Z"
        self.events.receive(late, authenticated_actor="dev")
        self.events.receive(early, authenticated_actor="dev")
        self.assertEqual(self.events.read()["agents"]["dev-worker"]["phase"], "submitted")

    def test_stale_requirements_remain_archived_without_becoming_current(self):
        event = self.emit()["event"]
        event["source_binding"]["requirements_revision"] = "old-requirements"
        result = self.events.receive(event, authenticated_actor="dev")
        self.assertTrue(result["stale"])
        self.assertEqual(result["authority"], "notification_only")

    def test_private_paths_and_arbitrary_message_commands_are_not_shared_fields(self):
        event = self.emit()["event"]
        event["command"] = "do not execute"
        with self.assertRaisesRegex(team_tasks.TeamTaskError, "schema"):
            self.events.receive(event, authenticated_actor="dev")
        with self.assertRaises(team_tasks.TeamTaskError):
            self.emit(evidence=[{"id": "C:/private", "sha256": "e" * 64}])

    def test_signed_delivery_checks_exact_body_before_parsing(self):
        body = json.dumps({"repository": {"full_name": REPO}}).encode()
        secret = b"test-only-webhook-secret"
        signature = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
        result = team_events.validate_webhook(body, signature=signature, secret=secret, delivery_id="d" * 32)
        self.assertEqual(result["body_sha256"], hashlib.sha256(body).hexdigest())
        with self.assertRaisesRegex(team_tasks.TeamTaskError, "signature"):
            team_events.validate_webhook(body + b" ", signature=signature, secret=secret, delivery_id="d" * 32)

    def delivery(self, event=None):
        event = event or self.emit()["event"]
        path = f".kaggle-agent/team-tasks/shared/events/{event['event_id']}.json"
        payload = {"repository": {"full_name": REPO}, "sender": {"login": "dev"},
                   "ref": "refs/heads/main", "after": HEAD, "commits": [{"added": [path]}]}
        raw = json.dumps(event).encode()
        content = {"encoding": "base64", "content": base64.b64encode(raw).decode(),
                   "sha": hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()}
        return payload, content, event

    def consume(self, payload, api, delivery_id="e" * 32):
        body = json.dumps(payload).encode(); secret = b"test-only-webhook-secret"
        signature = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
        return self.events.receive_webhook(body, secret=secret, signature=signature,
            delivery_id=delivery_id, branch="main", api=api)

    def test_webhook_receives_pinned_event_and_deduplicates_without_work_or_votes(self):
        payload, content, event = self.delivery()
        api = mock.Mock(return_value=(content, "", 200))
        result = self.consume(payload, api)
        self.assertTrue(result["ok"])
        self.assertEqual(self.events.read()["events"][0]["event"], event)
        self.assertIn("?ref=" + HEAD, api.call_args.args[1])
        self.assertEqual(api.call_args.args[0], "GET")
        self.assertTrue(self.consume(payload, api)["duplicate"])
        self.assertEqual(api.call_count, 1)
        self.assertEqual(self.task.inspect()["approvals"], {})

    def test_webhook_offline_preserves_pending_then_explicit_read_recovers(self):
        payload, content, event = self.delivery()
        api = mock.Mock(side_effect=[(None, "offline", 0), (content, "", 200)])
        self.assertTrue(self.consume(payload, api)["pending_delivery"])
        self.assertEqual(self.events.read()["events"], [])
        self.assertTrue(self.consume(payload, api)["ok"])
        self.assertEqual(self.events.read()["events"][0]["event"]["event_id"], event["event_id"])
        self.assertEqual(api.call_count, 2)

    def test_webhook_does_not_fetch_other_repository_branch_or_member(self):
        payload, content, event = self.delivery()
        for key, value in (("repository", {"full_name": "other/project"}),
                           ("ref", "refs/heads/other"), ("sender", {"login": "mallory"})):
            wrong = copy.deepcopy(payload); wrong[key] = value
            api = mock.Mock()
            with self.subTest(key=key), self.assertRaises(team_tasks.TeamTaskError):
                self.consume(wrong, api)
            api.assert_not_called()

    def test_webhook_rejects_tampered_blob_and_sender_impersonation(self):
        payload, content, event = self.delivery()
        wrong = dict(content, sha="f" * 40)
        with self.assertRaisesRegex(team_tasks.TeamTaskError, "immutable"):
            self.consume(payload, mock.Mock(return_value=(wrong, "", 200)))
        payload["sender"]["login"] = "alice"
        with self.assertRaisesRegex(team_tasks.TeamTaskError, "actor"):
            self.consume(payload, mock.Mock(return_value=(content, "", 200)), "a" * 32)
        self.assertEqual(self.events.read()["events"], [])

    def test_webhook_real_default_github_adapter_and_cli_file_boundary(self):
        import os
        import github_sync
        payload, content, event = self.delivery()
        body = json.dumps(payload).encode(); secret = "test-only-webhook-secret"
        signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        path = Path(self.home) / "delivery.json"; path.write_bytes(body)
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(content).encode()
        response.__enter__.return_value.getcode.return_value = 200
        with mock.patch.dict(os.environ, {"RELAX_AGENT_WEBHOOK_SECRET": secret}), \
             mock.patch.object(github_sync, "resolve_token", return_value=("test-only-token", "fixture")), \
             mock.patch.object(github_sync.urllib.request, "urlopen", return_value=response) as request:
            result = self.events.webhook_file(payload_file=str(path), signature=signature,
                                              delivery_id="d" * 32, branch="main")
        self.assertTrue(result["ok"])
        self.assertIn("ref=" + HEAD, request.call_args.args[0].full_url)
        self.assertEqual(self.events.read()["events"][0]["event"], event)

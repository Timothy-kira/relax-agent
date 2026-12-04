"""Offline event tests; never send a real chat message or start a real model turn."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import codex_chat_event as event

THREAD = "00000000-0000-4000-8000-000000000001"


class ChatEventTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="ka-chat-event-fixture-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.auth = self.root / "auth.json"
        self.auth.write_text(json.dumps({"authorized": True, "thread_id": THREAD,
            "allowed_thread_id": THREAD, "authorization_source": "fixture human request",
            "user_request": "fixture current-chat notification authorization"}))
        self.manifest = self.root / ".mcp.json"
        self.manifest.write_text("{}")
        (self.root / "server.mjs").write_text("// fixture only")
        self.arguments = dict(thread_id=THREAD, event_id="fixture-stage-1", prompt="Fixture stage event",
                              receipt_dir=self.root / "receipts", authorization_receipt=self.auth)
        self.calls = []
        test = self

        class Client:
            call_may_have_been_sent = False
            def __init__(self, *args, **kwargs):
                self.manifest_path = test.manifest
                self.owner = types.SimpleNamespace(closed=False)
            def __enter__(self): return self
            def __exit__(self, *unused): self.owner.closed = True
            def tools(self): return {"send_message_to_thread": {}}
            def send_event(self, thread, prompt):
                self.call_may_have_been_sent = True
                test.calls.append((thread, prompt))
                return {"result": {"isError": False, "content": [{"type": "text", "text": "fixture accepted"}]}}

        self.Client = Client

    def test_accepted_is_not_delivery_or_idle_wakeup(self):
        with patch.object(event, "OfficialMcpClient", self.Client):
            result = event.dispatch_event(**self.arguments)
        self.assertEqual(result["status"], "accepted")
        self.assertFalse(result["delivery_verified"])
        self.assertFalse(result["idle_wakeup_verified"])
        self.assertTrue(result["owned_process_tree_closed"])
        self.assertEqual(len(self.calls), 1)
        saved = Path(result["receipt_path"]).read_text()
        self.assertNotIn("fixture accepted", saved)
        self.assertNotIn("Fixture stage event", saved)

    def test_duplicate_never_calls_backend_again(self):
        with patch.object(event, "OfficialMcpClient", self.Client):
            first = event.dispatch_event(**self.arguments)
            second = event.dispatch_event(**self.arguments)
        self.assertEqual(first["status"], "accepted")
        self.assertEqual(second["status"], "duplicate")
        self.assertFalse(second["retry_allowed"])
        self.assertEqual(len(self.calls), 1)

    def test_wrong_thread_is_rejected_before_backend_or_receipt(self):
        with patch.object(event, "OfficialMcpClient") as client:
            with self.assertRaises(ValueError):
                event.dispatch_event(**dict(self.arguments, thread_id="00000000-0000-4000-8000-000000000002"))
        client.assert_not_called()
        self.assertFalse((self.root / "receipts").exists())

    def test_changed_human_authorization_is_rejected(self):
        with self.assertRaises(ValueError):
            event.dispatch_event(**dict(self.arguments, expected_authorization_sha256="0" * 64))

    def test_matching_authorization_hash_is_recorded(self):
        wanted = hashlib.sha256(self.auth.read_bytes()).hexdigest()
        with patch.object(event, "OfficialMcpClient", self.Client):
            result = event.dispatch_event(**dict(self.arguments, expected_authorization_sha256=wanted))
        self.assertEqual(result["authorization_receipt_sha256"], wanted)

    def test_timeout_is_unknown_and_not_retried(self):
        class TimeoutClient(self.Client):
            def send_event(self, *args):
                self.call_may_have_been_sent = True
                raise TimeoutError("fixture uncertainty")
        with patch.object(event, "OfficialMcpClient", TimeoutClient):
            first = event.dispatch_event(**self.arguments)
            second = event.dispatch_event(**self.arguments)
        self.assertEqual(first["status"], "unknown")
        self.assertEqual(second["prior_status"], "unknown")
        self.assertFalse(second["retry_allowed"])

    def test_explicit_app_rejection_is_not_approval_bypassed(self):
        class RejectClient(self.Client):
            def send_event(self, *args):
                self.call_may_have_been_sent = True
                return {"result": {"isError": True, "content": []}}
        with patch.object(event, "OfficialMcpClient", RejectClient):
            result = event.dispatch_event(**self.arguments)
        self.assertEqual(result["status"], "rejected")
        self.assertFalse(result["retry_allowed"])
        self.assertFalse(result["delivery_verified"])

    def test_crash_after_claim_is_not_resubmitted(self):
        receipt_root = self.root / "receipts"
        identity = hashlib.sha256((THREAD + "\0fixture-stage-1").encode()).hexdigest()
        (receipt_root / identity).mkdir(parents=True)
        with patch.object(event, "OfficialMcpClient") as client:
            result = event.dispatch_event(**self.arguments)
        self.assertEqual(result["status"], "duplicate")
        self.assertEqual(result["prior_status"], "unknown")
        client.assert_not_called()

    def test_message_scope_and_size_are_bounded(self):
        for changed in ({"event_kind": "publish_project"}, {"prompt": "x" * 16385}, {"timeout_seconds": 61}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                event.dispatch_event(**dict(self.arguments, **changed))

    def test_missing_official_host_environment_is_not_discovered(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(event, "official_manifest") as manifest:
            with self.assertRaisesRegex(ValueError, "no endpoint discovery"):
                event.OfficialMcpClient(self.root)
        manifest.assert_not_called()

    def test_only_real_thread_metadata_and_no_model_override(self):
        client = object.__new__(event.OfficialMcpClient)
        calls = []
        client.request = lambda method, params: calls.append((method, params))
        client.send_event(THREAD, "fixture")
        method, parameters = calls[0]
        self.assertEqual(method, "tools/call")
        self.assertEqual(parameters["_meta"], {"openai/threadId": THREAD})
        self.assertEqual(parameters["arguments"], {"threadId": THREAD, "prompt": "fixture"})


if __name__ == "__main__":
    unittest.main()

"""Offline provider-identity/ownership tests for the native shared-pool tool."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import colab_accounts
import colab_transport
import kaggle_server as server
import resource_pool
import resource_pool_tools as tools


class ResourcePoolToolsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        patch = mock.patch.dict(os.environ, {"KAGGLE_AGENT_HOME": str(self.home)})
        patch.start(); self.addCleanup(patch.stop)
        patch = mock.patch.object(server, "_account_username", side_effect=lambda name: "Owner" if name == "saved-alias" else "")
        patch.start(); self.addCleanup(patch.stop)
        patch = mock.patch.object(colab_transport, "is_windows", return_value=False)
        patch.start(); self.addCleanup(patch.stop)

    def call(self, **args):
        return server.safe_tool_call(tools.TOOL_NAME, args)

    def kaggle(self, **more):
        return self.call(action="admit", provider="kaggle", account="saved-alias",
            notebook_ref="Owner/notebook", run_id="unique-run", accelerator="cpu", thread_id="chat-A", **more)

    def observation(self, state):
        return {"confirmed": True, "source": "provider", "reference": "owner/notebook/v2", "observed_state": state}

    def profile(self):
        profile = colab_accounts.manage({"action": "add", "name": "colab-alias", "transport": "native"})["account"]
        with colab_accounts._transaction() as data:
            data["accounts"]["colab-alias"]["verified_email"] = "fixture@example.com"
        return profile

    def test_native_schema_registered_exactly_once(self):
        self.assertEqual([item["name"] for item in server.TOOLS].count(tools.TOOL_NAME), 1)

    def test_kaggle_alias_resolves_to_canonical_username_without_account_switch(self):
        with mock.patch.object(server, "run_kaggle", side_effect=AssertionError("Cloud endpoint called")):
            result = self.kaggle()
        self.assertFalse(result["isError"])
        claim = result["structuredContent"]["claim"]
        self.assertEqual(claim["account_id"], "owner")
        self.assertEqual(claim["notebook_ref"], "owner/notebook")
        self.assertEqual(claim["thread_id"], "chat-A")

    def test_unknown_username_never_uses_alias_as_registry_identity(self):
        result = self.call(action="admit", provider="kaggle", account="unknown-label",
            notebook_ref="unknown-label/notebook", run_id="run", accelerator="cpu")
        self.assertTrue(result["isError"])
        self.assertEqual(resource_pool.status()["claims"], [])

    def test_colab_alias_verified_email_and_id_share_one_namespace_and_limit(self):
        profile = self.profile()
        for number, account in enumerate(("colab-alias", "fixture@example.com", profile["id"])):
            result = self.call(action="admit", provider="colab", account=account,
                notebook_ref="session-" + str(number), run_id="run-" + str(number),
                accelerator="cpu", thread_id="chat-A")
            self.assertEqual(result["isError"], number == 2)
        claims = resource_pool.status()["claims"]
        self.assertEqual({value["account_id"] for value in claims}, {profile["id"]})
        self.assertEqual(len(claims), 2)

    def test_manual_external_colab_claim_blocks_rename_and_remove(self):
        self.profile()
        result = self.call(action="register", provider="colab", account="colab-alias",
            notebook_ref="existing-session", run_id="existing", accelerator="cpu", thread_id="chat-A")
        self.assertFalse(result["isError"])
        for action in ("rename", "remove"):
            with self.assertRaises(colab_accounts.AccountError):
                colab_accounts.manage({"action": action, "name": "colab-alias", "new_name": "replacement"})

    def test_other_chat_cannot_release_claim_without_explicit_manual_observation(self):
        claim = self.kaggle()["structuredContent"]["claim"]
        failed = self.call(action="release", claim_id=claim["id"], final_state="completed",
            thread_id="chat-B", evidence=self.observation("completed"))
        self.assertTrue(failed["isError"])
        manual = {**self.observation("completed"), "source": "manual"}
        accepted = self.call(action="release", claim_id=claim["id"], final_state="completed",
            thread_id="chat-B", evidence=manual, manual_override=True)
        self.assertFalse(accepted["isError"])
        self.assertEqual(accepted["structuredContent"]["claim"]["state"], "completed")

    def test_external_claim_requires_separate_external_confirmation(self):
        result = self.call(action="register", provider="kaggle", account="saved-alias",
            notebook_ref="owner/notebook", run_id="external", accelerator="cpu", thread_id="chat-A")
        claim = result["structuredContent"]["claim"]
        args = {"action": "release", "claim_id": claim["id"], "final_state": "completed",
                "thread_id": "chat-A", "evidence": self.observation("completed")}
        self.assertTrue(self.call(**args)["isError"])
        self.assertFalse(self.call(**args, confirm_external=True)["isError"])

    def test_unknown_submission_cannot_be_claimed_not_submitted(self):
        claim = self.kaggle()["structuredContent"]["claim"]
        self.assertFalse(self.call(action="update", claim_id=claim["id"], state="unknown", thread_id="chat-A")["isError"])
        result = self.call(action="release", claim_id=claim["id"], final_state="not_submitted", thread_id="chat-A",
            evidence={"confirmed": True, "source": "owner", "reference": "local-receipt.json",
                "observed_state": "not_submitted", "remote_request_issued": False})
        self.assertTrue(result["isError"])
        self.assertEqual(resource_pool.status(active_only=True)["claims"][0]["state"], "unknown")

    def test_filter_requires_account_and_rejects_raw_namespace_or_truthy_strings(self):
        for args in ({"provider": "kaggle"}, {"active_only": "false"}, {"account_id": "owner"}):
            self.assertTrue(self.call(**args)["isError"])

    def test_real_stdio_pool_enumeration_and_empty_status(self):
        requests = [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": tools.TOOL_NAME, "arguments": {"action": "list"}}}]
        response = subprocess.run([sys.executable, "-B", str(Path(server.__file__))],
            input="".join(json.dumps(value) + "\n" for value in requests), capture_output=True,
            encoding="utf-8", env=dict(os.environ), timeout=20, check=False)
        self.assertEqual(response.returncode, 0, response.stderr)
        values = {row["id"]: row["result"] for row in map(json.loads, response.stdout.splitlines())}
        self.assertIn(tools.TOOL_NAME, {item["name"] for item in values[1]["tools"]})
        self.assertEqual(values[2]["structuredContent"]["claims"], [])
        self.assertFalse(values[2]["structuredContent"]["automatic_expiry"])


if __name__ == "__main__":
    unittest.main()

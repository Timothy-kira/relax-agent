"""Offline checks for the CLI migration and the unchanged Kaggle MCP surface."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import colab_accounts
import colab_jobs
import colab_transport
import kaggle_cli
import kaggle_server


class ColabCLITests(unittest.TestCase):
    plan = ["--account", "fixture", "--script", "remote.py", "--competition", "tree", "--declares", "node"]

    def call(self, *argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                code = kaggle_cli.main(list(argv))
            except SystemExit as exc:
                code = exc.code
        return code, stdout.getvalue(), stderr.getvalue()

    def test_no_colab_mcp_registration(self):
        names = {tool["name"] for tool in kaggle_server.TOOLS}
        self.assertFalse(any(name.startswith("colab_") for name in names))
        self.assertTrue({"kaggle_kernel_batch", "kaggle_stage_watch", "experiment_resource_pool"} <= names)

    def test_accounts_list_and_doctor_use_isolated_store_without_authentication(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"KAGGLE_AGENT_HOME": home}), \
                mock.patch.object(colab_transport, "run_colab") as remote:
            status, output, _ = self.call("colab", "accounts", "list")
            self.assertEqual(status, 0)
            self.assertEqual(json.loads(output)["accounts"], [])
            status, output, _ = self.call("colab", "doctor")
            self.assertEqual(status, 0)
            self.assertEqual(json.loads(output)["status"], "needs_setup")
        remote.assert_not_called()

    def test_account_management_forwards_argv_without_kaggle_credentials(self):
        with mock.patch.object(colab_accounts, "manage", return_value={"status": "renamed"}) as manage, \
                mock.patch.object(kaggle_cli.credentials, "resolve_token") as kaggle_auth:
            self.assertEqual(self.call("colab", "accounts", "rename", "old", "new")[0], 0)
        manage.assert_called_once_with({"action": "rename", "name": "old", "new_name": "new"})
        kaggle_auth.assert_not_called()

    def test_plan_and_launch_use_same_payload_and_attach_watch(self):
        flags = self.plan + ["--accelerator", "T4", "--script-arg=--probe", "--artifact", "/content/out.zip"]
        flags += ["--input", "data one", "/content/first", "--input", "data two", "/content/other data"]
        digest = "a" * 64
        with mock.patch.object(colab_jobs, "plan", return_value={"plan_sha256": digest}) as plan, \
                mock.patch.object(colab_jobs, "launch", return_value={"phase": "starting"}) as launch:
            self.assertEqual(self.call("colab", "plan", *flags)[0], 0)
            self.assertEqual(self.call("colab", "launch", *flags, "--run-id", "fixture-run",
                                       "--expected-plan-sha256", digest, "--thread-id", "chat-id",
                                       "--authorization-receipt", "receipt.json")[0], 0)
        prepared = plan.call_args.args[0]
        self.assertEqual(prepared["account"], "fixture")
        self.assertEqual(prepared["script_args"], ["--probe"])
        self.assertEqual(prepared["inputs"], [["data one", "/content/first"], ["data two", "/content/other data"]])
        launch.assert_called_once_with({**prepared, "run_id": "fixture-run", "expected_plan_sha256": digest,
                                        "watch": {"thread_id": "chat-id", "authorization_receipt": "receipt.json",
                                                  "interval_seconds": 180, "max_events": 3}})

    def test_rejects_missing_identity_unknown_flags_or_missing_authorization(self):
        with mock.patch.object(colab_jobs, "plan") as plan, mock.patch.object(colab_jobs, "launch") as launch:
            for flags in (self.plan[2:], self.plan + ["--force"], self.plan + ["--accelerator", "B200"]):
                self.assertEqual(self.call("colab", "plan", *flags)[0], 2)
            self.assertEqual(self.call("colab", "launch", *self.plan, "--run-id", "run")[0], 2)
        plan.assert_not_called()
        launch.assert_not_called()

    def test_run_management_and_redaction(self):
        with mock.patch.object(colab_jobs, "status", return_value={"phase": "running"}) as status, \
                mock.patch.object(colab_jobs, "logs", return_value={"token": "hidden", "text": "visible"}) as logs, \
                mock.patch.object(colab_jobs, "stop", return_value={"phase": "stop_requested"}) as stop:
            self.assertEqual(self.call("colab", "status", "fixture-run")[0], 0)
            code, output, _ = self.call("colab", "logs", "fixture-run", "--max-characters", "500")
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(output), {"token": "[REDACTED]", "text": "visible"})
            self.assertEqual(self.call("colab", "stop", "fixture-run")[0], 0)
        status.assert_called_once_with(run_id="fixture-run")
        logs.assert_called_once_with(run_id="fixture-run", max_characters=500)
        stop.assert_called_once_with(run_id="fixture-run")


if __name__ == "__main__":
    unittest.main()

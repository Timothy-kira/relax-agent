"""CLI setup, identity and explicit remote-write boundaries."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import kaggle_cli
import team_cli
import team_tasks
import run_resume
import relax_agent


class TeamCliTests(unittest.TestCase):
    def test_webhook_pending_result_is_not_reported_as_delivery_success(self):
        payload = {"repo": "example/project", "task_id": "shared-task",
                   "payload_file": "notification.json", "signature": "sha256=example",
                   "delivery_id": "delivery-example-1234", "branch": "main"}
        with mock.patch.object(team_cli, "TeamEvents") as cls:
            cls.return_value.webhook_file.return_value = {"ok": False, "pending_read": True}
            code, result = self.invoke(["events-webhook", "--json", json.dumps(payload)])
        self.assertEqual(code, 2)
        self.assertFalse(result["ok"])
        cls.return_value.webhook_file.assert_called_once_with(payload_file="notification.json",
            signature="sha256=example", delivery_id="delivery-example-1234", branch="main")

    def invoke(self, args, entry=team_cli.main):
        stream = io.StringIO()
        with redirect_stdout(stream):
            code = entry(args)
        return code, json.loads(stream.getvalue())

    def test_missing_leaders_and_quorum_require_setup_instead_of_defaults(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {"KAGGLE_AGENT_HOME": directory}):
            code, result = self.invoke(["init", "--repo", "example/project", "--task-id", "shared-task"])
        self.assertEqual(code, 2)
        self.assertTrue(result["needs_setup"])
        self.assertIn("leaders", result["required"])
        self.assertIn("quorum", result["required"])

    def test_json_file_cannot_authorize_its_own_publication(self):
        payload = {"repo": "example/project", "task_id": "shared-task", "authorized": True}
        with mock.patch.object(team_tasks, "dispatch") as dispatch:
            code, result = self.invoke(["sync", "--json", json.dumps(payload)])
        self.assertEqual(code, 2)
        self.assertTrue(result["needs_authorization"])
        dispatch.assert_not_called()

    def test_explicit_sync_authorization_reaches_only_the_selected_task(self):
        expected = {"repo": "example/project", "task_id": "shared-task", "authorized": True}
        with mock.patch.object(team_tasks, "dispatch", return_value={"ok": True}) as dispatch:
            code, _ = self.invoke(["sync", "--repo", "example/project", "--task-id", "shared-task",
                                   "--authorize-remote-write"])
        self.assertEqual(code, 0)
        dispatch.assert_called_once_with("sync", expected)

    def test_conflicting_repo_file_mapping_refuses_before_dispatch(self):
        with mock.patch.object(team_tasks, "dispatch") as dispatch:
            code, _ = self.invoke(["inspect", "--repo", "example/project", "--json",
                                   json.dumps({"repo": "other/project", "task_id": "shared-task"})])
        self.assertEqual(code, 2)
        dispatch.assert_not_called()

    def test_local_utf8_setup_is_read_without_shell_interpolation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "task setup.json"
            path.write_text(json.dumps({"repo": "example/project", "task_id": "shared-task"}), encoding="utf-8")
            with mock.patch.object(team_tasks, "dispatch", return_value={"ok": True}) as dispatch:
                code, _ = self.invoke(["inspect", "--json", "@" + str(path)])
        self.assertEqual(code, 0)
        dispatch.assert_called_once_with("inspect", {"repo": "example/project", "task_id": "shared-task"})

    def test_oversized_setup_is_rejected_without_dispatch(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "large.json"
            path.write_bytes(b" " * (1024 * 1024 + 1))
            with mock.patch.object(team_tasks, "dispatch") as dispatch:
                code, _ = self.invoke(["inspect", "--json", "@" + str(path)])
        self.assertEqual(code, 2)
        dispatch.assert_not_called()

    def test_native_team_command_routes_to_the_business_adapter(self):
        with mock.patch.object(team_tasks, "dispatch", return_value={"ok": True}) as dispatch:
            code, _ = self.invoke(["team", "inspect", "--repo", "example/project", "--task-id", "shared-task"], kaggle_cli.main)
        self.assertEqual(code, 0)
        dispatch.assert_called_once()

    def test_relax_agent_entry_reuses_the_same_local_team_route(self):
        with mock.patch.object(team_tasks, "dispatch", return_value={"ok": True}) as dispatch:
            code, _ = self.invoke(["team", "inspect", "--repo", "example/project", "--task-id", "shared-task"], relax_agent.main)
        self.assertEqual(code, 0)
        dispatch.assert_called_once_with("inspect", {"repo": "example/project", "task_id": "shared-task"})

    def test_native_runs_inspect_routes_without_provider_calls(self):
        with mock.patch.object(run_resume, "inspect_run", return_value={"phase": "not_resumed", "model_calls": 0}) as inspect:
            code, result = self.invoke(["runs", "inspect", "--receipt", "fixture.json"], kaggle_cli.main)
        self.assertEqual(code, 0)
        self.assertEqual(result["model_calls"], 0)
        inspect.assert_called_once_with("fixture.json", account=None)

    def test_watch_prepare_is_local_and_does_not_start_owner(self):
        payload = {"repo": "example/project", "task_id": "shared-task",
                   "actor": "alice", "branch": "main"}
        with mock.patch.object(team_cli, "TeamWatch") as cls:
            cls.return_value.prepare.return_value = {"state": {"phase": "prepared"}}
            code, _ = self.invoke(["watch-prepare", "--json", json.dumps(payload)])
        self.assertEqual(code, 0)
        cls.return_value.prepare.assert_called_once_with(actor="alice", branch="main", authorize_remote_write=False)
        cls.return_value.start.assert_not_called()

    def test_watch_file_cannot_authorize_persistent_remote_writes(self):
        payload = {"repo": "example/project", "task_id": "shared-task",
                   "actor": "alice", "branch": "main", "authorize_remote_write": True}
        with mock.patch.object(team_cli, "TeamWatch") as cls:
            code, result = self.invoke(["watch-prepare", "--json", json.dumps(payload)])
        self.assertEqual(code, 2)
        self.assertTrue(result["needs_authorization"])
        cls.return_value.prepare.assert_not_called()

    def test_watch_explicit_write_permission_is_saved_only_at_prepare(self):
        payload = {"repo": "example/project", "task_id": "shared-task",
                   "actor": "alice", "branch": "main"}
        with mock.patch.object(team_cli, "TeamWatch") as cls:
            cls.return_value.prepare.return_value = {"state": {"phase": "prepared"}}
            code, _ = self.invoke(["watch-prepare", "--authorize-remote-write", "--json", json.dumps(payload)])
        self.assertEqual(code, 0)
        cls.return_value.prepare.assert_called_once_with(actor="alice", branch="main", authorize_remote_write=True)

    def test_watch_start_uses_reviewed_config_hash(self):
        payload = {"repo": "example/project", "task_id": "shared-task",
                   "expected_config_sha256": "a" * 64}
        with mock.patch.object(team_cli, "TeamWatch") as cls:
            cls.return_value.start.return_value = {"started": True}
            code, _ = self.invoke(["team", "watch-start", "--json", json.dumps(payload)], kaggle_cli.main)
        self.assertEqual(code, 0)
        cls.return_value.start.assert_called_once_with(expected_config_sha256="a" * 64)

    def test_watch_status_and_stop_do_not_start_or_sync(self):
        for action, method in (("watch-status", "status"), ("watch-stop", "stop")):
            with self.subTest(action=action), mock.patch.object(team_cli, "TeamWatch") as cls:
                getattr(cls.return_value, method).return_value = {}
                code, _ = self.invoke([action, "--repo", "example/project", "--task-id", "shared-task"])
                self.assertEqual(code, 0)
                getattr(cls.return_value, method).assert_called_once_with()
                cls.return_value.start.assert_not_called()


if __name__ == "__main__":
    unittest.main()

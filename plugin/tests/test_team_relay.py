"""Continuity stays under team, with exact snapshots and private archive checks."""
import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import experiment_tree
import github_artifact_store
import handoff
import team_cli
import team_relay
from test_github_artifact_store import FakeGitHub, FakeTransfer, REPO


class TeamRelayTests(unittest.TestCase):
    def setUp(self):
        self.home = self.enterContext(TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {"KAGGLE_AGENT_HOME": self.home}))
        self.competition = "relay-example"

    def test_partial_checkpoint_preserves_goals_constraints_and_quota_as_of(self):
        first = team_relay.checkpoint(self.competition, meta={"task": "implement contract", "constraints": ["CPU only"],
            "quota_at_write": {"gpu_hours": 4, "as_of": "2026-11-08T00:00:00Z"}, "environment": {"torch": "2.11"}})
        tree = Path(experiment_tree.tree_path_resolved(self.competition))
        before = tree.read_bytes() if tree.exists() else None
        second = team_relay.checkpoint(self.competition, meta={"next": "review results"})
        self.assertEqual(second["meta"]["constraints"], first["meta"]["constraints"])
        self.assertEqual(second["meta"]["quota_at_write"], first["meta"]["quota_at_write"])
        self.assertEqual(second["meta"]["environment"], {"torch": "2.11"})
        self.assertEqual(tree.read_bytes() if tree.exists() else None, before)

    def test_old_document_is_preserved_and_new_checkpoints_are_discoverable(self):
        path = Path(handoff.handoff_path(self.competition))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("legacy useful notes", encoding="utf-8")
        self.assertEqual(team_relay.resume(self.competition)["legacy_document"], "legacy useful notes")
        self.assertEqual(path.read_text(), "legacy useful notes")
        self.assertIn(self.competition, [row["competition"] for row in team_relay.status()["checkpoints"]])

    def test_team_cli_resume_requires_no_new_repo_or_leader_setup(self):
        stream = io.StringIO()
        with redirect_stdout(stream):
            code = team_cli.main(["resume", "--json", json.dumps({"competition": self.competition})])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stream.getvalue())["result"]["competition"], self.competition)

    def test_sync_permission_and_exact_export_review_precede_network(self):
        with mock.patch.object(github_artifact_store, "GitHubArchive") as cls:
            with self.assertRaisesRegex(team_relay.TeamTaskError, "authorization"):
                team_relay.sync(self.competition, repo=REPO)
            preview = team_relay.sync(self.competition, repo=REPO, authorized=True)
        cls.assert_not_called()
        self.assertTrue(preview["needs_content_review"])

    def test_sync_uses_real_archive_validation_and_frozen_sha_source_version(self):
        api = FakeGitHub(); transfer = FakeTransfer(api)
        archive = github_artifact_store.GitHubArchive(REPO, root=Path(self.home), api=api, transfer=transfer)
        archive.configure(actor="alice", authorized=True)
        preview = team_relay.sync(self.competition, repo=REPO, authorized=True)
        with mock.patch.object(github_artifact_store, "GitHubArchive", return_value=archive):
            result = team_relay.sync(self.competition, repo=REPO, authorized=True,
                                     reviewed_sha256=preview["export_sha256"])
        self.assertEqual(result["export_sha256"], preview["export_sha256"])
        self.assertEqual(result["reference"]["source_version"], preview["export"]["tree_sha256"])
        self.assertEqual(result["reference"]["revision"], "checkpoint-" + preview["export_sha256"][:24] + "@1")
        self.assertTrue(any(method == "PUT" for method, path, body in api.calls))

    def test_local_workspace_stays_local_and_other_private_paths_block_export(self):
        team_relay.checkpoint(self.competition, meta={"workspace": "C:/private/work", "task": "implement"})
        preview = team_relay.sync(self.competition, repo=REPO, authorized=True)
        self.assertNotIn("workspace", preview["export"]["meta"])
        team_relay.checkpoint(self.competition, meta={"next": "read /kaggle/working/private.json"})
        with self.assertRaisesRegex(team_relay.TeamTaskError, "private path"):
            team_relay.sync(self.competition, repo=REPO, authorized=True)

    def test_cli_does_not_turn_a_failed_archive_result_into_success(self):
        stream = io.StringIO()
        with mock.patch.object(team_relay, "dispatch", return_value={"ok": False, "pending_archive": True}), redirect_stdout(stream):
            code = team_cli.main(["handoff-sync", "--authorize-remote-write", "--json", json.dumps({"competition": self.competition})])
        self.assertEqual(code, 2)
        self.assertFalse(json.loads(stream.getvalue())["ok"])

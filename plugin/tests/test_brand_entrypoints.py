"""Exercise the real stdio bootstrap with the renamed candidate package."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]


class BrandEntryTests(unittest.TestCase):
    def test_manifest_identity_is_accepted_by_real_tool_client(self):
        with TemporaryDirectory() as directory:
            env = dict(os.environ, KAGGLE_AGENT_HOME=directory, PLUGIN_ROOT=str(ROOT))
            result = subprocess.run([sys.executable, "-B", str(ROOT / "mcp/call_tool.py"), "--list", "--timeout", "30"],
                cwd=directory, env=env, capture_output=True, text=True, encoding="utf-8", timeout=45)
        self.assertEqual(result.returncode, 0, result.stderr[-1500:])
        self.assertIn("kaggle_task_checklist", result.stdout)
        self.assertIn("kaggle_experiment_tree", result.stdout)

    def test_real_stdio_identifies_relax_and_keeps_provider_tool_names(self):
        frames = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2024-11-05", "capabilities": {},
                "clientInfo": {"name": "brand-regression", "version": "1"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        ]
        with TemporaryDirectory() as directory:
            env = dict(os.environ, KAGGLE_AGENT_HOME=directory, PLUGIN_ROOT=str(ROOT))
            result = subprocess.run([sys.executable, "-B", str(ROOT / "mcp/agent_server.py")],
                input="".join(json.dumps(frame) + "\n" for frame in frames),
                cwd=directory, env=env, capture_output=True, text=True, encoding="utf-8", timeout=45)
        self.assertEqual(result.returncode, 0, result.stderr[-1500:])
        replies = {reply["id"]: reply for reply in map(json.loads, result.stdout.splitlines())}
        self.assertEqual(replies[1]["result"]["serverInfo"]["name"], "relax-agent")
        names = {tool["name"] for tool in replies[2]["result"]["tools"]}
        self.assertIn("kaggle_auth_status", names)
        self.assertIn("kaggle_task_checklist", names)

    def test_renamed_cli_reads_local_team_state_without_kaggle_login(self):
        with TemporaryDirectory() as directory:
            env = dict(os.environ, KAGGLE_AGENT_HOME=directory)
            result = subprocess.run([sys.executable, "-B", str(ROOT / "mcp/relax_agent.py"), "team", "inspect",
                "--repo", "example/project", "--task-id", "missing-task"], cwd=directory, env=env,
                capture_output=True, text=True, encoding="utf-8", timeout=30)
        # An unconfigured task is a valid discovery response, not a CLI failure.
        self.assertIn('"needs_setup": true', result.stdout)
        self.assertNotIn("Traceback", result.stderr)

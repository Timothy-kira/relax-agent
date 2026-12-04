"""Parent/child submission evidence and bounded subprocess behavior."""
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import kaggle_server as server
import push_transport


class PushParentTests(unittest.TestCase):
    command = ["kernels", "push", "-p", "fixture"]

    def child(self, code=1, output="", error="fixture failure"):
        context = mock.MagicMock()
        process = context.__enter__.return_value
        process.pid = 4123
        process.returncode = code
        process.communicate.return_value = (output, error)
        return context, process

    def test_verified_child_proof_is_bound_to_actual_pid_and_pool_claim(self):
        context, process = self.child()
        expected = {"context_sha256": "fixture-context"}
        proof = {"verified": True, "phase": "pre_save_error", "save_calls": 0}
        result_proof = {"claim_id": "a" * 32}
        with mock.patch.object(server, "_kaggle_command", return_value=[sys.executable, "-m", "kaggle"]), \
             mock.patch.object(push_transport, "parent_context", return_value=({"KAGGLE_AGENT_PUSH_CONTEXT": "fixture-context"}, expected)) as prepare, \
             mock.patch.object(push_transport, "verify_witness", return_value=proof) as verify, \
             mock.patch.object(server.subprocess, "Popen", return_value=context) as popen:
            result = server.run_kaggle(self.command, _token="fixture-token", _push_witness=result_proof)
        self.assertEqual(result, (1, "", "fixture failure"))
        self.assertEqual(result_proof, proof)
        prepare.assert_called_once_with(self.command, server.SUBPROCESS_TIMEOUT, claim_id="a" * 32)
        verify.assert_called_once_with(expected, process.pid, 1)
        process.communicate.assert_called_once_with(timeout=server.SUBPROCESS_TIMEOUT)
        self.assertEqual(popen.call_args.kwargs["env"]["KAGGLE_API_TOKEN"], "fixture-token")
        self.assertEqual(popen.call_args.kwargs["env"]["KAGGLE_AGENT_PUSH_CONTEXT"], "fixture-context")

    def test_missing_witness_cannot_reuse_a_previous_verified_result(self):
        context, _ = self.child()
        previous = {"verified": True, "phase": "pre_save_error", "save_calls": 0}
        with mock.patch.object(server, "_kaggle_command", return_value=[sys.executable]), \
             mock.patch.object(push_transport, "parent_context", return_value=({}, {})), \
             mock.patch.object(push_transport, "verify_witness", return_value={"verified": False}), \
             mock.patch.object(server.subprocess, "Popen", return_value=context):
            server.run_kaggle(self.command, _token="fixture-token", _push_witness=previous)
        self.assertEqual(previous, {"verified": False})

    def test_timed_out_child_is_killed_without_claiming_no_save(self):
        context, process = self.child()
        process.communicate.side_effect = [subprocess.TimeoutExpired(self.command, 900), ("", "")]
        proof = {"verified": True}
        with mock.patch.object(server, "_kaggle_command", return_value=[sys.executable]), \
             mock.patch.object(push_transport, "parent_context", return_value=({}, {})), \
             mock.patch.object(push_transport, "verify_witness") as verify, \
             mock.patch.object(server.subprocess, "Popen", return_value=context):
            result = server.run_kaggle(self.command, _token="fixture-token", _push_witness=proof)
        self.assertEqual(result[0], 124)
        self.assertEqual(proof, {})
        process.kill.assert_called_once()
        verify.assert_not_called()

    def test_accepted_cli_result_is_preserved_if_no_witness_can_be_verified(self):
        output = "Kernel version 4 successfully pushed. Please check progress at https://www.kaggle.com/code/owner/fixture\n"
        context, _ = self.child(0, output, "")
        with mock.patch.object(server, "_kaggle_command", return_value=[sys.executable]), \
             mock.patch.object(push_transport, "parent_context", return_value=({}, {})), \
             mock.patch.object(push_transport, "verify_witness", return_value={"verified": False}), \
             mock.patch.object(server.subprocess, "Popen", return_value=context):
            result = server.run_kaggle(self.command, _token="fixture-token", _push_witness={})
        self.assertEqual(result, (0, output, ""))

    def test_explicit_process_route_does_not_change_parent_environment(self):
        context, _ = self.child()
        with mock.patch.dict(os.environ, {"NO_PROXY": "api.kaggle.com"}), \
             mock.patch.object(server, "_kaggle_command", return_value=[sys.executable]), \
             mock.patch.object(push_transport, "parent_context", return_value=({}, {})), \
             mock.patch.object(push_transport, "verify_witness", return_value={"verified": False}), \
             mock.patch.object(server.subprocess, "Popen", return_value=context) as popen:
            before = dict(os.environ)
            server.run_kaggle(self.command, _token="fixture-token")
            self.assertEqual(dict(os.environ), before)
        self.assertEqual(popen.call_args.kwargs["env"]["NO_PROXY"], "api.kaggle.com")


if __name__ == "__main__":
    unittest.main()

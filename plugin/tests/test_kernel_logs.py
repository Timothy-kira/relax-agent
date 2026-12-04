"""Test saved and live notebook logs without calling Kaggle."""

import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))

import kaggle_server as server
import kernel_log_follow


class KernelLogsTests(unittest.TestCase):
    ref = "owner/notebook/52"
    command = ["kernels", "logs", ref]

    def test_saved_snapshot_needs_no_stream(self):
        with patch.object(server, "run_kaggle", return_value=(0, "saved\n", "")) as run:
            result = server._kernel_logs(self.ref, "", "owner")
        run.assert_called_once_with(self.command, "owner")
        self.assertEqual(result["structuredContent"]["logTransport"], "stdout")

    def test_empty_snapshot_saves_live_log_for_same_ref_and_account(self):
        help_text = "usage: kaggle kernels logs [KERNEL]\noptions:\n  --follow  Stream logs.\n"
        responses = [(0, help_text, ""), (0, "\n", ""), (0, "live stage\n", "")]
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(server, "run_kaggle", side_effect=responses) as run:
                result = server._kernel_logs(self.ref, directory, "owner")
            run.assert_called_with([*self.command, "--follow"], "owner", _stream_seconds=12)
            self.assertEqual(result["structuredContent"]["logTransport"], "live-stream")
            self.assertEqual((Path(directory) / "notebook.log").read_text(encoding="utf-8"), "live stage\n")

    def test_stream_timeout_keeps_partial_stdout_on_both_platforms(self):
        for output in ("é\n", b"\xc3\xa9\n"):
            with self.subTest(output=output):
                timeout = subprocess.TimeoutExpired(self.command, 12, output=output)
                with patch.object(server, "_kaggle_command", return_value=["python", "-m", "kaggle"]):
                    with patch.object(server.subprocess, "run", side_effect=timeout) as run:
                        result = server.run_kaggle(self.command, _token="test-token", _stream_seconds=12)
                self.assertEqual(result, (0, "é\n", ""))
                self.assertEqual(run.call_args.kwargs["env"]["PYTHONUNBUFFERED"], "1")

    def test_empty_stream_reports_unavailable(self):
        with patch.object(server, "run_kaggle", return_value=(0, "\n", "")):
            result = server._kernel_logs(self.ref, "", "owner")
        self.assertEqual(result["structuredContent"]["logTransport"], "unavailable")
        self.assertIn("No log lines available", result["content"][0]["text"])

    def test_persistent_stream_retains_progress_on_reconnect(self):
        process = Mock()
        process.poll.return_value = None

        @contextmanager
        def start_owned(command, gate, **options):
            self.assertEqual(command[-2:], [self.ref, "--follow"])
            self.assertEqual(options["env"]["KAGGLE_API_TOKEN"], "test-token")
            yield SimpleNamespace(process=process)

        with tempfile.TemporaryDirectory() as directory:
            with patch.object(kernel_log_follow.credentials, "token_for", return_value=("test-token", "")):
                follower = kernel_log_follow.LogFollow(self.ref, "owner", Path(directory), start_owned)
            self.addCleanup(follower.close)
            self.assertEqual(follower.read(), ("", True))
            follower.path.write_bytes(b"stage one\nstage two\n")
            process.poll.return_value = 1
            self.assertEqual(follower.read(), ("stage one\nstage two\n", True))
            process.poll.return_value = None
            follower.path.write_bytes(b"stage one\n")
            self.assertEqual(follower.read(), ("stage one\nstage two\n", True))
            follower.path.write_bytes(b"stage one\nstage two\nstage three\n")
            self.assertEqual(follower.read(), ("stage one\nstage two\nstage three\n", True))

    def test_persistent_stream_refuses_unversioned_ref(self):
        with self.assertRaisesRegex(ValueError, "exact owner/slug/version"):
            kernel_log_follow.command_for("owner/notebook", "owner")

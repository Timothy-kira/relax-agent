"""Mocked official-CLI process tests. No Colab, cloud or project code runs."""
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import colab_accounts as accounts
import colab_transport as transport


class FakeProcess:
    pid = 987654321

    def __init__(self, stdout=b"", stderr=b"", code=0, wait_hook=None):
        self.stdout = io.BufferedReader(io.BytesIO(stdout))
        self.stderr = io.BufferedReader(io.BytesIO(stderr))
        self.stdin = io.BytesIO()
        self.code = code
        self.killed = False
        self.wait_hook = wait_hook

    def wait(self, timeout=None):
        if self.wait_hook:
            self.wait_hook()
        return self.code

    def kill(self):
        self.killed = True


class ColabTransportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        patch = mock.patch.dict(os.environ, {"KAGGLE_AGENT_HOME": str(self.root)})
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(transport, "is_windows", return_value=False)
        patch.start()
        self.addCleanup(patch.stop)
        self.adc = self.root / "test-adc.json"
        self.adc.write_text("offline-test-marker")
        self.profile = accounts.manage({"action": "add", "name": "test", "transport": "native", "credential_file": str(self.adc)})["account"]

    def test_native_process_uses_explicit_adc_and_config_without_changing_parent(self):
        with mock.patch.dict(os.environ, {"GOOGLE_APPLICATION_CREDENTIALS": "other-profile", "CLOUDSDK_AUTH_ACCESS_TOKEN": "not-an-actual-token"}):
            command, env = transport.build_process(self.profile, ["whoami"])
            self.assertEqual(os.environ["GOOGLE_APPLICATION_CREDENTIALS"], "other-profile")
        self.assertEqual(command[:3], ["colab", "--auth", "adc"])
        self.assertIn(self.profile["config_path"], command)
        self.assertEqual(env["GOOGLE_APPLICATION_CREDENTIALS"], str(self.adc))
        self.assertNotIn("CLOUDSDK_AUTH_ACCESS_TOKEN", env)

    def test_wsl_uses_literal_argv_and_explicit_linux_env(self):
        profile = {**self.profile, "transport": "wsl", "distribution": "Ubuntu-24.04",
                   "credential_file": r"C:\Fixtures\A B\$(not-a-shell).json", "config_path": "/fixture/profiles/private-colab/sessions.json"}
        command, env = transport.build_process(profile, ["whoami"])
        self.assertEqual(command[:4], ["wsl", "--distribution", "Ubuntu-24.04", "--exec"])
        self.assertIn("GOOGLE_APPLICATION_CREDENTIALS=/mnt/c/Fixtures/A B/$(not-a-shell).json", command)
        self.assertIn("/fixture/profiles/private-colab/sessions.json", command)
        self.assertNotIn("GOOGLE_APPLICATION_CREDENTIALS", env)

    def test_wsl_converts_local_files_but_not_remote_paths(self):
        profile = {**self.profile, "transport": "wsl", "distribution": "Ubuntu-24.04"}
        upload = transport._validate_argv(profile, ["upload", "-s", "run-1", r"C:\A B\input.json", "/content/raw.json"], None)
        self.assertEqual(upload[-2:], ["/mnt/c/A B/input.json", "/content/raw.json"])
        download = transport._validate_argv(profile, ["download", "-s", "run-1", "/content/out.json", r"D:\out\result.json"], None)
        self.assertEqual(download[-2:], ["/content/out.json", "/mnt/d/out/result.json"])

    def test_unknown_accelerator_and_auth_override_rejected_before_spawn(self):
        with mock.patch.object(transport.subprocess, "Popen") as popen:
            for argv in (["new", "-s", "run-1", "--gpu", "B200"], ["new", "-s", "run-1", "--cpu"],
                         ["sessions", "--auth", "oauth2"], ["run", "local.py"], ["stop"]):
                with self.assertRaises(ValueError):
                    transport.run_colab("test", argv)
        popen.assert_not_called()

    def test_missing_adc_and_unverified_mutation_fail_before_spawn(self):
        with mock.patch.object(transport.subprocess, "Popen") as popen:
            self.assertEqual(transport.run_colab("test", ["new", "-s", "run-1"])["exit_code"], 78)
            self.adc.unlink()
            self.assertEqual(transport.run_colab("test", ["whoami"])["exit_code"], 78)
        popen.assert_not_called()

    def test_no_shell_or_interpreter_as_colab_executable(self):
        for executable in ("python", "/bin/sh", "bash", "colab;id"):
            with self.assertRaises(ValueError):
                transport.build_process({**self.profile, "executable": executable}, ["whoami"])

    def test_native_windows_is_refused_without_spawning_a_local_interpreter(self):
        with mock.patch.object(transport, "is_windows", return_value=True), \
             mock.patch.object(transport.subprocess, "Popen") as popen:
            self.assertEqual(transport.doctor("test")["status"], "needs_setup")
            with self.assertRaises(ValueError):
                transport.run_colab("test", ["sessions"])
        popen.assert_not_called()

    def test_wsl_process_has_independent_linux_timeout_and_no_shell(self):
        profile = {**self.profile, "transport": "wsl", "distribution": "Ubuntu-24.04",
                   "config_path": "/fixture/profiles/private-colab/sessions.json"}
        process = FakeProcess(stdout=b"No sessions\n")
        with mock.patch.object(accounts, "resolve", return_value=profile), \
             mock.patch.object(transport, "_credential_present", return_value=True), \
             mock.patch.object(transport.subprocess, "Popen", return_value=process) as popen:
            result = transport.run_colab("test", ["sessions"], timeout_seconds=7)
        self.assertEqual(result["exit_code"], 0)
        argv = popen.call_args.args[0]
        index = argv.index("--exec")
        self.assertEqual(argv[index + 1:index + 5], ["/usr/bin/timeout", "--signal=TERM", "--kill-after=5s", "7s"])
        self.assertFalse(popen.call_args.kwargs["shell"])

    def test_existing_drvfs_session_config_needs_setup_without_migration_or_cli(self):
        profile = {**self.profile, "transport": "wsl", "distribution": "Ubuntu-24.04",
                   "config_path": r"C:\unmodified\sessions.json"}
        with mock.patch.object(accounts, "resolve", return_value=profile), \
             mock.patch.object(transport.subprocess, "Popen") as popen:
            result = transport.doctor("test")
            with self.assertRaisesRegex(ValueError, "filelock rejects"):
                transport.run_colab("test", ["sessions"])
        popen.assert_not_called()
        self.assertEqual(result["status"], "needs_setup")
        self.assertIn("outside /mnt", result["reason"])
        self.assertEqual(profile["config_path"], r"C:\unmodified\sessions.json")

    def test_stream_redacts_split_token_proxy_url_and_credentials(self):
        values = []
        stream = transport._LineRedactor(values.append)
        stream.feed(b"progress ya29.SEC")
        stream.feed(b"RET https://session.colab.googleusercontent.com/path?token=abc\n")
        stream.feed(b'{"refresh_token": "refresh-value"}\n', final=True)
        result = "".join(values)
        self.assertNotIn("ya29.", result)
        self.assertNotIn("refresh-value", result)
        self.assertNotIn("googleusercontent.com", result)
        self.assertIn("REDACTED", result)

    def test_wsl_startup_stderr_and_cli_output_use_their_own_encodings(self):
        header = "wsl: 上下文 localhost\r\n"
        diagnostic = "Remote entry returned a regular UTF-8 message.\n"
        raw = header.encode("utf-16le") + diagnostic.encode()
        profile = {**self.profile, "transport": "wsl", "distribution": "Ubuntu-24.04",
                   "config_path": "/fixture/profiles/private-colab/sessions.json"}
        received = []
        with mock.patch.object(accounts, "resolve", return_value=profile), \
             mock.patch.object(transport, "_credential_present", return_value=True), \
             mock.patch.object(transport.subprocess, "Popen", return_value=FakeProcess(stderr=raw)):
            result = transport.run_colab("test", ["sessions"], on_output=received.append)
        self.assertEqual(result["stderr"], header + diagnostic)
        self.assertEqual("".join(received), header + diagnostic)

        for size in (1, 3, len(header.encode("utf-16le")) - 1):
            values = []
            stream = transport._LineRedactor(values.append, wsl_stderr=True)
            for start in range(0, len(raw), size):
                stream.feed(raw[start:start + size])
            stream.feed(b"", final=True)
            self.assertEqual("".join(values), header + diagnostic)

    def test_oversize_wsl_prefix_keeps_normal_redaction_on_later_lines(self):
        header = "wsl: " + "a" * transport.MAX_LINE_BYTES + "-----BEGIN PRI" + "VATE KEY-----\r\n"
        data = header.encode("utf-16le") + b"private-body\n-----END PRIVATE KEY-----\nOK\n"
        values = []
        stream = transport._LineRedactor(values.append, wsl_stderr=True)
        for start in range(0, len(data), 1001):
            stream.feed(data[start:start+1001])
        stream.feed(b"", final=True)
        result = "".join(values)
        self.assertNotIn("private-body", result)
        self.assertTrue(result.endswith("OK\n"))

    def test_oversized_unterminated_line_is_dropped_not_partially_leaked(self):
        values = []
        stream = transport._LineRedactor(values.append)
        stream.feed(b"secret-prefix" + b"x" * transport.MAX_LINE_BYTES)
        stream.feed(b"secret-suffix\nNEXT\n", final=True)
        self.assertEqual(values, ["[OUTPUT_LINE_REDACTED_LENGTH]\n", "NEXT\n"])

    def test_authorization_and_generic_session_token_values_are_fully_redacted(self):
        text = transport.redact('Authorization: Bearer opaque-secret\n{"token":"session-secret"}\naccess token=oauth-secret\n')
        for secret in ("opaque-secret", "session-secret", "oauth-secret"):
            self.assertNotIn(secret, text)

    def test_private_key_header_in_dropped_line_still_suppresses_following_body(self):
        values = []
        stream = transport._LineRedactor(values.append)
        stream.feed(b"X" * transport.MAX_LINE_BYTES + b"-----BEGIN PRI")
        stream.feed(b"VATE KEY-----\nDO-NOT-EMIT-BASE64-BODY\n-----END PRIVATE KEY-----\nSAFE\n", final=True)
        result = "".join(values)
        self.assertNotIn("DO-NOT-EMIT-BASE64-BODY", result)
        self.assertIn("SAFE", result)

    def test_whoami_filters_audience_but_keeps_email_and_scopes(self):
        values = []
        stream = transport._LineRedactor(values.append, whoami=True)
        stream.feed(b"Audience: do-not-return\nEmail: alice@example.com\nScopes:\n  - openid\n  - https://www.googleapis.com/auth/colaboratory\n", final=True)
        result = "".join(values)
        self.assertNotIn("Audience", result)
        self.assertEqual(accounts.parse_whoami(result)["email"], "alice@example.com")

    def test_callback_streams_before_wait_completion_and_result_is_redacted(self):
        observed = threading.Event()
        values = []
        def emit(value):
            values.append(value)
            observed.set()
        def before_complete():
            self.assertTrue(observed.wait(2), "No streaming callback before command completion")
        process = FakeProcess(stdout=b"PROGRESS ready\naccess_token=ya29.NOT-A-REAL-TOKEN\n", wait_hook=before_complete)
        with mock.patch.object(transport.subprocess, "Popen", return_value=process) as popen:
            result = transport.run_colab("test", ["sessions"], on_output=emit)
        self.assertEqual(result["exit_code"], 0)
        self.assertNotIn("ya29.", result["stdout"] + "".join(values))
        self.assertFalse(popen.call_args.kwargs["shell"])

    def test_timeout_kills_only_owned_process_group_without_retry(self):
        process = FakeProcess()
        calls = [subprocess.TimeoutExpired("colab", 1), 0]
        with mock.patch.object(transport.subprocess, "Popen", return_value=process) as popen, \
             mock.patch.object(process, "wait", side_effect=calls), \
             mock.patch.object(transport.os, "killpg", create=True) as kill:
            result = transport.run_colab("test", ["sessions"], timeout_seconds=1)
        self.assertEqual(result["exit_code"], 124)
        kill.assert_called_once_with(process.pid, getattr(transport.signal, "SIGKILL", 9))
        self.assertEqual(popen.call_count, 1)

    def test_return_is_bounded_even_though_callback_receives_all_safe_lines(self):
        process = FakeProcess(stdout=(b"x" * 1000 + b"\n") * 300)
        seen = []
        with mock.patch.object(transport.subprocess, "Popen", return_value=process):
            result = transport.run_colab("test", ["sessions"], on_output=seen.append)
        self.assertLess(len(result["stdout"]), transport.MAX_RETURN_CHARS + 64)
        self.assertIn("OUTPUT_TRUNCATED", result["stdout"])
        self.assertGreater(sum(map(len, seen)), transport.MAX_RETURN_CHARS)

    def test_doctor_without_profiles_needs_setup_without_process(self):
        accounts.manage({"action": "remove", "name": "test"})
        with mock.patch.object(transport.subprocess, "Popen") as popen:
            result = transport.doctor()
        popen.assert_not_called()
        self.assertEqual(result["status"], "needs_setup")
        self.assertFalse(result["cli_authenticated"])


if __name__ == "__main__":
    unittest.main()

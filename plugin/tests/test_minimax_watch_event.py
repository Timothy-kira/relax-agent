"""Exercise the MiniMax CLI boundary using a local process with no model connection."""
import concurrent.futures
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import minimax_watch_event as adapter
from minimax_session_start import session_context


FAKE_CLI = """
import json, pathlib, sys
root = pathlib.Path.cwd()
args = sys.argv[1:]
session = args[args.index('--session') + 1]
prompt = sys.stdin.buffer.read().decode('utf-8')
with (root/'requests.jsonl').open('a', encoding='utf-8') as f:
    f.write(json.dumps([args, prompt]) + '\\n')
if prompt == 'busy-text':
    print('mcode exec failed: Session is busy', file=sys.stderr)
    raise SystemExit(4)
count = len((root/'requests.jsonl').read_text(encoding='utf-8').splitlines())
interactive_refusals = root/'interactive-refusals.txt'
refusals = int(interactive_refusals.read_text()) if interactive_refusals.exists() else 1
if ('"watch_id": "fixture"' in prompt and count <= refusals) or prompt == 'interactive':
    print(f'mcode exec failed: The run failed: Session {session} has a pending questionnaire and '
          'requires an interactive host. Continue it in the TUI or ACP..', file=sys.stderr)
    raise SystemExit(4)
if prompt == 'untrusted-busy-stderr':
    print('the tool said that the session is busy', file=sys.stderr)
    raise SystemExit(4)
if prompt == 'busy-stop':
    (root/'stop-request.json').touch()
if prompt in ('busy', 'busy-stop') or (prompt == 'busy-once' and count == 1):
    print(json.dumps({'schemaVersion': 1, 'type': 'exec.result', 'sessionId': session,
                      'runId': 'run-busy', 'turnId': 'turn-busy', 'status': 'failed',
                      'error': {'category': 'runtime', 'code': 'local_session_busy'}}))
    raise SystemExit(4)
if prompt == 'malformed':
    print('not json')
    raise SystemExit(0)
print(json.dumps({'schemaVersion': 1, 'type': 'exec.result', 'runId': 'run-1',
                  'sessionId': 'other' if prompt == 'mismatch' else session,
                  'turnId': '' if prompt == 'no-turn' else 'turn-1',
                  'status': 'failed' if prompt == 'failed' else 'succeeded'}))
"""


class MiniMaxEventTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.workspace = self.base / "space & 工作"
        self.workspace.mkdir()
        cli = self.base / "stub.py"
        cli.write_text(FAKE_CLI, encoding="utf-8")
        self.launch = patch.object(adapter, "mcode_command", return_value=[sys.executable, str(cli)])
        self.launch.start()
        self.addCleanup(self.launch.stop)
        self.thread = "mvs_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"

    def dispatch(self, prompt, event_id="job-1"):
        return adapter.dispatch_event(thread_id=self.thread, workspace=self.workspace, event_id=event_id,
                                      prompt=prompt, receipt_dir=self.base / "receipts")

    def test_native_success_uses_exact_session_and_utf8_stdin(self):
        prompt = "事件\n & echo hello | %TEMP% $HOME"
        reply = self.dispatch(prompt)
        self.assertEqual(reply["status"], "accepted")
        self.assertTrue(reply["delivery_verified"])
        self.assertFalse(reply["idle_wakeup_verified"])
        self.assertEqual(json.loads(Path(reply["receipt_path"]).read_text(encoding="utf-8")), reply)
        args, received = json.loads((self.workspace / "requests.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(received, prompt)
        self.assertEqual(args[args.index("--session") + 1], self.thread)
        self.assertEqual(args[args.index("--cwd") + 1], str(self.workspace))
        self.assertNotIn(prompt, args)
        self.assertNotIn("--continue", args)
        self.assertIn("--input=-", args)
        self.assertNotIn("-", args)

    def test_ambiguous_and_failed_native_turns_are_never_replayed(self):
        for prompt, status in [("no-turn", "unknown"), ("mismatch", "unknown"), ("malformed", "unknown"),
                               ("failed", "unknown"), ("busy-text", "rejected")]:
            with self.subTest(prompt=prompt):
                result = self.dispatch(prompt, prompt)
                self.assertEqual(result["status"], status)
                self.assertFalse(result["delivery_verified"])
                again = self.dispatch(prompt, prompt)
                self.assertEqual((again["status"], again["prior_status"]), ("duplicate", status))
        self.assertEqual(len((self.workspace / "requests.jsonl").read_text().splitlines()), 5)

    def test_busy_recovery_preserves_event_and_bounds_attempts(self):
        with patch.object(adapter, "BUSY_DELAYS", (0, 0, 0)):
            resumed = self.dispatch("busy-once", "after-busy")
            exhausted = self.dispatch("busy", "always-busy")
            repeated = self.dispatch("busy", "always-busy")
        self.assertEqual((resumed["status"], resumed["delivery_verified"]), ("accepted", True))
        self.assertEqual([a["status"] for a in resumed["attempts"]], ["rejected", "accepted"])
        self.assertEqual((exhausted["status"], len(exhausted["attempts"])), ("rejected", 4))
        self.assertEqual(repeated["status"], "duplicate")
        calls = [json.loads(line) for line in (self.workspace / "requests.jsonl").read_text().splitlines()]
        self.assertEqual(len(calls), 6)
        self.assertEqual(calls[0], calls[1])

    def test_watch_stop_suppresses_busy_retry(self):
        reply = adapter.dispatch_event(thread_id=self.thread, workspace=self.workspace, event_id="stopped",
                                       prompt="busy-stop", receipt_dir=self.base / "receipts",
                                       stop_request=self.workspace / "stop-request.json")
        self.assertEqual((reply["status"], reply["reason"]), ("rejected", "watch_stop_requested"))
        self.assertEqual(len(reply["attempts"]), 1)

    def test_session_start_exposes_only_the_host_supplied_binding(self):
        event = {"hook_event_name": "SessionStart", "cwd": str(self.workspace), "session_id": self.thread}
        context = session_context(dict(event, extra_field="unrelated"))["hookSpecificOutput"]
        self.assertEqual(context["hookEventName"], "SessionStart")
        binding = json.loads(context["additionalContext"].split(": ", 1)[1])
        self.assertEqual(binding, {"thread_id": self.thread, "workspace": str(self.workspace),
                                   "delivery_host": "minimax"})
        for change in ({"session_id": ""}, {"cwd": "relative"}, {"hook_event_name": "Stop"}):
            self.assertEqual(session_context(dict(event, **change)), {})

    def test_timeout_has_no_retry_even_on_duplicate_dispatch(self):
        timeout = adapter.subprocess.TimeoutExpired("mcode", 750)
        with patch.object(adapter.subprocess, "run", side_effect=timeout) as run:
            first = self.dispatch("timeout")
            duplicate = self.dispatch("timeout")
        self.assertEqual((first["status"], first["reason"]), ("unknown", "native_result_timeout"))
        self.assertEqual((duplicate["status"], duplicate["prior_status"]), ("duplicate", "unknown"))
        run.assert_called_once()

    def test_racing_dispatchers_only_start_one_turn(self):
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(self.dispatch, ["complete"] * 2))
        self.assertCountEqual([r["status"] for r in replies], ["accepted", "duplicate"])
        self.assertEqual(len((self.workspace / "requests.jsonl").read_text().splitlines()), 1)

    def test_watcher_retries_only_explicit_refusal_of_same_bound_event(self):
        deadline = time.time() + 60
        arguments = dict(thread_id=self.thread, workspace=self.workspace, event_id="after-busy",
                         receipt_dir=self.base / "receipts", deadline_at=deadline)
        first = adapter.dispatch_event(**arguments, prompt="busy-once")
        self.assertTrue(first["retry_allowed"])
        self.assertEqual(self.dispatch("busy-once", "after-busy")["status"], "duplicate")
        self.assertEqual(adapter.dispatch_event(**arguments, prompt="changed")["status"], "duplicate")
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: adapter.dispatch_event(**arguments, prompt="busy-once"), range(2)))
        self.assertCountEqual([r["status"] for r in results], ["accepted", "duplicate"])
        accepted = next(r for r in results if r["status"] == "accepted")
        self.assertEqual([a["status"] for a in accepted["attempts"]], ["rejected", "accepted"])
        self.assertEqual(len((self.workspace / "requests.jsonl").read_text().splitlines()), 2)

    def test_watcher_retry_requires_explicit_origin_and_retained_deadline(self):
        deadline = time.time() + 60
        arguments = dict(thread_id=self.thread, workspace=self.workspace, receipt_dir=self.base / "receipts")
        for prompt, retry in (("interactive", True), ("untrusted-busy-stderr", False), ("failed", False)):
            with self.subTest(prompt=prompt):
                receipt = adapter.dispatch_event(**arguments, event_id=prompt, prompt=prompt, deadline_at=deadline)
                self.assertEqual(receipt["retry_allowed"], retry)
                blocked = adapter.dispatch_event(**arguments, event_id=prompt, prompt=prompt, deadline_at=0)
                self.assertEqual(blocked["status"], "duplicate")
                extended = adapter.dispatch_event(**arguments, event_id=prompt, prompt=prompt,
                                                  deadline_at=deadline + 300)
                self.assertEqual(extended["status"], "duplicate")
        self.assertEqual(len((self.workspace / "requests.jsonl").read_text().splitlines()), 3)

    def test_rejects_missing_workspace_and_missing_cli(self):
        with self.assertRaises(ValueError):
            adapter.dispatch_event(thread_id=self.thread, workspace=None, event_id="x", prompt="x",
                                   receipt_dir=self.base)
        with patch.object(adapter, "mcode_command", side_effect=FileNotFoundError("missing")):
            receipt = self.dispatch("offline")
        self.assertEqual(receipt["status"], "rejected")
        self.assertFalse(receipt["delivery_verified"])

    @unittest.skipUnless(os.name == "nt", "Windows launcher layout")
    def test_windows_launcher_bypasses_policy_and_falls_back_to_cmd(self):
        self.launch.stop()
        base = self.base / "cli"
        base.mkdir()
        (base / "mcode.cmd").write_text("@ECHO off\n", encoding="utf-8")
        (base / "mcode.ps1").write_text("# launcher\n", encoding="utf-8")
        shell = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"

        def which(name):
            return {"mcode": str(base / "mcode.cmd"), "powershell.exe": shell}.get(name)

        with patch.object(adapter.shutil, "which", side_effect=which):
            preferred = adapter.mcode_command()
            (base / "mcode.ps1").unlink()
            fallback = adapter.mcode_command()
        self.assertEqual(preferred[0], shell)
        self.assertEqual(preferred[-4:], ["-ExecutionPolicy", "Bypass", "-File", str(base / "mcode.ps1")])
        self.assertEqual(fallback, [str(base / "mcode.cmd")])


if __name__ == "__main__":
    unittest.main()

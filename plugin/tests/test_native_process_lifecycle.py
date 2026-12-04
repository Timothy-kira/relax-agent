"""Real OS process ownership checks; no cloud accounts or Codex messages."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "mcp"))
from codex_event_process import OwnedMcpProcess
import stage_watch


class NativeProcessLifecycleTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "requires Windows console and job APIs")
    def test_owned_log_follower_and_event_gate_preserve_pipes_without_a_console(self):
        import kernel_run_hook

        probe = ("import ctypes,json,sys; k=ctypes.windll.kernel32; "
                 "print(json.dumps({'console':bool(k.GetConsoleWindow()), 'input':sys.stdin.readline().strip()})); "
                 "print('process stderr',file=sys.stderr)")
        for launch in (kernel_run_hook._owned, OwnedMcpProcess):
            with self.subTest(launch=launch.__name__), tempfile.TemporaryDirectory() as temporary:
                with launch([sys.executable, "-B", "-c", probe], Path(temporary)/"gate",
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as owner:
                    stdout, stderr = owner.process.communicate(b"request\n", timeout=15)
                    self.assertEqual(owner.process.returncode, 0, stderr)
                    self.assertEqual(json.loads(stdout), {"console":False, "input":"request"})
                    self.assertEqual(stderr.strip(), b"process stderr")

    @unittest.skipUnless(os.name == "nt", "requires cmd.exe and Windows process ownership")
    def test_owned_cmd_launcher_keeps_stdio_through_its_executable(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder/"probe.py").write_text(
                "import ctypes,json,sys\n"
                "wnd=ctypes.windll.kernel32.GetConsoleWindow()\n"
                "print(json.dumps([sys.stdin.readline().strip(),bool(ctypes.windll.user32.IsWindowVisible(wnd))]))\n"
                "print('child stderr',file=sys.stderr)\nsys.exit(13)\n",encoding="utf-8")
            (folder/"launch.cmd").write_text('@echo off\n"'+sys.executable+'" -B probe.py\nexit /b\n',encoding="utf-8")
            command = [os.environ["COMSPEC"],"/d","/s","/c","call","launch.cmd"]
            with OwnedMcpProcess(command,folder/"gate",cwd=folder,stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE,stderr=subprocess.PIPE) as owner:
                stdout,stderr=owner.process.communicate(b"packet\n",timeout=15)
                self.assertEqual(owner.process.returncode,13,stderr)
                self.assertEqual(json.loads(stdout),["packet",False])
                self.assertEqual(stderr.strip(),b"child stderr")

    @unittest.skipUnless(os.name == "nt", "requires Windows console-creation flags")
    def test_cli_leaves_an_existing_interactive_terminal_attached(self):
        import kaggle_cli

        for is_tty in (True, False):
            stream = Mock()
            stream.isatty.return_value = is_tty
            with self.subTest(is_tty=is_tty), patch.object(sys, "stdin", stream), patch.object(sys, "stdout", stream), \
                 patch.object(kaggle_cli.credentials, "resolve_token", return_value=("fixture","test")), \
                 patch.object(kaggle_cli.subprocess, "run") as child:
                child.return_value.returncode = 0
                self.assertEqual(kaggle_cli._kaggle(["--version"]), 0)
                self.assertEqual(child.call_args.kwargs.get("creationflags", 0),
                                 0 if is_tty else subprocess.CREATE_NO_WINDOW)

    @unittest.skipUnless(os.name == "nt", "requires the Windows GUI Python executable")
    def test_gui_python_kaggle_passthrough_forwards_stdio_and_exit_status(self):
        gui = Path(sys.executable).with_name("pythonw.exe")
        self.assertTrue(gui.is_file(), "Windows GUI interpreter is required for this regression")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            package = root/"kaggle"
            package.mkdir()
            (package/"__init__.py").write_text("", encoding="utf-8")
            (package/"__main__.py").write_text(
                "import ctypes,json,sys\nfrom pathlib import Path\n"
                "print(json.dumps([sys.argv[1:],sys.stdin.readline().strip(),"
                "bool(ctypes.windll.kernel32.GetConsoleWindow()),Path(sys.executable).name.lower()]))\n"
                "print('cli stderr', file=sys.stderr)\nsys.exit(19)\n", encoding="utf-8")
            command = ["kernels","status","example/fixture/2"]
            result = subprocess.run([str(gui),"-B",str(ROOT/"mcp/kaggle_cli.py"),*command],
                    input=b"parent input\n",capture_output=True,timeout=25,cwd=root,
                    env={**os.environ,"PYTHONPATH":temporary,"KAGGLE_AGENT_HOME":temporary,
                         "KAGGLE_API_TOKEN":"fixture"},creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual(result.returncode,19,result.stderr)
        self.assertEqual(json.loads(result.stdout),[command,"parent input",False,"python.exe"])
        self.assertEqual(result.stderr.strip(),b"cli stderr")

    def test_owned_mcp_close_reaps_its_child_tree(self):
        with tempfile.TemporaryDirectory() as temporary:
            owner = OwnedMcpProcess([sys.executable, "-B", "-u", "-c",
                "import subprocess,sys,time; "
                "p=subprocess.Popen([sys.executable,'-B','-c','import time;time.sleep(30)']); "
                "print(p.pid,flush=True);time.sleep(30)"],
                Path(temporary) / "gate", stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                child = int(owner.process.stdout.readline().decode("ascii").strip())
                self.assertEqual(stage_watch.process_identity(child)["status"], "live")
            finally:
                owner.close()
            deadline = time.monotonic() + 5
            while stage_watch.process_identity(child) is not None and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertIsNone(stage_watch.process_identity(child))
            self.assertIsNotNone(owner.process.returncode)

    def test_owner_lock_excludes_a_real_second_process(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            code = (
                "import json,sys;from pathlib import Path;import stage_watch; "
                "lock=stage_watch._owner_lock(Path(sys.argv[1])); "
                "lock.__enter__()"
            )
            with stage_watch._owner_lock(directory):
                result = subprocess.run([sys.executable, "-B", "-c", code, str(directory)],
                    env={**os.environ, "PYTHONPATH": str(ROOT / "mcp")},
                    capture_output=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            # Once the first owner releases, an independent process can acquire.
            result = subprocess.run([sys.executable, "-B", "-c", code, str(directory)],
                env={**os.environ, "PYTHONPATH": str(ROOT / "mcp")},
                capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(os.name == "nt", "requires real Windows cmd.exe")
    def test_windows_wrapper_runs_local_team_command_without_provider_auth(self):
        with tempfile.TemporaryDirectory() as temporary:
            result = subprocess.run(["cmd.exe", "/d", "/c", str(ROOT / "bin/kaggle-cli.cmd"),
                "team", "inspect", "--repo", "example/project", "--task-id", "missing-task"],
                cwd=temporary, env={**os.environ, "KAGGLE_AGENT_HOME": temporary},
                capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)["needs_setup"])

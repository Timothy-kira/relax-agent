"""Offline plugin tests: fixture accounts and notebooks, no Kaggle or Relax execution."""

import copy
import json
import os
import sys
import tempfile
import threading
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))

import credentials
import kaggle_server as server
import kernel_batch
import logmonitor


class KernelBatchTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="ka-batch-test-")
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name)
        self.environment = patch.dict(os.environ, {"KAGGLE_AGENT_HOME": str(self.home)})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        # KAGGLE_AGENT_HOME does not relocate old migration sources. Point those at
        # fixture paths too, so no real legacy credential is ever copied into tests.
        for name in ("legacy_path", "legacy_store_path"):
            legacy = patch.object(credentials, name, return_value=self.home / (name + ".json"))
            legacy.start()
            self.addCleanup(legacy.stop)
        credentials.add_account("alpha", "FIXTURE_ALPHA_SECRET", "alpha_user")
        credentials.add_account("beta", "FIXTURE_BETA_SECRET", "beta_user")
        credentials.use_account("alpha")
        self.initial_store = credentials.store_path().read_bytes()
        self.jobs = []
        for account, owner in (("alpha", "alpha_user"), ("beta", "beta_user")):
            folder = self.home / account
            folder.mkdir()
            (folder / "notebook.ipynb").write_text('{"cells":[]}', encoding="utf-8")
            (folder / "kernel-metadata.json").write_text(json.dumps({
                "id": owner + "/cpu-test", "title": "cpu-test", "code_file": "notebook.ipynb",
                "is_private": True, "enable_gpu": False, "enable_tpu": False,
            }), encoding="utf-8")
            self.jobs.append({"id": account, "folder": str(folder), "account": account,
                              "competition": "fixture", "declares": "decl-" + account,
                              "timeout_seconds": 60})
        self.args = {"jobs": self.jobs, "max_parallel": 2, "batch_id": "fixture-batch"}
        self.declarations = patch.object(server.experiment_tree, "pending_declarations",
            return_value=[{"id": "decl-alpha"}, {"id": "decl-beta"}])
        self.declarations.start()
        self.addCleanup(self.declarations.stop)

    def checked_launch(self, args=None):
        args = dict(self.args if args is None else args)
        args["expected_plan_sha256"] = kernel_batch.plan(server, args)["plan_sha256"]
        return kernel_batch.launch(server, args)

    def edit_metadata(self, index, **changes):
        path = Path(self.jobs[index]["folder"]) / "kernel-metadata.json"
        value = json.loads(path.read_text())
        value.update(changes)
        path.write_text(json.dumps(value), encoding="utf-8")

    def test_plan_is_local_and_keeps_account_store(self):
        with patch.object(server, "run_kaggle", side_effect=AssertionError("network attempted")):
            result = kernel_batch.plan(server, self.args)
        self.assertEqual(result["network_mutations"], 0)
        self.assertFalse(result["watcher_started"])
        self.assertEqual(credentials.store_path().read_bytes(), self.initial_store)
        self.assertEqual([job["account"] for job in result["manifest"]["jobs"]], ["alpha", "beta"])
        self.assertNotIn("FIXTURE_", json.dumps(result))

    def test_rejects_owner_mismatch_and_missing_account(self):
        args = copy.deepcopy(self.args)
        args["jobs"][1]["account"] = "alpha"
        with self.assertRaisesRegex(ValueError, "owner"):
            kernel_batch.plan(server, args)
        args["jobs"][1].pop("account")
        with self.assertRaisesRegex(ValueError, "explicit saved account"):
            kernel_batch.plan(server, args)

    def test_missing_username_does_not_fall_back_to_account_alias(self):
        credentials.add_account("unknown_alias", "FIXTURE_NO_LABEL", "")
        args = copy.deepcopy(self.args)
        args["jobs"][0]["account"] = "unknown_alias"
        with self.assertRaisesRegex(ValueError, "no username label"):
            kernel_batch.plan(server, args)

    def test_refuses_public_and_accelerator_metadata(self):
        for changes in ({"is_private": False}, {"enable_gpu": True},
                        {"enable_tpu": True}, {"machine_shape": "gpu"},
                        {"machine_shape": "nvidia-tesla-t4"}):
            with self.subTest(changes=changes):
                self.edit_metadata(1, is_private=True, enable_gpu=False, enable_tpu=False,
                                   machine_shape="cpu")
                self.edit_metadata(1, **changes)
                with self.assertRaises(ValueError):
                    kernel_batch.plan(server, self.args)

    def test_rejects_duplicate_folder_ref_and_declaration(self):
        for field in ("folder", "id", "declares"):
            args = copy.deepcopy(self.args)
            args["jobs"][1][field] = args["jobs"][0][field]
            if field == "folder":
                args["jobs"][1]["account"] = "alpha"
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "duplicate"):
                kernel_batch.plan(server, args)

    def test_mixed_plan_preserves_cpu_default_and_pins_gpu_shape_and_timeout(self):
        self.edit_metadata(1, enable_gpu=True, machine_shape="NvidiaL4")
        self.jobs[1].update(accelerator="gpu", timeout_seconds=7200)
        mixed = kernel_batch.plan(server, self.args)
        a, b = mixed["manifest"]["jobs"]
        self.assertEqual((mixed["manifest"]["accelerator"], a["accelerator"]), ("mixed", "none"))
        self.assertEqual((b["accelerator"], b["wire_accelerator"], b["timeout_seconds"]),
                         ("gpu", "NvidiaL4", 7200))
        self.jobs[1]["timeout_seconds"] = 7201
        with patch.object(server, "tool_call") as submit:
            with self.assertRaisesRegex(ValueError, "expected_plan_sha256"):
                kernel_batch.launch(server, dict(self.args, expected_plan_sha256=mixed["plan_sha256"]))
        submit.assert_not_called()
        self.assertEqual(credentials.store_path().read_bytes(), self.initial_store)

    def test_gpu_preflight_matches_job_metadata_and_time_limit(self):
        for spec, gpu, tpu, shape, seconds in (
                ("gpu", False, False, "", 60), ("gpu", True, True, "NvidiaL4", 60),
                ("gpu", True, False, "cpu", 60), ("gpu", True, False, "tpu", 60),
                ("NvidiaTeslaT4", True, False, "NvidiaL4", 60),
                (None, True, False, "", 60), ("tpu", False, True, "", 60),
                ("gpu", True, False, "NvidiaL4", 43201), ("gpu", True, False, "NvidiaL4", 0)):
            with self.subTest(spec=spec, gpu=gpu, tpu=tpu, shape=shape, seconds=seconds):
                self.edit_metadata(1, enable_gpu=gpu, enable_tpu=tpu, machine_shape=shape)
                self.jobs[1].update(accelerator=spec, timeout_seconds=seconds)
                with self.assertRaises(ValueError):
                    kernel_batch.plan(server, self.args)

    def test_named_gpu_readback_distinguishes_device_shape_and_class(self):
        import io
        for machine_shape, expected in [("NvidiaL4", "match"), ("NvidiaTeslaT4", "MISMATCH"), ("", "unknown")]:
            row = {"ref": "beta_user/cpu-test", "enableGpu": True, "machineShape": machine_shape,
                   "kernelType": "notebook", "language": "python"}
            with self.subTest(shape=machine_shape), patch.object(server.urllib.request, "urlopen") as request:
                request.return_value.__enter__.return_value = io.BytesIO(json.dumps([row]).encode())
                verification = server._verify_accelerator(row["ref"], "NvidiaL4", "beta")
                self.assertEqual(verification["verdict"], expected)
                self.assertEqual(request.call_args.args[0].get_header("Authorization"), "Bearer FIXTURE_BETA_SECRET")

    def test_rejects_closed_declaration_bad_limit_and_force(self):
        for field, value in (("declares", "closed"), ("timeout_seconds", True), ("force", True)):
            args = copy.deepcopy(self.args)
            args["jobs"][0][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                kernel_batch.plan(server, args)
        with self.assertRaises(ValueError):
            kernel_batch.plan(server, dict(self.args, max_parallel=5))

    def test_competition_aliases_cannot_reuse_one_declaration(self):
        args = copy.deepcopy(self.args)
        args["jobs"][1].update(competition="alias", declares="decl-alpha")
        with patch.object(server.experiment_tree, "tree_path_resolved", return_value=str(self.home / "one-tree.json")):
            with self.assertRaisesRegex(ValueError, "duplicate declaration"):
                kernel_batch.plan(server, args)

    def test_ambiguous_alias_is_refused(self):
        with patch.object(server.experiment_tree, "_sibling_trees", return_value=[
            ("one", {"competitionKeys": ["fixture"]}),
            ("two", {"competitionKeys": ["fixture"]}),
        ]):
            with self.assertRaisesRegex(ValueError, "multiple trees"):
                kernel_batch.plan(server, self.args)

    def test_cross_batch_declaration_claim_prevents_resubmit(self):
        with patch.object(server, "tool_call", return_value={"isError": True}):
            self.checked_launch()
        with patch.object(server, "tool_call") as dispatch:
            with self.assertRaisesRegex(ValueError, "already claimed"):
                self.checked_launch(dict(self.args, batch_id="different-batch"))
        dispatch.assert_not_called()

    def test_changed_plan_prevents_all_submissions(self):
        expected = kernel_batch.plan(server, self.args)["plan_sha256"]
        (Path(self.jobs[1]["folder"]) / "notebook.ipynb").write_text("changed", encoding="utf-8")
        with patch.object(server, "tool_call") as dispatch:
            with self.assertRaisesRegex(ValueError, "expected_plan_sha256"):
                kernel_batch.launch(server, dict(self.args, expected_plan_sha256=expected))
        dispatch.assert_not_called()

    def test_parallel_dispatch_account_isolation_receipts_and_monitor(self):
        barrier = threading.Barrier(2)
        seen = []

        def dispatch(name, args):
            self.assertEqual(name, "kaggle_kernel_launch")
            self.assertIs(args["force"], False)
            self.assertIsNot(args.get("monitor"), False)
            self.assertEqual(args["thread_id"], "resource-chat")
            self.assertEqual(args["review_thread_id"], "review-chat")
            self.assertEqual(args["review_workspace"], str(self.home))
            self.assertEqual(args["accelerator"], "none")
            barrier.wait(timeout=5)
            account = args["account"]
            token, _ = credentials.token_for(account)
            seen.append((account, token))
            return {"isError": False, "structuredContent": {
                "submissionStatus": "submitted", "canonicalRef": server._account_username(account) + "/cpu-test",
                "version": 1, "receiptPath": "fixture-push-receipt",
                "runEvidence": {"pid": 123, "progressPath": "fixture-progress"}},
                "content": [{"type": "text", "text": "accepted " + token}]}

        with patch.object(server, "tool_call", side_effect=dispatch):
            result = self.checked_launch(dict(self.args, thread_id="resource-chat", review_thread_id="review-chat",
                                              review_workspace=str(self.home)))
        self.assertEqual(result["phase"], "submissions_complete")
        self.assertEqual(sorted(seen), [("alpha", "FIXTURE_ALPHA_SECRET"), ("beta", "FIXTURE_BETA_SECRET")])
        self.assertEqual(credentials.store_path().read_bytes(), self.initial_store)
        saved = json.loads(Path(result["status_path"]).read_text())
        self.assertNotIn("FIXTURE_", json.dumps(saved))
        self.assertEqual({item["account"] for item in result["monitor_targets"]}, {"alpha", "beta"})
        self.assertEqual(logmonitor.load()["targets"], [])
        self.assertTrue(result["watcher_started"])
        self.assertTrue(all(target["runEvidence"]["pid"] == 123 for target in result["monitor_targets"]))
        with patch.object(server, "tool_call") as dispatch:
            with self.assertRaisesRegex(ValueError, "already exists"):
                self.checked_launch()
        dispatch.assert_not_called()

    def test_unknown_is_persisted_and_never_retried(self):
        def dispatch(name, args):
            raise RuntimeError("ambiguous fixture outcome")

        with patch.object(server, "tool_call", side_effect=dispatch) as submit:
            result = self.checked_launch()
        self.assertEqual(submit.call_count, 2)
        self.assertEqual(result["phase"], "needs_inspection")
        self.assertTrue(all(job["retry_allowed"] is False for job in result["jobs"]))
        self.assertTrue(all(job["phase"] == "needs_inspection" for job in result["jobs"]))
        self.assertIn("do not resubmit", kernel_batch.status(server, self.args)["note"])

    def test_crash_directory_and_submitting_state_are_not_reused(self):
        path, _ = kernel_batch._paths(server, "fixture-batch")
        path.parent.mkdir(parents=True)
        # Even failure before status.json exists cannot allow a duplicate submission.
        with patch.object(server, "tool_call") as dispatch:
            with self.assertRaisesRegex(ValueError, "already exists"):
                self.checked_launch()
        dispatch.assert_not_called()

    def test_submit_rechecks_frozen_bytes(self):
        job = kernel_batch.plan(server, self.args)["manifest"]["jobs"][0]
        (Path(job["folder"]) / job["code_file"]).write_text("changed", encoding="utf-8")
        with patch.object(server, "tool_call") as dispatch:
            with self.assertRaisesRegex(ValueError, "changed after"):
                kernel_batch._submit(server, job)
        dispatch.assert_not_called()

    def test_rejects_absolute_and_traversing_code_file(self):
        for code_file in (str(Path(self.jobs[0]["folder"]) / "notebook.ipynb"),
                          "../alpha/notebook.ipynb", "C:foo.py", "./notebook.ipynb"):
            self.edit_metadata(0, code_file=code_file)
            with self.subTest(code_file=code_file), self.assertRaisesRegex(ValueError, "relative path"):
                kernel_batch.plan(server, self.args)

    def test_submit_uses_snapshot_despite_caller_source_change(self):
        job = kernel_batch.plan(server, self.args)["manifest"]["jobs"][0]
        original_source = Path(job["folder"]) / job["code_file"]
        original_raw = original_source.read_bytes()

        def dispatch(name, args):
            original_source.write_text("later mutation", encoding="utf-8")
            self.assertNotEqual(Path(args["folder"]), Path(job["folder"]))
            self.assertEqual((Path(args["folder"]) / job["code_file"]).read_bytes(), original_raw)
            return {"isError": True}

        with patch.object(server, "tool_call", side_effect=dispatch):
            kernel_batch._submit(server, job)

    def test_accelerator_verify_propagates_explicit_account(self):
        with patch.object(server, "_live_accelerator", return_value="none") as live:
            result = server.tool_call("kaggle_kernel_verify", {
                "account": "beta", "ref": "beta_user/cpu-test", "expected": "none"})
        self.assertFalse(result["isError"])
        live.assert_called_once_with("beta_user/cpu-test", "beta")

    def test_live_accelerator_reads_named_credential(self):
        response = types.SimpleNamespace(read=lambda: b'[{"ref":"beta_user/cpu-test","enableGpu":false,'
                                                 b'"kernelType":"notebook","language":"python"}]')
        response.__enter__ = lambda self: self
        response.__exit__ = lambda *args: None
        # MagicMock supplies the context-manager methods which SimpleNamespace does not.
        with patch.object(server.urllib.request, "urlopen") as request:
            request.return_value.__enter__.return_value = response
            self.assertEqual(server._live_accelerator("beta_user/cpu-test", "beta"), "none")
        sent = request.call_args.args[0]
        self.assertEqual(sent.get_header("Authorization"), "Bearer FIXTURE_BETA_SECRET")

    def test_unpopulated_list_row_is_not_read_as_a_cpu_kernel(self):
        # kernels/list can answer with a summary row whose settings block was never populated.
        # Reading its enableGpu default reported 'none' for a notebook that was on a T4, and the
        # caller then acted on a MISMATCH that no observation supported. Such a row must fall
        # through to the typed record; this test is what stops that guard being deleted to make
        # the suite green.
        response = types.SimpleNamespace(read=lambda: b'[{"ref":"beta_user/cpu-test","enableGpu":false}]')
        response.__enter__ = lambda self: self
        response.__exit__ = lambda *args: None
        with patch.object(server.urllib.request, "urlopen") as request:
            request.return_value.__enter__.return_value = response
            with patch.object(server, "_record_accelerator",
                              return_value="machine:NvidiaTeslaT4") as record:
                actual = server._live_accelerator("beta_user/cpu-test", "beta")
        self.assertEqual(actual, "machine:NvidiaTeslaT4")
        record.assert_called_once_with("beta_user/cpu-test", "beta", prefer_shape=False)

    def test_parallel_cold_cli_probe_is_initialized_once(self):
        started, release = threading.Event(), threading.Event()

        def probe():
            started.set()
            self.assertTrue(release.wait(timeout=5))
            return ["fixture-python", "-m", "kaggle"]

        with patch.object(server, "_KAGGLE_CMD", None), patch.object(server, "_KAGGLE_CMD_PROBED", False):
            with patch.object(server, "_probe_kaggle_command", side_effect=probe) as detect:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    first = pool.submit(server._kaggle_command)
                    self.assertTrue(started.wait(timeout=5))
                    second = pool.submit(server._kaggle_command)
                    release.set()
                    self.assertEqual(first.result(timeout=5), ["fixture-python", "-m", "kaggle"])
                    self.assertEqual(second.result(timeout=5), ["fixture-python", "-m", "kaggle"])
                detect.assert_called_once()

    def test_mcp_surface_defaults_to_plan_and_preserves_account_target(self):
        spec = next(tool for tool in server.TOOLS if tool["name"] == "kaggle_kernel_batch")
        self.assertEqual(spec["inputSchema"]["properties"]["action"]["default"], "plan")
        result = server.tool_call("kaggle_kernel_batch", self.args)
        self.assertFalse(result["isError"])
        result = server.tool_call("kaggle_log_monitor", {
            "action": "target", "kind": "kaggle", "ref": "beta_user/cpu-test", "account": "beta"})
        self.assertFalse(result["isError"])
        self.assertEqual(logmonitor.load()["targets"][0]["account"], "beta")
        for action in ("get", "status"):
            response = server.tool_call("kaggle_log_monitor", {"action": action})
            self.assertIn("account=beta", response["content"][0]["text"])
            self.assertEqual(response["structuredContent"]["targets"][0]["account"], "beta")


if __name__ == "__main__":
    unittest.main()

"""Offline tests of the actual shared Kaggle push boundary; no network/tasks."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import credentials
import kaggle_pool
import kaggle_server as server
import kernel_batch
import kernel_run_hook
import resource_pool


class KagglePoolTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        patch = mock.patch.dict(os.environ, {"KAGGLE_AGENT_HOME": str(self.home), "CODEX_THREAD_ID": "fixture-chat"})
        patch.start(); self.addCleanup(patch.stop)
        for field in ("legacy_path", "legacy_store_path"):
            patch = mock.patch.object(credentials, field, return_value=self.home / (field + ".json"))
            patch.start(); self.addCleanup(patch.stop)
        credentials.add_account("alias", "FIXTURE_POOL_TOKEN", "Owner")
        credentials.add_account("second-alias", "FIXTURE_POOL_TOKEN", "owner")
        credentials.use_account("alias")
        self.initial_store = credentials.store_path().read_bytes()
        self.calls = []
        self.declarations = [{"id": "decl-" + str(number), "kind": "experiment",
                              "status": "planned", "recipe": {}} for number in range(4)]
        def gate(folder, account, label, *, context, token):
            context.update(version="1", state="complete", id=123)
        self.patch(server, "_push_gate", side_effect=gate)
        self.identity = self.patch(server, "_verify_push_owner", return_value=None)
        self.patch(server, "_ownership_rpc", side_effect=AssertionError("Unexpected real API use"))
        self.patch(server, "_verify_accelerator", return_value={"actual": "none", "verdict": "match", "readsAs": "fixture"})
        self.patch(server.experiment_tree, "pending_declarations", return_value=self.declarations)
        self.patch(server.experiment_tree, "load", return_value={"currentRound": 1})
        self.patch(server.experiment_tree, "_current", return_value={"nodes": {
            item["id"]: dict(item) for item in self.declarations}})
        self.patch(server.experiment_tree, "_sibling_trees", return_value=[])
        self.patch(server.experiment_tree, "tree_path_resolved", return_value=self.home / "tree.json")
        self.patch(server, "run_kaggle", side_effect=self.push)

    def patch(self, target, name, **kwargs):
        patch = mock.patch.object(target, name, **kwargs)
        value = patch.start(); self.addCleanup(patch.stop)
        return value

    def folder(self, slug, *, gpu=False, tpu=False):
        path = self.home / slug
        path.mkdir()
        (path / "notebook.ipynb").write_text('{"cells":[]}')
        (path / "kernel-metadata.json").write_text(json.dumps({"id": "Owner/" + slug,
            "title": slug, "code_file": "notebook.ipynb", "is_private": True,
            "enable_gpu": gpu, "enable_tpu": tpu}))
        return path

    def push(self, argv, account, **kwargs):
        self.assertEqual(argv[:2], ["kernels", "push"])
        self.assertEqual(kwargs["_token"], "FIXTURE_POOL_TOKEN")
        metadata = json.loads((Path(argv[argv.index("-p") + 1]) / "kernel-metadata.json").read_text())
        self.calls.append((metadata["id"], account))
        return 0, "Kernel version 2 successfully pushed. Please check progress at https://www.kaggle.com/code/" + metadata["id"] + "\n", ""

    def guarded(self, folder, *, account="alias", force=False):
        return server._guarded_push(str(folder), account, "fixture push",
            ["kernels", "push", "-p", str(folder)], force, thread_id="fixture-chat")

    def active(self):
        return resource_pool.status(provider="kaggle", account_id="owner", active_only=True)

    def test_two_cpu_refs_share_canonical_account_and_third_never_pushes(self):
        first, second, third = [self.folder(value) for value in ("one", "two", "three")]
        self.assertFalse(self.guarded(first)["isError"])
        self.assertFalse(self.guarded(second, account="second-alias")["isError"])
        result = self.guarded(third)
        self.assertTrue(result["isError"])
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.active()["usage"][0]["cpu"], 2)
        self.assertEqual({claim["account_id"] for claim in self.active()["claims"]}, {"owner"})
        self.assertEqual(credentials.store_path().read_bytes(), self.initial_store)

    def test_owner_checked_with_pinned_token_and_exact_version_saved_without_secret(self):
        path = self.folder("owned")
        result = self.guarded(path)
        self.identity.assert_called_once()
        self.assertEqual(self.identity.call_args.args[:3], ("Owner/owned", "alias", "FIXTURE_POOL_TOKEN"))
        claim = result["structuredContent"]["resourcePoolClaim"]
        self.assertEqual(claim["state"], "queued")
        self.assertEqual(claim["run_ref"], "Owner/owned/v2")
        self.assertNotIn("FIXTURE_POOL_TOKEN", resource_pool.store_path().read_text())

    def test_unknown_reply_retains_claim_and_force_cannot_replay_same_notebook(self):
        path = self.folder("unknown")
        with mock.patch.object(server, "run_kaggle", return_value=(1, "", "connection lost")) as push:
            result = self.guarded(path)
            again = self.guarded(path, force=True)
        self.assertTrue(result["isError"])
        self.assertTrue(again["isError"])
        self.assertEqual(push.call_count, 1)
        self.assertEqual(self.active()["claims"][0]["state"], "unknown")

    def test_network_exception_marks_unknown_instead_of_freeing_slot(self):
        path = self.folder("exception")
        with mock.patch.object(server, "run_kaggle", side_effect=OSError("fixture connection lost")):
            result = self.guarded(path)
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"]["submissionStatus"], "unknown")
        self.assertEqual(self.active()["claims"][0]["state"], "unknown")

    def test_verified_pre_save_failure_releases_only_its_claim_and_allows_normal_new_attempt(self):
        import push_transport
        path = self.folder("auth-failure")

        def authentication_failure(command, account, **options):
            destination = options["_push_witness"]
            _, expected = push_transport.parent_context(command, 30, claim_id=destination["claim_id"])
            witness = push_transport.PushWitness(expected, expected["context_sha256"])
            child_pid = os.getpid() + 100000
            with mock.patch.object(os, "getpid", return_value=child_pid):
                witness.write("pre_save_error", "SDKReadError")
            proof = push_transport.verify_witness(expected, child_pid, 1)
            self.assertTrue(proof["verified"])
            destination.clear()
            destination.update(proof)
            return 1, "", "fixture authentication failed before Save"

        with mock.patch.object(server, "run_kaggle", side_effect=authentication_failure):
            result = self.guarded(path)
        self.assertEqual(result["structuredContent"]["submissionStatus"], "not_sent")
        self.assertEqual(result["structuredContent"]["resourcePoolClaim"]["state"], "not_submitted")
        self.assertEqual(self.active()["usage"][0]["total"], 0)
        self.assertFalse(self.guarded(path)["isError"])
        self.assertEqual(len(self.calls), 1)

    def test_incomplete_boundary_proof_keeps_unknown_occupancy(self):
        path = self.folder("no-witness")

        def failed(command, account, **options):
            options["_push_witness"].clear()
            options["_push_witness"].update({"verified": False})
            return 1, "", "connection closed"

        with mock.patch.object(server, "run_kaggle", side_effect=failed):
            result = self.guarded(path)
        self.assertEqual(result["structuredContent"]["submissionStatus"], "unknown")
        self.assertEqual(self.active()["claims"][0]["state"], "unknown")

    def test_local_receipt_failure_before_request_releases_only_reservation(self):
        path = self.folder("no-request")
        with mock.patch.object(server, "_write_push_receipt", side_effect=OSError("fixture disk failure")):
            result = self.guarded(path)
        self.assertTrue(result["isError"])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.active()["usage"][0]["total"], 0)
        history = resource_pool.status()["claims"]
        self.assertEqual(history[0]["state"], "not_submitted")
        self.assertFalse(history[0]["history"][-1]["evidence"]["remote_request_issued"])

    def test_wrong_remote_owner_cannot_consume_a_slot_or_push(self):
        path = self.folder("foreign-token")
        with mock.patch.object(server, "_verify_push_owner", side_effect=ValueError("Remote identity differs")):
            result = self.guarded(path)
        self.assertTrue(result["isError"])
        self.assertEqual(self.calls, [])
        self.assertEqual(resource_pool.status()["claims"], [])

    def test_cpu_gpu_and_tpu_share_total_capacity_without_changing_hardware(self):
        gpu = self.folder("gpu", gpu=True)
        tpu = self.folder("tpu", tpu=True)
        self.assertFalse(self.guarded(gpu)["isError"])
        self.assertFalse(self.guarded(tpu)["isError"])
        self.assertTrue(self.guarded(self.folder("cpu-blocked"))["isError"])
        usage = self.active()["usage"][0]
        self.assertEqual((usage["cpu"], usage["gpu"], usage["tpu"], usage["total"]), (0, 1, 1, 2))

    def test_ambiguous_hardware_never_falls_back_to_cpu(self):
        path = self.folder("ambiguous")
        metadata = json.loads((path / "kernel-metadata.json").read_text())
        metadata.pop("enable_gpu")
        (path / "kernel-metadata.json").write_text(json.dumps(metadata))
        self.assertTrue(self.guarded(path)["isError"])
        self.assertEqual(self.calls, [])
        self.assertEqual(resource_pool.status()["claims"], [])

    def test_kernel_launch_and_raw_push_both_admit_once_at_shared_boundary(self):
        path = self.folder("launch")
        result = server.tool_call("kaggle_kernel_launch", {"folder": str(path), "account": "alias",
            "competition": "fixture", "declares": "decl-0", "accelerator": "none", "monitor": False,
            "thread_id": "current-chat"})
        self.assertFalse(result["isError"], result)
        raw = server.tool_call("kaggle_kernels_push", {"folder": str(self.folder("raw")),
            "account": "alias", "thread_id": "current-chat"})
        self.assertFalse(raw["isError"], raw)
        claims = self.active()["claims"]
        self.assertEqual(len(claims), 2)
        self.assertEqual({value["thread_id"] for value in claims}, {"current-chat"})
        self.assertEqual(len(self.calls), 2)

    def test_batch_actual_dispatch_is_admitted_once_and_preserves_chat_identity(self):
        jobs = []
        for number in range(2):
            jobs.append({"id": "job-" + str(number), "folder": str(self.folder("batch-" + str(number))),
                "account": "alias", "competition": "fixture", "declares": "decl-" + str(number)})
        args = {"jobs": jobs, "batch_id": "actual-boundary", "thread_id": "batch-chat"}
        args["expected_plan_sha256"] = kernel_batch.plan(server, args)["plan_sha256"]
        with mock.patch.object(kernel_run_hook.subprocess, "Popen", return_value=mock.Mock(pid=123)) as spawn:
            result = kernel_batch.launch(server, args)
        self.assertEqual(result["phase"], "submissions_complete", result)
        self.assertTrue(result["watcher_started"])
        self.assertEqual(spawn.call_count, 2)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(self.active()["claims"]), 2)
        self.assertEqual({value["thread_id"] for value in self.active()["claims"]}, {"batch-chat"})

    def test_default_account_is_frozen_for_readback_when_another_actor_switches_active(self):
        path = self.folder("frozen-selection")
        def switched(argv, account, **kwargs):
            result = self.push(argv, account, **kwargs)
            credentials.use_account("second-alias")  # Simulate another chat/user.
            return result
        with mock.patch.object(server, "run_kaggle", side_effect=switched), \
             mock.patch.object(server, "_verify_accelerator", return_value={"actual": "none", "verdict": "match", "readsAs": "fixture"}) as readback:
            result = server.tool_call("kaggle_kernel_launch", {"folder": str(path),
                "competition": "fixture", "declares": "decl-0", "accelerator": "none", "monitor": False})
        self.assertFalse(result["isError"], result)
        self.assertEqual(self.calls[0][1], "alias")
        self.assertEqual(readback.call_args.args[2], "alias")

    def test_batch_gpu_accounts_keep_separate_cli_shapes_budgets_claims_and_monitors(self):
        credentials.add_account("gpu-b", "FIXTURE_GPU_B", "owner_b")
        original_store = credentials.store_path().read_bytes()
        jobs = []
        for i, (account, owner, request, shape, timeout) in enumerate([
                ("alias", "Owner", "gpu", "NvidiaL4", 1800),
                ("gpu-b", "owner_b", "NvidiaTeslaT4", "NvidiaTeslaT4", 4200)]):
            folder = self.folder("gpu-batch-" + str(i), gpu=True)
            meta = folder / "kernel-metadata.json"
            value = json.loads(meta.read_text())
            value.update(id=owner + "/" + folder.name, machine_shape=shape)
            meta.write_text(json.dumps(value))
            jobs.append({"id": str(i), "account": account, "folder": str(folder),
                         "accelerator": request, "timeout_seconds": timeout,
                         "competition": "fixture", "declares": "decl-" + str(i)})
        args = {"jobs": jobs, "batch_id": "two-gpu-owners", "max_parallel": 2, "thread_id": "gpu-chat"}
        planned = server.tool_call("kaggle_kernel_batch", args)["structuredContent"]
        args.update(action="launch", expected_plan_sha256=planned["plan_sha256"])
        sent = {}

        def remote(argv, account, **kwargs):
            meta = json.loads((Path(argv[argv.index("-p") + 1]) / "kernel-metadata.json").read_text())
            sent[account] = (argv[argv.index("--accelerator") + 1], argv[argv.index("--timeout") + 1],
                             kwargs["_token"], meta["enable_gpu"], meta["enable_tpu"])
            return 0, "Kernel version 2 successfully pushed. Please check progress at https://www.kaggle.com/code/" + meta["id"], ""

        def readback(ref, expected, account):
            return {"ref": ref, "actual": "machine:" + expected, "verdict": "match", "readsAs": "fixture"}

        with mock.patch.object(server, "run_kaggle", side_effect=remote), \
                mock.patch.object(server, "_verify_accelerator", side_effect=readback), \
                mock.patch.object(kernel_run_hook.subprocess, "Popen", return_value=mock.Mock(pid=123)):
            result = server.tool_call("kaggle_kernel_batch", args)["structuredContent"]
        self.assertEqual(result["phase"], "submissions_complete", result)
        self.assertEqual(sent, {"alias": ("NvidiaL4", "1800", "FIXTURE_POOL_TOKEN", True, False),
                                "gpu-b": ("NvidiaTeslaT4", "4200", "FIXTURE_GPU_B", True, False)})
        active = resource_pool.status(active_only=True)["claims"]
        self.assertEqual({(c["account_id"], c["accelerator"], c["state"]) for c in active},
                         {("owner", "gpu", "queued"), ("owner_b", "gpu", "queued")})
        self.assertTrue(result["watcher_started"])
        self.assertEqual({(t["account"], t["wire_accelerator"], t["timeout_seconds"], t["version"],
                           t["accelerator_readback"]["verdict"]) for t in result["monitor_targets"]},
                         {("alias", "NvidiaL4", 1800, 2, "match"), ("gpu-b", "NvidiaTeslaT4", 4200, 2, "match")})
        self.assertEqual(credentials.store_path().read_bytes(), original_store)

    def test_batch_local_preflight_rejects_three_cpu_jobs_across_same_owner_aliases(self):
        jobs = [{"id": "job-" + str(number), "folder": str(self.folder("count-" + str(number))),
                 "account": "alias" if number != 2 else "second-alias", "competition": "fixture",
                 "declares": "decl-" + str(number)} for number in range(3)]
        with self.assertRaisesRegex(ValueError, "per-account capacity"):
            kernel_batch.plan(server, {"jobs": jobs})
        self.assertEqual(self.calls, [])
        self.assertFalse((self.home / "kernel-batch-declarations").exists())


if __name__ == "__main__":
    unittest.main()

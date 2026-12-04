"""Offline admission tests: fake worker/transport, isolated metadata only."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import colab_accounts as accounts
import colab_jobs as jobs
import colab_transport as transport
import resource_pool
import stage_watch


class JobsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = mock.patch.dict(os.environ, {"KAGGLE_AGENT_HOME": str(self.root)})
        self.env.start()
        self.addCleanup(self.env.stop)
        tree = jobs.experiment_tree.empty_tree()
        tree["tree"]["nodes"] = {value: {"id": value, "kind": "experiment", "status": "planned"}
            for value in ("e1", "run-two", "run-three", "race-one", "race-two", "race-three")}
        jobs.experiment_tree.save("demo", tree)
        for patch in (mock.patch.object(transport, "is_windows", return_value=False),):
            patch.start()
            self.addCleanup(patch.stop)
        self.profile = accounts.manage({"action": "add", "name": "test", "transport": "native"})["account"]
        with accounts._transaction() as data:
            data["accounts"]["test"]["verified_email"] = "alice@example.com"
        self.script = self.root / "never_execute.py"
        self.script.write_text("raise RuntimeError('MUST_NOT_EXECUTE_LOCALLY')\n")
        self.args = {"account": "test", "script": str(self.script), "competition": "demo", "declares": "e1",
                     "run_id": "run-one", "timeout_seconds": 20, "watch": {"thread_id": "test-thread"}}
        self.child = mock.Mock(pid=98765)
        self.popen = mock.patch.object(jobs.subprocess, "Popen", return_value=self.child)
        self.popen_mock = self.popen.start()
        self.addCleanup(self.popen.stop)
        self.prepare = mock.patch.object(stage_watch, "prepare", return_value={"config_sha256": "frozen"})
        self.prepare.start()
        self.addCleanup(self.prepare.stop)
        self.start = mock.patch.object(stage_watch, "start", return_value={"started": True, "pid": 12345})
        self.start_mock = self.start.start()
        self.addCleanup(self.start.stop)

    def launch(self, **extra):
        args = {**self.args, **extra}
        if "run_id" in extra and "declares" not in extra:
            args["declares"] = extra["run_id"]
        args["expected_plan_sha256"] = jobs.plan(args)["plan_sha256"]
        return jobs.launch(args)

    def claim(self):
        return accounts.home_dir() / "experiments/account-claims" / (self.profile["id"] + "-run-one.json")

    def test_plan_is_source_bytes_only_and_no_background_or_remote_work(self):
        planned = jobs.plan(self.args)
        self.assertEqual(planned["manifest"]["script_sha256"], jobs._sha(self.script.read_bytes()))
        self.assertEqual(planned["remote_mutations"], 0)
        self.popen_mock.assert_not_called()
        self.assertFalse(self.claim().exists())

    def test_inputs_bind_plan_to_bytes_destination_and_freeze_at_launch(self):
        source = self.root / "input bytes"
        source.write_bytes(b"first")
        inputs = [[str(source), "/content/data/input bytes"]]
        original = jobs.plan(self.args)
        self.assertNotIn("inputs", original["manifest"])
        self.assertEqual(jobs.plan({**self.args, "inputs": []}), original)
        old = jobs.plan({**self.args, "inputs": inputs})
        self.assertEqual(old["manifest"]["inputs"][0]["sha256"], jobs._sha(b"first"))
        with self.assertRaisesRegex(ValueError, "plan_sha256"):
            jobs.launch({**self.args, "inputs": [[str(source), "/content/elsewhere"]],
                         "expected_plan_sha256": old["plan_sha256"]})
        source.write_bytes(b"other")
        with self.assertRaisesRegex(ValueError, "plan_sha256"):
            jobs.launch({**self.args, "inputs": inputs, "expected_plan_sha256": old["plan_sha256"]})
        entered = self.launch(inputs=inputs)
        source.unlink()
        self.assertEqual((Path(entered["manifest"]).parent / "inputs" / "0").read_bytes(), b"other")

    def test_snapshot_race_unwinds_all_local_claims_before_a_worker_exists(self):
        self.script.with_suffix(".dat").write_bytes(b"original")
        local = self.script.with_suffix(".dat")
        inputs = [[str(local), "/content/sample"]]
        digest = jobs.plan({**self.args, "inputs": inputs})["plan_sha256"]
        snapshot = jobs.colab_inputs.snapshot_inputs

        def race(directory, rows):
            local.write_bytes(b"modified")
            snapshot(directory, rows)

        with mock.patch.object(jobs.colab_inputs, "snapshot_inputs", side_effect=race):
            with self.assertRaisesRegex(ValueError, "during snapshot"):
                jobs.launch({**self.args, "inputs": inputs, "expected_plan_sha256": digest})
        self.popen_mock.assert_not_called()
        self.assertFalse(self.claim().exists())
        self.assertTrue(jobs.status("run-one")["claim_released"])

    def test_declared_input_destinations_are_distinct_files_under_content(self):
        for paths in (["/tmp/foo"], ["/content"], ["/content/../etc/file"], ["/content//duplicate"],
                      ["/content/a", "/content/a"], ["/content/a", "/content/a/file"],
                      ["/content/a/file", "/content/a"]):
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                jobs.plan({**self.args, "inputs": [[str(self.script), remote] for remote in paths]})
        self.popen_mock.assert_not_called()

    def test_plan_refuses_a_legacy_task13_declaration_under_task14(self):
        tree = jobs.experiment_tree.load("demo")
        tree["competition"] = "relax-task14"
        tree["tree"]["nodes"]["e1"]["recipe"] = {"taskChecklist": "task-13@1"}
        jobs.experiment_tree.save("demo", tree)
        with self.assertRaisesRegex(ValueError, "Task ownership mismatch"):
            jobs.plan(self.args)
        self.popen_mock.assert_not_called()
        self.assertFalse(self.claim().exists())

    def test_claim_created_inside_accounts_transaction_and_blocks_mutations(self):
        original = Path.open
        seen = []
        def open_checked(path, *args, **kwargs):
            if path == self.claim() and args and args[0] == "x":
                seen.append((accounts.home_dir() / "accounts.lock").exists())
            return original(path, *args, **kwargs)
        with mock.patch.object(Path, "open", open_checked):
            result = self.launch()
        self.assertEqual(seen, [True])
        for action in ("rename", "remove"):
            with self.assertRaises(accounts.AccountError):
                accounts.manage({"action": action, "name": "test", "new_name": "renamed"})
        self.assertTrue((Path(result["manifest"]).parent / "go").exists())
        self.assertFalse((accounts.home_dir() / "accounts.lock").exists())

    def test_short_project_keeps_allocation_and_cleanup_inside_watch_deadline(self):
        self.launch(timeout_seconds=1)
        watch = stage_watch.prepare.call_args.args[1]
        allocation = jobs.colab_allocation.CREATE_SECONDS + jobs.IDENTITY_RECHECK_SECONDS + jobs.colab_allocation.INSPECT_SECONDS
        self.assertGreaterEqual(watch["stalled_seconds"], allocation)
        self.assertEqual(watch["deadline_seconds"], 1 + jobs.WATCH_OVERHEAD_SECONDS)
        active = watch["deadline_seconds"] - jobs.CLEANUP_SECONDS - jobs.ARCHIVE_GRACE_SECONDS
        self.assertGreaterEqual(active, 60 + allocation + 60 + 1)

    def test_profile_rename_between_plan_and_admission_is_refused(self):
        prepared = jobs.plan(self.args)
        args = {**self.args, "expected_plan_sha256": prepared["plan_sha256"]}
        def changed(_args):
            accounts.manage({"action": "rename", "name": "test", "new_name": "renamed"})
            return prepared
        with mock.patch.object(jobs, "plan", side_effect=changed), self.assertRaisesRegex(ValueError, "changed"):
            jobs.launch(args)
        self.assertFalse(self.claim().exists())
        self.popen_mock.assert_not_called()

    def test_profile_fingerprint_and_email_rechecked_under_admission_lock(self):
        for key, value in (("executable", "/usr/local/bin/colab"), ("verified_email", "other@example.com")):
            with self.subTest(key=key):
                prepared = jobs.plan(self.args)
                args = {**self.args, "run_id": "check-" + key, "expected_plan_sha256": prepared["plan_sha256"]}
                with accounts._transaction() as data:
                    old = data["accounts"]["test"][key]
                    data["accounts"]["test"][key] = value
                with mock.patch.object(jobs, "plan", return_value=prepared), self.assertRaises(ValueError):
                    jobs.launch(args)
                with accounts._transaction() as data:
                    data["accounts"]["test"][key] = old
                self.assertFalse(self.claim().exists())
        self.popen_mock.assert_not_called()

    def test_second_cpu_is_admitted_and_third_cannot_replace_existing_claims(self):
        self.launch()
        first = self.claim().read_bytes()
        self.launch(run_id="run-two", watch={"thread_id": "second-chat"})
        with self.assertRaises(resource_pool.CapacityError):
            self.launch(run_id="run-three")
        self.assertEqual(self.claim().read_bytes(), first)
        self.assertEqual(self.popen_mock.call_count, 2)
        self.assertEqual(resource_pool.status(active_only=True)["usage"][0]["cpu"], 2)

    def test_tpu_request_is_recorded_as_tpu_not_gpu(self):
        self.launch(accelerator="v5e1")
        claim = resource_pool.status(active_only=True)["claims"][0]
        self.assertEqual(claim["accelerator"], "tpu")

    def test_simultaneous_launches_admit_only_two_cpu_owners(self):
        run_ids = ("race-one", "race-two", "race-three")
        prepared = {value: jobs.plan({**self.args, "declares": value}) for value in run_ids}
        rendezvous = threading.Barrier(3)
        results = []
        def synchronized_plan(_args):
            rendezvous.wait(timeout=3)
            return prepared[_args["run_id"]]
        def attempt(run_id):
            try:
                jobs.launch({**self.args, "run_id": run_id, "declares": run_id,
                    "expected_plan_sha256": prepared[run_id]["plan_sha256"]})
                results.append("accepted")
            except ValueError:
                results.append("refused")
        with mock.patch.object(jobs, "plan", side_effect=synchronized_plan):
            threads = [threading.Thread(target=attempt, args=(value,)) for value in run_ids]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive())
        self.assertCountEqual(results, ["accepted", "accepted", "refused"])
        self.assertEqual(self.popen_mock.call_count, 2)

    def test_plan_enforces_integer_budget_and_remote_artifact_boundary(self):
        for value in (True, 0, 42301, 2.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                jobs.plan({**self.args, "timeout_seconds": value})
        self.assertEqual(jobs.plan({**self.args, "timeout_seconds": 42300})["manifest"]["timeout_seconds"], 42300)
        for value in ("/etc/passwd", "/content/../private", "/content/bad\x00"):
            with self.subTest(path=value), self.assertRaises(ValueError):
                jobs.plan({**self.args, "artifacts": [value]})

    def test_snapshot_failure_rolls_back_before_any_worker(self):
        original = Path.write_bytes
        def write(path, raw):
            if path.name == "script.py":
                raise OSError("offline snapshot failure")
            return original(path, raw)
        with mock.patch.object(Path, "write_bytes", write), self.assertRaises(OSError):
            self.launch()
        self.assertFalse(self.claim().exists())
        self.assertEqual(resource_pool.status(active_only=True)["claims"], [])
        self.popen_mock.assert_not_called()
        self.assertEqual(list((self.root / "kernel-batch-declarations").glob("*.json")), [])

    def test_not_started_watcher_never_opens_go_and_rolls_back(self):
        self.start_mock.return_value = {"started": False}
        with self.assertRaisesRegex(RuntimeError, "watcher did not start"):
            self.launch()
        self.assertFalse(self.claim().exists())
        self.assertEqual(resource_pool.status(active_only=True)["claims"], [])
        self.assertFalse((jobs.job_directory("run-one") / "go").exists())
        self.child.terminate.assert_called_once()
        self.assertEqual(list((self.root / "kernel-batch-declarations").glob("*.json")), [])

    def test_declaration_cannot_be_replayed_with_a_new_run_or_profile(self):
        self.launch()
        with self.assertRaises(ValueError):
            self.launch(run_id="run-two", declares="e1")
        accounts.manage({"action": "add", "name": "other", "transport": "native"})
        with accounts._transaction() as data:
            data["accounts"]["other"]["verified_email"] = "other@example.com"
        with self.assertRaises(ValueError):
            self.launch(run_id="run-three", declares="e1", account="other")
        self.assertEqual(self.popen_mock.call_count, 1)
        self.assertEqual(len(resource_pool.status(active_only=True)["claims"]), 1)

    def test_simultaneous_same_declaration_admits_one_even_with_two_free_slots(self):
        prepared = jobs.plan(self.args)
        rendezvous = threading.Barrier(2)
        results = []
        def prepare(_args):
            rendezvous.wait(timeout=3)
            return prepared
        def attempt(value):
            try:
                jobs.launch({**self.args, "run_id": value, "expected_plan_sha256": prepared["plan_sha256"]})
                results.append("accepted")
            except ValueError:
                results.append("refused")
        with mock.patch.object(jobs, "plan", side_effect=prepare):
            threads = [threading.Thread(target=attempt, args=(value,)) for value in ("race-one", "race-two")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive())
        self.assertCountEqual(results, ["accepted", "refused"])
        self.assertEqual(self.popen_mock.call_count, 1)
        self.assertEqual(len(resource_pool.status(active_only=True)["claims"]), 1)

    def test_kaggle_declaration_claim_also_blocks_colab(self):
        identity = jobs.plan(self.args)["manifest"]["declaration_identity"]
        path = jobs._declaration_path(identity)
        jobs._save(path, {"batch_id": "existing-kaggle", "identity": identity})
        original = path.read_bytes()
        with self.assertRaises(ValueError):
            self.launch()
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(resource_pool.status(active_only=True)["claims"], [])

    def test_alias_resolving_to_same_tree_cannot_bypass_declaration_claim(self):
        self.launch()
        identity = jobs.plan(self.args)["manifest"]["declaration_identity"]
        with mock.patch.object(jobs.experiment_tree, "tree_path_resolved", return_value=identity["tree_path"]):
            with self.assertRaises(ValueError):
                self.launch(run_id="run-two", declares="e1", competition="demo-alias")
        self.assertEqual(self.popen_mock.call_count, 1)

    def test_owned_release_does_not_delete_a_foreign_claim(self):
        result = self.launch()
        manifest = jobs._read(Path(result["manifest"]))
        value = jobs._read(self.claim())
        value["claim_token"] = "foreign"
        jobs._save(self.claim(), value)
        self.assertFalse(jobs._release_claim(manifest))
        self.assertTrue(self.claim().exists())

    def test_releasing_one_of_two_keeps_account_mutation_blocked(self):
        first = self.launch()
        second = self.launch(run_id="run-two")
        self.assertTrue(jobs._release_claim(jobs._read(Path(first["manifest"]))))
        self.assertEqual(resource_pool.status(active_only=True)["usage"][0]["cpu"], 1)
        with self.assertRaises(accounts.AccountError):
            accounts.manage({"action": "remove", "name": "test"})
        self.assertTrue(jobs._release_claim(jobs._read(Path(second["manifest"]))))
        accounts.manage({"action": "rename", "name": "test", "new_name": "renamed"})
        self.assertEqual(accounts.resolve("renamed")["id"], self.profile["id"])

    def test_terminal_stop_does_not_change_status_and_logs_are_bounded(self):
        result = self.launch()
        directory = Path(result["manifest"]).parent
        jobs._save(directory / "status.json", {"run_id": "run-one", "phase": "complete"})
        (directory / "execution.log").write_text("abcdef")
        self.assertEqual(jobs.logs("run-one", 3)["text"], "def")
        self.assertEqual(jobs.stop("run-one")["phase"], "complete")
        self.assertFalse((directory / "stop-request.json").exists())


if __name__ == "__main__":
    unittest.main()

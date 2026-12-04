"""Offline lifecycle tests; official transport is faked, project code is never run."""
import json
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import colab_accounts as accounts
import colab_jobs as jobs
import colab_worker as worker
import resource_pool
import test_colab_jobs as fixtures


class WorkerTests(unittest.TestCase):
    def setUp(self):
        fixtures.JobsTests.setUp(self)
        result = fixtures.JobsTests.launch(self)
        self.manifest_path = Path(result["manifest"])
        self.directory = self.manifest_path.parent
        self.manifest = jobs._read(self.manifest_path)
        self.calls = []
        self.output_chunks = None
        self.identity_stdout = "Email: alice@example.com\n"
        self.hardware_stdout = "Hardware: CPU\n"
        self.new_exit = 0
        self.new_exception = None
        self.observation = {"status": "unknown", "server_count": 1}
        self.exec_exit = 0
        self.stop_exit = 0
        self.stop_stdout = "[colab] Session terminated.\n"
        self.download_exit = 0
        patch = mock.patch.object(worker.colab_transport, "run_colab", side_effect=self.transport)
        patch.start()
        self.addCleanup(patch.stop)

    def claim(self):
        return fixtures.JobsTests.claim(self)

    def terminal(self, phase="complete", code=0, **extra):
        return worker.PROGRESS + json.dumps({"run_id": self.manifest["run_id"],
            "event_nonce": self.manifest["event_nonce"], "phase": phase, "exit_code": code,
            "timed_out": phase == "timeout", **extra}) + "\n"

    def transport(self, account, argv, **kwargs):
        self.calls.append((account, argv, kwargs))
        result = {"exit_code": 0, "stdout": "", "stderr": ""}
        if argv[0] == "whoami":
            result["stdout"] = self.identity_stdout
        elif argv[0] == "new":
            if self.new_exception:
                raise self.new_exception
            result["exit_code"] = self.new_exit
            intent = jobs._read(self.directory / "allocation-intent.json")
            self.assertEqual(intent["notebook_id"], kwargs["allocation_id"])
            self.assertEqual(intent["profile_fingerprint"], self.manifest["profile_fingerprint"])
            result["stdout"] = json.dumps({"status": "owned", "session": self.manifest["session"],
                "notebook_id": kwargs["allocation_id"], "endpoint_sha256": "9" * 64})
        elif argv[0] == "inspect-assignment":
            result["stdout"] = json.dumps({"session": self.manifest["session"],
                "notebook_id": kwargs["allocation_id"], **self.observation})
        elif argv[0] == "status":
            result["stdout"] = self.hardware_stdout
        elif argv[0] == "exec":
            # Only serialize the remote wrapper. It is not compiled or run here.
            self.assertIn("source_base64", kwargs["stdin"])
            for chunk in self.output_chunks if self.output_chunks is not None else [self.terminal()]:
                kwargs["on_output"](chunk)
            result["exit_code"] = self.exec_exit
        elif argv[0] == "download":
            result["exit_code"] = self.download_exit
        elif argv[0] == "stop":
            result["exit_code"] = self.stop_exit
            result["stdout"] = self.stop_stdout
        else:
            self.fail("Unexpected official CLI operation: " + argv[0])
        return result

    def run_worker(self):
        worker.work(self.manifest_path)
        return jobs._read(self.directory / "status.json")

    def commands(self):
        return [argv[0] for _account, argv, _kwargs in self.calls]

    def test_success_requires_unique_terminal_and_cleanup_before_release(self):
        state = self.run_worker()
        self.assertEqual(state["phase"], "complete")
        self.assertTrue(state["cleanup_confirmed"])
        self.assertFalse(self.claim().exists())
        self.assertEqual(resource_pool.status()["claims"][0]["state"], "completed")
        self.assertTrue(Path(self.manifest["declaration_claim"]).exists())
        self.assertEqual(self.commands(), ["whoami", "new", "status", "exec", "download", "stop"])
        self.assertTrue(all(account == "test" for account, _argv, _kwargs in self.calls))
        for _account, argv, _kwargs in self.calls:
            if "-s" in argv:
                self.assertEqual(argv[argv.index("-s") + 1], self.manifest["session"])

    def test_chunked_marker_is_reassembled_without_losing_terminal(self):
        marker = self.terminal()
        self.output_chunks = [marker[:9], marker[9:37], marker[37:-1], marker[-1:]]
        self.assertEqual(self.run_worker()["phase"], "complete")

    def set_inputs(self):
        data = self.root / "training input"
        data.write_bytes(b"example input")
        self.manifest["inputs"] = jobs.colab_inputs.plan_inputs(
            [[str(data), "/content/first"], [str(data), "/content/data/second"]])
        jobs.colab_inputs.snapshot_inputs(self.directory, self.manifest["inputs"])
        jobs._save(self.manifest_path, self.manifest)
        data.unlink()

    def test_all_inputs_read_back_before_project_exec_with_profile_and_session(self):
        self.set_inputs()

        def verified(profile, session, frozen, item, timeout, on_output):
            self.assertEqual(profile["id"], self.manifest["profile_id"])
            self.assertEqual(session, self.manifest["session"])
            self.assertEqual(self.commands(), ["whoami", "new", "status"])
            self.assertEqual(frozen.read_bytes(), b"example input")
            on_output("COLAB_INPUT_BYTES readback 13\n")
            return {"exit_code": 0, "stdout": json.dumps({**item, "session": session,
                    "upload_parts": 1, "readback_requests": 1})}

        with mock.patch.object(worker.colab_transport, "stage_input", side_effect=verified) as upload:
            self.assertEqual(self.run_worker()["phase"], "complete")
        self.assertEqual(upload.call_count, 2)
        receipt = jobs._read(self.directory / "input-receipts.json")
        self.assertEqual(receipt["session"], self.manifest["session"])
        self.assertEqual([row["verified"] for row in receipt["files"]], [True, True])
        self.assertEqual(self.commands(), ["whoami", "new", "status", "exec", "download", "stop"])

    def test_wrong_remote_digest_fails_before_project_and_releases_owned_runtime(self):
        self.set_inputs()
        row = self.manifest["inputs"][0]
        wrong = {**row, "session": self.manifest["session"], "sha256": "f" * 64,
                 "readback_requests": 1, "upload_parts": 1}
        with mock.patch.object(worker.colab_transport, "stage_input",
                               return_value={"exit_code": 0, "stdout": json.dumps(wrong)}):
            result = self.run_worker()
        self.assertEqual(result["phase"], "error")
        self.assertTrue(result["cleanup_confirmed"])
        self.assertFalse(jobs._read(self.directory / "input-receipts.json")["files"][0]["verified"])
        self.assertEqual(self.commands(), ["whoami", "new", "status", "stop"])

    def test_changed_durable_input_prevents_allocation(self):
        self.set_inputs()
        (self.directory / "inputs" / "1").write_bytes(b"wrong")
        self.assertEqual(self.run_worker()["phase"], "error")
        self.assertEqual(self.commands(), ["whoami"])

    def test_keyword_is_sticky_and_terminal_archive_precedes_review(self):
        self.manifest["log_keywords"] = ["Bridge READY", "absent"]
        jobs._save(self.manifest_path, self.manifest)
        self.output_chunks = ["before\nbridge ", "ready\nBRIDGE READY again\n", self.terminal()]
        state = self.run_worker()
        self.assertTrue(state["review_pending"])
        self.assertEqual(state["log_keyword_hits"], {"hit_1": True})
        self.assertTrue(Path(state["review_progress_file"]).is_file())
        run = self.manifest["run_id"]
        row = jobs.review(run, "status", {})
        self.assertEqual(row["outcome"], "success")
        self.assertTrue(row["cleanupConfirmed"])
        self.assertEqual(row["auditState"], "pending")
        self.assertIn("execution-receipt.json", row["evidenceFiles"])
        event_id = "a" * 64
        watch = {"thread_id": self.manifest["thread_id"], "state": {"events": {
            event_id: {"reason": "rule_complete", "status": "accepted"}}}}
        with mock.patch("stage_watch.status", return_value=watch):
            args = {"event_id": event_id, "assigned_to": "independent auditor"}
            self.assertTrue(jobs.review(run, "claim", args)["claimed"])
            self.assertFalse(jobs.review(run, "claim", args)["claimed"])
        accepted = jobs.review(run, "record", {"decision": "accepted", "reviewer": "auditor",
                                               "summary": "checked", "acceptance": "passed"})
        self.assertEqual(accepted["auditState"], "completed")

    def test_failed_run_cannot_be_accepted(self):
        self.exec_exit = 1
        self.output_chunks = [self.terminal("error", 1)]
        self.assertEqual(self.run_worker()["phase"], "error")
        run = self.manifest["run_id"]
        with self.assertRaisesRegex(ValueError, "cannot close"):
            jobs.review(run, "record", {"decision": "accepted", "reviewer": "auditor",
                                         "summary": "checked", "acceptance": "passed"})

    def test_changes_requested_are_verified_by_a_linked_independent_acceptance(self):
        from experiment_run_review import archive_colab, review_workflow

        self.exec_exit = 1
        self.output_chunks = [self.terminal("error", 1)]
        self.run_worker()
        run = self.manifest["run_id"]
        review = {"reviewer": "auditor", "summary": "checked", "acceptance": "passes after fix"}
        jobs.review(run, "record", {**review, "decision": "needs_changes"})
        nodes = {"nodes": {"verification": {"status": "planned"}}}
        with mock.patch.object(jobs.experiment_tree, "_current", return_value=nodes):
            bound = jobs.review(run, "bind", {"next_declaration": "verification"})
        self.assertEqual(bound["followup"]["state"], "ready_for_verification")
        child = {**self.manifest, "run_id": "run-two", "session": "ka-next", "declares": "verification"}
        archive_colab(self.directory, child, {"phase": "complete", "cleanup_confirmed": True})
        self.assertEqual(jobs.review(run, "status", {})["followup"]["state"], "verification_submitted")
        review_workflow(self.manifest["competition"], "colab/ka-next", "record", {**review, "decision": "accepted"})
        self.assertEqual(jobs.review(run, "status", {})["followup"]["state"], "verified")

    def test_unterminated_final_marker_is_flushed(self):
        self.output_chunks = [self.terminal().rstrip("\n")]
        self.assertEqual(self.run_worker()["phase"], "complete")

    def test_project_stdout_cannot_supply_a_missing_or_wrong_token(self):
        self.output_chunks = [self.terminal(event_nonce=None), self.terminal(event_nonce="foreign")]
        self.assertEqual(self.run_worker()["phase"], "error")
        self.assertFalse(self.claim().exists())

    def test_duplicate_terminal_is_error_even_if_both_claim_success(self):
        self.output_chunks = [self.terminal(), self.terminal()]
        state = self.run_worker()
        self.assertEqual(state["phase"], "error")
        self.assertTrue(jobs._read(self.directory / "execution-receipt.json")["terminal_invalid"])

    def test_contradictory_terminal_is_error(self):
        self.output_chunks = [self.terminal(code=1)]
        self.assertEqual(self.run_worker()["phase"], "error")

    def test_cli_error_cannot_be_overridden_by_success_marker(self):
        self.exec_exit = 124
        self.assertEqual(self.run_worker()["phase"], "error")

    def test_remote_timeout_is_retained_without_retry(self):
        self.output_chunks = [self.terminal("timeout", -9)]
        self.assertEqual(self.run_worker()["phase"], "timeout")
        self.assertEqual(self.commands().count("exec"), 1)

    def test_whoami_mismatch_never_allocates_and_releases_owned_claim(self):
        self.identity_stdout = "Email: someone@example.com\n"
        self.assertEqual(self.run_worker()["phase"], "error")
        self.assertEqual(self.commands(), ["whoami"])
        self.assertFalse(self.claim().exists())

    def test_duplicate_whoami_email_is_not_an_identity_proof(self):
        self.identity_stdout += "Email: alice@example.com\n"
        self.assertEqual(self.run_worker()["phase"], "error")
        self.assertNotIn("new", self.commands())

    def test_profile_configuration_change_never_calls_transport(self):
        with accounts._transaction() as data:
            data["accounts"]["test"]["executable"] = "/usr/local/bin/colab"
        self.assertEqual(self.run_worker()["phase"], "error")
        self.assertEqual(self.commands(), [])

    def test_frozen_script_change_prevents_allocation(self):
        Path(self.manifest["frozen_script"]).write_bytes(b"changed")
        self.assertEqual(self.run_worker()["phase"], "error")
        self.assertNotIn("new", self.commands())

    def test_foreign_claim_is_preserved_and_no_transport_is_called(self):
        claim = jobs._read(self.claim())
        claim["claim_token"] = "foreign"
        jobs._save(self.claim(), claim)
        self.assertEqual(self.run_worker()["phase"], "cleanup_unknown")
        self.assertTrue(self.claim().exists())
        self.assertEqual(self.commands(), [])

    def test_allocation_nonzero_keeps_claim_without_stopping_an_unidentified_vm(self):
        self.new_exit = 124
        self.assertEqual(self.run_worker()["phase"], "allocation_unknown")
        self.assertEqual(self.commands(), ["whoami", "new", "whoami", "inspect-assignment"])
        self.assertTrue(self.claim().exists())
        self.assertFalse(jobs._read(self.directory / "status.json")["retry_allowed"])
        self.assertEqual(resource_pool.status(active_only=True)["claims"][0]["state"], "unknown")

    def test_allocation_exception_is_terminal_unknown_not_stuck_cleaning(self):
        self.new_exception = OSError("offline transport interruption")
        self.assertEqual(self.run_worker()["phase"], "allocation_unknown")
        self.assertTrue(self.claim().exists())
        self.assertEqual(self.commands()[-1], "inspect-assignment")

    def test_two_explicit_zero_provider_reads_release_only_failed_capacity(self):
        self.new_exit = 124
        self.observation = {"status": "empty", "server_count": 0, "usage_assignments": 0, "usage_rate_hourly": 0.0}
        state = self.run_worker()
        self.assertEqual((state["phase"], state["current_occupancy"], state["capacity_released"]),
                         ("allocation_unknown", "empty", True))
        self.assertFalse(self.claim().exists())
        self.assertTrue(Path(self.manifest["declaration_claim"]).is_file())
        self.assertEqual(resource_pool.status()["claims"][0]["state"], "failed")
        self.assertEqual(jobs._read(self.directory / "allocation-receipt.json")["exit_code"], 124)
        self.assertFalse(jobs._read(self.directory / "cleanup.json")["official_stop_confirmed"])
        self.assertNotIn("stop", self.commands())

    def test_exact_allocation_is_rebound_before_single_execution(self):
        self.new_exit = 124
        self.observation = {"status": "owned", "server_count": 2, "endpoint_sha256": "a" * 64}
        self.assertEqual(self.run_worker()["phase"], "complete")
        self.assertEqual(self.commands(), ["whoami", "new", "whoami", "inspect-assignment", "status", "exec", "download", "stop"])
        self.assertEqual(self.calls[1][2]["allocation_id"], self.calls[3][2]["allocation_id"])
        self.assertEqual(jobs._read(self.directory / "allocation-receipt.json")["exit_code"], 124)
        before = self.commands()
        self.run_worker()
        self.assertEqual(self.commands(), before)

    def test_wrong_notebook_cannot_release_or_adopt_a_vm(self):
        self.new_exit = 124
        self.observation = {"status": "owned", "server_count": 1, "endpoint_sha256": "b" * 64, "notebook_id": "f" * 32}
        self.assertEqual(self.run_worker()["phase"], "allocation_unknown")
        self.assertTrue(self.claim().exists())
        self.assertNotIn("stop", self.commands())

    def test_incomplete_empty_evidence_keeps_claim(self):
        self.new_exit = 124
        self.observation = {"status": "empty", "server_count": 0, "usage_assignments": 0}
        self.assertFalse(self.run_worker()["capacity_released"])
        self.assertTrue(self.claim().exists())

    def test_wrong_hardware_prevents_project_exec_and_still_cleans(self):
        self.hardware_stdout = "Hardware: T4\n"
        self.assertEqual(self.run_worker()["phase"], "error")
        self.assertNotIn("exec", self.commands())
        self.assertEqual(self.commands()[-1], "stop")
        self.assertFalse(self.claim().exists())

    def test_cleanup_failure_retains_claim_even_for_successful_project(self):
        self.stop_exit = 1
        self.assertEqual(self.run_worker()["phase"], "cleanup_unknown")
        self.assertTrue(self.claim().exists())
        self.assertEqual(resource_pool.status(active_only=True)["claims"][0]["state"], "unknown")

    def test_stop_not_found_with_exit_zero_is_unknown_not_provider_proof(self):
        self.stop_stdout = "[colab] Session 'missing' not found.\n"
        self.assertEqual(self.run_worker()["phase"], "cleanup_unknown")
        self.assertTrue(self.claim().exists())
        receipt = jobs._read(self.directory / "cleanup.json")
        self.assertEqual(receipt["stdout"], self.stop_stdout)
        self.assertFalse(receipt["official_stop_confirmed"])

    def test_exit_zero_without_positive_stop_marker_keeps_claim(self):
        self.stop_stdout = ""
        self.assertEqual(self.run_worker()["phase"], "cleanup_unknown")
        self.assertTrue(self.claim().exists())

    def test_contradictory_or_duplicate_stop_marker_is_not_confirmation(self):
        for text in ("[colab] Session terminated.\n[colab] Session terminated.\n",
                     "[colab] Session terminated.\n[colab] Session 'x' not found.\n"):
            self.assertFalse(worker._confirmed_stop({"exit_code": 0, "stdout": text, "stderr": ""}))

    def test_completed_declaration_cannot_run_again_while_still_pending(self):
        self.assertEqual(self.run_worker()["phase"], "complete")
        with self.assertRaises(ValueError):
            fixtures.JobsTests.launch(self, run_id="run-two", declares="e1")
        self.assertEqual(self.commands().count("exec"), 1)

    def test_missing_requested_artifact_fails_delivery_without_project_retry(self):
        self.download_exit = 1
        self.assertEqual(self.run_worker()["phase"], "error")
        self.assertEqual(self.commands().count("exec"), 1)

    def test_partial_download_receipts_survive_a_later_exception(self):
        self.manifest["artifacts"] = ["/content/first.txt", "/content/last.txt"]
        jobs._save(self.manifest_path, self.manifest)
        names = []

        def download(account, argv, **kwargs):
            if argv[0] == "download":
                names.append(argv[-2])
                if argv[-2] == "/content/first.txt":
                    retained = jobs._read(self.directory / "artifact-receipts.json")
                    self.assertEqual(len(retained["files"]), 1)
                    self.assertEqual(retained["files"][0]["exit_code"], 0)
                    raise TimeoutError("private transport diagnostic")
                Path(argv[-1]).write_bytes(b"artifact")
            return self.transport(account, argv, **kwargs)

        worker.colab_transport.run_colab.side_effect = download
        self.assertEqual(self.run_worker()["phase"], "error")
        run = self.manifest["run_id"]
        diagnosis = jobs.review(run, "status", {})["diagnostics"]
        self.assertEqual(diagnosis, jobs.status(run)["diagnostics"])
        self.assertEqual(diagnosis["failure_stages"], ["collection"])
        self.assertEqual(diagnosis["execution"]["remote_exit_code"], 0)
        collection = diagnosis["collection"]
        self.assertEqual((collection["expected"], collection["attempted"], collection["cli_succeeded"]), (3, 3, 2))
        self.assertEqual(names, [r["remote"] for r in collection["files"]])
        self.assertEqual([r["exit_code"] for r in collection["files"]], [0, None, 0])
        self.assertEqual(collection["files"][1]["failure_type"], "TimeoutError")
        self.assertTrue(Path(collection["files"][2]["local"]).is_file())
        self.assertNotIn("private transport diagnostic", json.dumps(diagnosis))
        self.assertEqual(self.commands().count("exec"), 1)

    def test_execution_failure_is_distinct_from_cli_success_and_download(self):
        self.output_chunks = [self.terminal("error", 19)]
        state = self.run_worker()
        index = Path(state["review_progress_file"])
        before = index.read_bytes()
        result = jobs.review(self.manifest["run_id"], "status", {})["diagnostics"]
        self.assertEqual(result["failure_stages"], ["execution"])
        self.assertEqual(result["execution"]["cli_exit_code"], 0)
        self.assertEqual(result["execution"]["remote_exit_code"], 19)
        self.assertFalse(result["execution"]["timed_out"])
        self.assertEqual(result["collection"]["cli_succeeded"], 1)
        self.assertTrue(result["cleanup"]["official_stop_confirmed"])
        self.assertTrue(Path(result["execution_log"]).is_file())
        self.assertEqual(index.read_bytes(), before)
        receipt = self.directory / "execution-receipt.json"
        row = jobs._read(receipt)
        row["remote_terminal"][0]["exit_code"] = 71
        jobs._save(receipt, row)
        changed = jobs.review(self.manifest["run_id"], "status", {})["diagnostics"]
        self.assertNotIn("execution", changed)
        self.assertEqual(changed["unreadable_receipts"], [receipt.name])
        self.assertEqual(index.read_bytes(), before)

    def test_execution_transport_exception_retains_earlier_remote_terminal(self):
        def disconnect(account, argv, **kwargs):
            if argv[0] == "exec":
                kwargs["on_output"](self.terminal("error", 3))
                raise ConnectionError("private transport diagnostic")
            return self.transport(account, argv, **kwargs)

        worker.colab_transport.run_colab.side_effect = disconnect
        self.assertEqual(self.run_worker()["phase"], "error")
        result = jobs.review(self.manifest["run_id"], "status", {})["diagnostics"]
        self.assertEqual(result["failure_stages"], ["execution"])
        self.assertIsNone(result["execution"]["cli_exit_code"])
        self.assertEqual(result["execution"]["remote_exit_code"], 3)
        self.assertEqual(result["execution"]["failure_type"], "ConnectionError")
        self.assertNotIn("collection", result)
        self.assertNotIn("private transport diagnostic", json.dumps(result))

    def test_review_of_empty_allocation_distinguishes_capacity_from_an_actual_stop(self):
        self.new_exit = 124
        self.observation = {"status":"empty", "server_count":0, "usage_assignments":0, "usage_rate_hourly":0}
        self.assertEqual(self.run_worker()["phase"], "allocation_unknown")
        archived = jobs.review(self.manifest["run_id"], "status", {})
        result = archived["diagnostics"]
        self.assertEqual(result["failure_stages"], ["allocation"])
        self.assertIn("allocation-intent.json", archived["evidenceFiles"])
        self.assertIn("allocation-observation.json", archived["evidenceFiles"])
        self.assertEqual(result["allocation"]["exit_code"], 124)
        self.assertTrue(result["allocation"]["capacity_released"])
        self.assertEqual(result["allocation"]["observation"], "empty")
        self.assertFalse(result["cleanup"]["stop_attempted"])
        self.assertIsNone(result["cleanup"]["exit_code"])
        self.assertFalse(result["cleanup"]["official_stop_confirmed"])
        self.assertTrue(result["cleanup"]["allocation_still_unknown"])
        self.assertNotIn("execution", result)
        self.assertNotIn("collection", result)

    def test_review_of_reconciled_owned_allocation_retains_initial_return_code(self):
        self.new_exit = 124
        self.observation = {"status":"owned", "server_count":1, "endpoint_sha256":"a"*64}
        self.assertEqual(self.run_worker()["phase"], "complete")
        result = jobs.review(self.manifest["run_id"], "status", {})["diagnostics"]
        self.assertEqual(result["failure_stages"], [])
        self.assertEqual(result["allocation"]["exit_code"], 124)
        self.assertEqual(result["allocation"]["observation"], "owned")
        self.assertEqual(result["execution"]["remote_exit_code"], 0)

    def test_each_cli_call_obeys_its_bounded_timeout(self):
        self.run_worker()
        for _account, argv, kwargs in self.calls:
            self.assertGreaterEqual(kwargs["timeout_seconds"], 1)
            self.assertLessEqual(kwargs["timeout_seconds"], worker.colab_allocation.CREATE_SECONDS if argv[0] == "new" else 110)

    def test_remote_program_is_serialized_and_includes_owned_cloud_watchdog(self):
        text = worker.remote_program(self.manifest, b"raise Exception('NEVER_RUN')")
        self.assertIn("start_new_session=True", text)
        self.assertIn("current==original and os.getpgid(pid)==pid", text)
        self.assertIn("CONFIG['event_nonce']", text)
        self.assertNotIn("raise Exception('NEVER_RUN')", text)

    def test_actual_transport_redactor_preserves_progress_nonce(self):
        chunks = []
        redactor = worker.colab_transport._LineRedactor(chunks.append)
        marker = self.terminal()
        redactor.feed(marker[:17].encode())
        redactor.feed(marker[17:].encode(), final=True)
        self.output_chunks = chunks
        self.assertEqual(self.run_worker()["phase"], "complete")


if __name__ == "__main__":
    unittest.main()

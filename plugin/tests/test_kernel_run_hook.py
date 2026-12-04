"""Test accepted receipt, background result and review wiring offline."""

from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))

import experiment_run_review
import kaggle_server
import kernel_run_hook as hook
import stage_watch


class RunHookTests(unittest.TestCase):
    submission = {"submissionStatus": "submitted", "canonicalRef": "owner/demo", "version": 52}

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for module in (hook, experiment_run_review):
            root = patch.object(module, "_root", return_value=Path(directory.name))
            root.start()
            self.addCleanup(root.stop)

    def test_accepted_receipt_starts_one_observer_and_one_review_route(self):
        with patch.object(hook.subprocess, "Popen", return_value=Mock(pid=123)) as spawn:
            with patch.object(stage_watch, "prepare", return_value={"config_sha256": "hash"}) as prepare:
                with patch.object(stage_watch, "start", return_value={"started": True}) as watch:
                    result = hook.register("tree", "experiment", "account", self.submission,
                                           3600, True, "current-chat")
                    again = hook.register("tree", "experiment", "account", self.submission,
                                          3600, True, "current-chat")
        spawn.assert_called_once()
        watch.assert_called_once()
        config = prepare.call_args.args[1]
        self.assertEqual(config["identity"]["equals"], "owner/demo/52")
        self.assertEqual(config["purpose"], "independent_run_review")
        self.assertEqual({row["equals"] for row in config["rules"]},
                         {"success", "failure", "interrupted", "unverified"})
        self.assertEqual(result["pid"], 123)
        self.assertEqual(again["phase"], "already_registered")
        self.assertEqual(hook.evidence("tree")[0]["declaration"], "experiment")
        with self.assertRaises(ValueError):
            hook.register("tree", "another", "account", self.submission, 3600, True)

    def test_existing_observer_reuses_receipt_and_records_its_outcome(self):
        with patch.object(hook.subprocess, "Popen") as spawn:
            result = hook.register("tree", "experiment", "account", self.submission, 3600, False)
        spawn.assert_not_called()
        progress = Path(result["progressPath"])
        logs = progress.with_name("external.log")
        logs.write_text('{"stage":"test","returncode":1}\n', encoding="utf-8")
        hook.record_external(progress, "owner/demo/52", "account", "complete", logs)
        evidence = hook.evidence("tree")[0]
        self.assertEqual(evidence["outcome"], "failure")
        self.assertEqual(evidence["failedStages"], {"test": 1})

    def test_worker_records_terminal_log_metrics_and_interruption(self):
        with patch.object(hook.subprocess, "Popen", return_value=Mock(pid=123)):
            result = hook.register("tree", "experiment", "account", self.submission, 3600, True)
        progress = Path(result["progressPath"])
        live = Mock()
        live.read.return_value = ('{"stage":"test","returncode":0}\n', True)
        log = json.dumps([{"data": 'KAGGLE_RESULT {"metrics":{"loss":0.42}}\n'}])
        responses = [(0, 'owner/demo/52 has status "KernelWorkerStatus.CANCEL_ACKNOWLEDGED"', ""),
                     (0, log, "")]
        with patch.object(hook, "LogFollow", return_value=live):
            with patch.object(kaggle_server, "run_kaggle", side_effect=responses) as cli:
                hook.observe(progress.parent)
        live.close.assert_called_once()
        self.assertEqual(cli.call_args.args, (["kernels", "logs", "owner/demo/52"], "account"))
        evidence = hook.evidence("tree")[0]
        self.assertEqual(evidence["outcome"], "interrupted")
        self.assertEqual(evidence["reportedMetrics"], {"loss": 0.42})
        self.assertEqual(evidence["review"], "pending")

    def test_recovery_checks_exact_version_and_persists_failure(self):
        result = hook.register("tree", "experiment", "account", self.submission, 3600, False)
        progress = Path(result["progressPath"])
        with patch.object(kaggle_server, "run_kaggle", side_effect=[
            (0, 'owner/demo/52 has status "KernelWorkerStatus.ERROR"', ""),
            (0, '{"stage":"tests","returncode":1}\n', ""),
        ]) as cli:
            with self.assertRaises(ValueError):
                hook.recover_terminal(progress, "owner/demo/53")
            self.assertEqual(hook.recover_terminal(progress, "owner/demo/52")["outcome"], "failure")
            hook.recover_terminal(progress, "owner/demo/52")
        self.assertEqual(cli.call_count, 2)
        self.assertEqual(cli.call_args_list[0].args, (["kernels", "status", "owner/demo/52"], "account"))
        self.assertEqual(hook._read(progress)["failedStages"], {"tests": 1})

    def test_unaccepted_or_unversioned_push_never_attaches(self):
        with patch.object(hook.subprocess, "Popen") as spawn:
            for submission in (dict(self.submission, version=None),
                               dict(self.submission, submissionStatus="unknown")):
                with self.assertRaises(ValueError):
                    hook.register("tree", "experiment", "account", submission, 3600, True)
        spawn.assert_not_called()
        self.assertEqual(hook.evidence("tree"), [])

    def test_review_reuses_the_current_chat_dispatcher(self):
        config = {"purpose": "independent_run_review", "watch_id": "review-52",
                  "progress_file": "progress.json", "thread_id": "current-chat",
                  "authorization_receipt": "authorization.json", "authorization_sha256": "hash"}
        with patch("codex_chat_event.dispatch_event", return_value={"status": "accepted"}) as send:
            stage_watch._dispatch(Path("review-directory"), config, "event-52", "error")
        self.assertEqual(send.call_args.kwargs["thread_id"], "current-chat")
        self.assertIn("independent RSI run review", send.call_args.kwargs["prompt"])

    def test_review_binds_verification_and_only_a_successful_review_closes_it(self):
        def finish(submission, declaration, status):
            result = hook.register("tree", declaration, "account", submission, 3600, False)
            progress = Path(result["progressPath"])
            hook.record_external(progress, "owner/demo/" + str(submission["version"]),
                                 "account", status, progress.with_name("missing.log"))

        def review(version, decision):
            return hook.review_workflow("tree", "owner/demo/" + str(version), "record", {
                "reviewer": "independent", "summary": "Checked evidence", "acceptance": "All tests pass",
                "decision": decision,
            })

        finish(self.submission, "experiment", "error")
        with patch.object(hook.experiment_tree, "tree_lock", side_effect=lambda _: nullcontext()):
            with self.assertRaisesRegex(ValueError, "cannot close"):
                review(52, "accepted")
            review(52, "needs_changes")
            tree = {"tree": {"nodes": {"repair": {"kind": "experiment", "status": "planned"}}}}
            with patch.object(hook.experiment_tree, "load", return_value=tree):
                row = hook.review_workflow("tree", "owner/demo/52", "bind", {"next_declaration": "repair"})
            self.assertEqual(row["followup"]["state"], "ready_for_verification")
            finish(dict(self.submission, version=53), "repair", "complete")
            review(53, "accepted")
        self.assertEqual(hook.review_workflow("tree", "owner/demo/52", "status", {})["followup"]["state"], "verified")


class AutoformatResultTests(unittest.TestCase):
    @staticmethod
    def logs(*, metrics=None, outcome="success", extra=(), verify=True):
        rows = [{"stage": "format-all-files", "returncode": 1}]
        if verify:
            rows.append({"stage": "verify-formatted-all-files", "returncode": 0})
        rows.extend(extra)
        rows.append({"stage": "whole-project-tests", "returncode": 0})
        body = "\n".join(json.dumps(row) for row in rows) + "\n"
        actual = {"pytest_passed": 12, "pytest_failed": 0, "pytest_errors": 0,
                  "pytest_skipped": 0, "pytest_stages": 1}
        if metrics is not None:
            actual = metrics
        return body + "KAGGLE_RESULT " + json.dumps({"outcome": outcome, "metrics": actual}) + "\n"

    def test_rechecked_autoformat_retains_failure_history_and_requires_project_results(self):
        summary = hook.summarize(self.logs())
        self.assertEqual(hook._outcome("complete", summary), "success")
        self.assertEqual(summary["failedStages"], {"format-all-files": 1})
        self.assertEqual(summary["nonzeroStageEvents"], [{"stage": "format-all-files", "returncode": 1}])
        self.assertEqual(summary["completionEvidence"]["kind"], "autoformat-rechecked/v1")
        for status in ("error", "cancelled", "cancel_acknowledged", "unknown"):
            with self.subTest(status=status):
                self.assertNotEqual(hook._outcome(status, summary), "success")

    def test_real_failures_missing_verification_and_empty_results_cannot_be_overridden(self):
        negatives = {
            "missing-verify": self.logs(verify=False),
            "verify-failed": self.logs(extra=({"stage": "verify-formatted-all-files", "returncode": 1},)),
            "GPU-missing-plugin": self.logs(extra=({"stage": "device-pytest-import-plugin", "returncode": 1},)),
            "Bridge-resolver": self.logs(extra=({"stage": "Bridge-dependency-resolver", "returncode": 1},)),
            "real-pytest-failure": self.logs(extra=({"stage": "whole-project-tests", "returncode": 1},)),
            "final-failure": self.logs(outcome="failure"),
            "no-marker": self.logs().replace("KAGGLE_RESULT ", ""),
            "malformed-final-marker": self.logs() + "KAGGLE_RESULT broken\n",
            "late-stage": self.logs() + '{"stage":"cleanup","returncode":0}\n',
            "no-tests": self.logs(metrics={"pytest_passed": 0, "pytest_failed": 0, "pytest_errors": 0, "pytest_skipped": 0, "pytest_stages": 0}),
            "missing-counts": self.logs(metrics={"pytest_passed": 12}),
            "float-count": self.logs(metrics={"pytest_passed": 12.0, "pytest_failed": 0, "pytest_errors": 0, "pytest_skipped": 0, "pytest_stages": 1}),
            "skipped-cases": self.logs(metrics={"pytest_passed": 12, "pytest_failed": 0, "pytest_errors": 0, "pytest_skipped": 1, "pytest_stages": 1}),
            "errored-cases": self.logs(metrics={"pytest_passed": 12, "pytest_failed": 0, "pytest_errors": 1, "pytest_skipped": 0, "pytest_stages": 1}),
        }
        for name, text in negatives.items():
            with self.subTest(name=name):
                summary = hook.summarize(text)
                self.assertEqual(hook._outcome("complete", summary), "failure")
                self.assertIsNone(summary["completionEvidence"])

    def test_verification_must_follow_format_and_truncated_evidence_cannot_recover(self):
        text = self.logs()
        lines = text.splitlines()
        lines[0], lines[1] = lines[1], lines[0]
        self.assertEqual(hook._outcome("complete", hook.summarize("\n".join(lines))), "failure")
        overflow = [{"stage": "stage-" + str(i), "returncode": 0} for i in range(513)]
        self.assertEqual(hook._outcome("complete", hook.summarize(self.logs(extra=overflow))), "failure")
        overflow[-1]["returncode"] = 1
        self.assertEqual(hook._outcome("complete", hook.summarize(self.logs(extra=overflow))), "failure")

    def test_terminal_reconciliation_is_offline_version_bound_and_preserves_exact_old_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            progress, receipt, log = (root / name for name in ("progress.json", "receipt.json", "kernel.log"))
            previous = {"ref": "owner/demo/52", "phase": "terminal", "cloudStatus": "complete",
                        "outcome": "failure", "failedStages": {"format-all-files": 1}}
            original = (json.dumps(previous, indent=3) + "\n").encode()
            progress.write_bytes(original)
            receipt.write_text(json.dumps({"ref": "owner/demo/52", "account": "account"}), encoding="utf-8")
            log.write_text(self.logs(), encoding="utf-8")
            immutable = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (receipt, log)}
            with patch.object(kaggle_server, "run_kaggle", side_effect=AssertionError("No provider query")) as cli:
                with self.assertRaises(ValueError):
                    hook.recover_terminal(progress, "owner/demo/53")
                result = hook.recover_terminal(progress, "owner/demo/52")
                current = progress.read_bytes()
                self.assertEqual(hook.recover_terminal(progress, "owner/demo/52"), result)
                self.assertEqual(progress.read_bytes(), current)
            cli.assert_not_called()
            self.assertEqual(result["outcome"], "success")
            self.assertEqual(result["failedStages"], previous["failedStages"])
            reconciliation = result["reconciledProjection"]
            self.assertEqual(Path(reconciliation["previousProjectionPath"]).read_bytes(), original)
            self.assertEqual(reconciliation["previousProjectionSha256"], hashlib.sha256(original).hexdigest())
            self.assertEqual(immutable, {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (receipt, log)})
            self.assertFalse((root / "review-decision.json").exists())

    def test_terminal_real_cloud_error_or_project_failure_is_not_reclassified(self):
        for status, text in (("error", self.logs()), ("complete", self.logs(extra=({"stage": "pytest", "returncode": 1},)))):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                original = {"ref": "owner/demo/52", "phase": "terminal", "cloudStatus": status, "outcome": "failure"}
                (root / "progress.json").write_text(json.dumps(original), encoding="utf-8")
                (root / "receipt.json").write_text(json.dumps({"ref": "owner/demo/52", "account": "account"}), encoding="utf-8")
                (root / "kernel.log").write_text(text, encoding="utf-8")
                with patch.object(kaggle_server, "run_kaggle", side_effect=AssertionError("No provider query")):
                    self.assertEqual(hook.recover_terminal(root / "progress.json", "owner/demo/52"), original)
                self.assertFalse((root / "projection-history").exists())

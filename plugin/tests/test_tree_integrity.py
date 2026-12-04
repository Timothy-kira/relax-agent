"""Offline ownership and lifecycle checks without modifying real experiment histories."""

from copy import deepcopy
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))

import experiment_tree
import task_checklist
import tree_integrity


class TreeIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.home = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"KAGGLE_AGENT_HOME": self.home}))
        self.tree = experiment_tree.empty_tree()
        self.tree["competition"] = "relax-contributor-task13"
        self.tree["competitionKeys"] = [self.tree["competition"]]
        self.declaration = {
            "id": "task13-check", "kind": "experiment", "status": "planned",
            "parent": None, "operator": "debug", "family": "configuration",
            "change": "Check declared configuration fields",
            "hypothesis": "Configured fields preserve their values",
            "reason": "Establish the public entrypoint contract",
            "expectOmitted": "A finite engineering correctness check",
        }
        self.tree["tree"]["nodes"][self.declaration["id"]] = self.declaration

    def test_numbered_task_guard_and_generic_tasks(self):
        for tree, node in [
            ({"competition": "relax-task14"}, {"id": "task13-check"}),
            ({"competition": "relax-task14"}, {"recipe": {"taskChecklist": "task-13@1"}}),
            ({"competition": "generic"}, {"id": "task13-check", "recipe": {"taskChecklist": "task-14@1"}}),
        ]:
            self.assertIn("Task ownership mismatch", tree_integrity.scope_error(tree, node))
        for tree, node in [
            ({"competition": "relax-task13"}, {"id": "task13-check"}),
            ({"competition": "generic"}, {"id": "task13-check"}),
            ({"competition": "relax-task13"}, {"recipe": {"taskChecklist": "task-a@1"}}),
            ({"competition": "task-013"}, {"id": "task13-check"}),
        ]:
            self.assertEqual(tree_integrity.scope_error(tree, node), "")

    def test_wrong_checklist_save_leaves_no_files(self):
        checklist = {"title": "Task requirements",
                     "sources": [{"id": "official", "locator": "spec.md"}],
                     "items": [{"id": "default", "requirement": "Initialize defaults", "source": "official"}]}
        with self.assertRaisesRegex(ValueError, "Task ownership mismatch"):
            task_checklist.save("relax-task14", "task-13", 0, checklist)
        self.assertFalse(list(Path(self.home).rglob("*.json")))

    def test_record_refuses_wrong_task_without_rewriting_history(self):
        self.tree["competition"] = "relax-task14"
        self.tree["competitionKeys"] = ["relax-task14"]
        self.tree["tree"]["nodes"] = {}
        experiment_tree.save("relax-task14", self.tree)
        before = Path(experiment_tree.tree_path_resolved("relax-task14")).read_bytes()
        response = experiment_tree.record("relax-task14", self.declaration, 0)
        self.assertEqual(response["code"], "task_scope_mismatch")
        self.assertEqual(before, Path(experiment_tree.tree_path_resolved("relax-task14")).read_bytes())

    def test_launch_guard_catches_legacy_mismatch_and_canonical_alias(self):
        self.tree["competition"] = "relax-task14"
        self.tree["competitionKeys"] = ["relax-task14", "alias"]
        experiment_tree.save("relax-task14", self.tree)
        with self.assertRaisesRegex(ValueError, "Task ownership mismatch"):
            tree_integrity.assert_declaration_scope("alias", self.declaration["id"])
        # Reading history stays possible even when the ownership is inconsistent.
        report = experiment_tree.read("alias")["integrity"]
        self.assertEqual(report["taskScopeMismatches"][0]["node"], self.declaration["id"])

    def test_historical_no_review_is_observed_without_a_review_gap(self):
        run = {"declaration": self.declaration["id"], "ref": "owner/notebook/1",
               "phase": "terminal", "outcome": "success"}
        before = deepcopy(self.tree)
        report = tree_integrity.summarize(self.tree, [run])
        self.assertEqual(report["declarationStates"], {"terminal_unsettled": 1})
        self.assertEqual([row["kind"] for row in report["gaps"]], ["terminal_unsettled"])
        self.assertEqual(report["runs"][0]["reviewState"], "not_recorded_or_not_configured")
        self.assertEqual(self.tree, before)
        self.assertNotIn("verdict", self.tree["tree"]["nodes"][self.declaration["id"]])

    def test_explicit_review_watch_exposes_missing_review(self):
        run = {"declaration": self.declaration["id"], "ref": "owner/notebook/1",
               "phase": "terminal", "outcome": "failure", "reviewWatch": {"started": False}}
        report = tree_integrity.summarize(self.tree, [run])
        self.assertEqual({row["kind"] for row in report["gaps"]},
                         {"terminal_unsettled", "configured_review_pending"})
        self.assertEqual(report["runs"][0]["outcome"], "failure")

    def test_review_decision_does_not_implicitly_settle(self):
        run = {"declaration": self.declaration["id"], "ref": "owner/notebook/1",
               "phase": "terminal", "outcome": "success", "reviewDecision": {"decision": "accepted"}}
        report = tree_integrity.summarize(self.tree, [run])
        self.assertEqual(report["declarationStates"], {"terminal_unsettled": 1})
        self.assertEqual(report["runs"][0]["reviewState"], "recorded")

    def test_research_child_never_settles_but_experiment_result_does(self):
        nodes = self.tree["tree"]["nodes"]
        nodes["observation"] = {"kind": "research", "parent": self.declaration["id"]}
        self.assertEqual(tree_integrity.summarize(self.tree, [])["declarationStates"], {"no_execution_receipt": 1})
        self.assertEqual(len(experiment_tree.pending_declarations(self.tree)), 1)
        nodes["result"] = {"kind": "experiment", "parent": self.declaration["id"], "verdict": "inconclusive"}
        report = tree_integrity.summarize(self.tree, [])
        self.assertEqual(report["declarationStates"], {"settled": 1})
        self.assertEqual(report["gaps"], [])
        self.assertEqual(experiment_tree.pending_declarations(self.tree), [])

    def test_unlaunched_declarations_are_not_called_running(self):
        report = tree_integrity.summarize(self.tree, [])
        self.assertEqual(report["declarationStates"], {"no_execution_receipt": 1})
        self.assertEqual(report["gaps"], [])

    def test_read_and_status_expose_report_without_persisting_it(self):
        experiment_tree.save(self.tree["competition"], self.tree)
        self.assertIn("integrity", experiment_tree.read(self.tree["competition"]))
        self.assertIn("integrity", experiment_tree.status(self.tree["competition"]))
        loaded = experiment_tree.read(self.tree["competition"])
        experiment_tree.save(self.tree["competition"], loaded)
        raw = json.loads(Path(experiment_tree.tree_path_resolved(self.tree["competition"])).read_text(encoding="utf-8"))
        self.assertNotIn("integrity", raw)

    def test_plan_still_lists_a_declaration_with_only_a_research_child(self):
        self.tree["tree"]["nodes"]["research"] = {
            "id": "research", "kind": "research", "parent": self.declaration["id"],
            "question": "Why did setup fail?", "targets": ["code"], "verdict": "inconclusive",
            "reason": "Read the recorded setup error", "opens": "Repair the missing environment input",
        }
        experiment_tree.save(self.tree["competition"], self.tree)
        rendered = experiment_tree.plan_prompt(self.tree["competition"])
        self.assertIn("UNSETTLED DECLARATIONS", rendered)
        self.assertIn("task13-check: Check declared configuration fields", rendered)
        self.assertNotIn("declared and run", rendered)

    def test_mcp_kaggle_launch_refuses_legacy_mismatch_before_provider_work(self):
        import kaggle_server

        self.tree["competition"] = "relax-task14"
        self.tree["competitionKeys"] = ["relax-task14"]
        experiment_tree.save("relax-task14", self.tree)
        folder = Path(self.home) / "notebook"
        folder.mkdir()
        (folder / "notebook.ipynb").write_text('{"cells":[]}', encoding="utf-8")
        (folder / "kernel-metadata.json").write_text(json.dumps({
            "id": "owner/test", "code_file": "notebook.ipynb", "is_private": True,
            "enable_gpu": False, "enable_tpu": False,
        }), encoding="utf-8")
        with patch.object(kaggle_server, "run_kaggle", side_effect=AssertionError("provider work attempted")):
            response = kaggle_server.safe_tool_call("kaggle_kernel_launch", {
                "folder": str(folder), "competition": "relax-task14", "declares": "task13-check",
            })
        self.assertTrue(response["isError"], response)
        self.assertIn("Task ownership mismatch", response["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()

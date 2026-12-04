"""Real local metadata/permits with isolated provider I/O; intended for cloud CPU."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import itertools
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import network_recovery as nr
import push_recovery as pr
import resource_pool as pool
import stage_watch


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


class NetworkRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = mock.patch.dict(os.environ, {"KAGGLE_AGENT_HOME": str(self.root / "state")})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.folder = self.root / "packet"
        self.folder.mkdir()
        self.ref = "testowner/frozen-cpu"
        self.actor = "same-chat"
        self.metadata = {"id": self.ref, "id_no": 123, "code_file": "notebook.ipynb",
            "language": "python", "kernel_type": "notebook", "is_private": True,
            "enable_gpu": False, "enable_tpu": False, "enable_internet": True}
        self.write(self.folder / "kernel-metadata.json", self.metadata)
        self.write(self.folder / "notebook.ipynb", {"cells": [], "nbformat": 4})
        self.write(self.folder / "protocol.json", {"source": "fixed-tree", "cases": ["real-test"]})
        self.args = {"folder": str(self.folder), "account": "saved-alias", "accelerator": "none",
            "timeout_seconds": 3600, "declares": "frozen-node", "competition": "saved-checklist",
            "thread_id": self.actor, "force": False}
        self.request = self.root / "launch-request.json"
        self.write(self.request, {"name": "kaggle_kernel_launch", "arguments": self.args})
        self.writer = self.root / "writer.json"
        self.write(self.writer, {"pid": 987654, "identity": {"pid": 987654, "start_token": "old", "status": "live"}})
        self.review = self.root / "independent-review.json"
        self.write(self.review, {"verdict": "reviewed_ambiguity", "tests_executed": 0})
        self.old = pool.admit(provider="kaggle", account_id="testowner", notebook_ref=self.ref,
            run_id="old-attempt", accelerator="cpu", thread_id=self.actor)["claim"]
        pool.update(self.old["id"], "submitting", self.actor)
        self.old = pool.update(self.old["id"], "unknown", self.actor)["claim"]
        self.receipt = self.root / "receipt.json"
        self.write(self.receipt, {"ref": self.ref, "kernelId": 123, "beforeVersion": 3,
            "receiptVersion": None, "submissionStatus": "unknown", "retryAllowed": False,
            "guardState": "error", "metadataSha256": digest((self.folder / "kernel-metadata.json").read_bytes()),
            "resourcePoolClaim": self.old})
        self.original = self.receipt.read_bytes()
        self.plan = {"schema": nr.SCHEMA, "mode": "correctness_validation", "formalBenchmark": False,
            "review": {"approved": True, "acknowledgeUnknownSubmission": True,
                "reviewer": "root", "authorizationReference": "explicit user repair request"},
            "ref": self.ref, "account": "saved-alias", "folder": str(self.folder),
            "declaration": "frozen-node", "threadId": self.actor, "timeoutSeconds": 3600,
            "receiptSha256": digest(self.original), "launchRequest": self.pinned(self.request),
            "payloadHashes": {p.name: digest(p.read_bytes()) for p in self.folder.iterdir()},
            "stoppedWriters": [self.pinned(self.writer)], "reviewedEvidence": [self.pinned(self.review)]}
        self.ks = mock.Mock()
        self.ks._push_lock.side_effect = self.lock
        self.ks._push_token.return_value = "nonsecret-test-token"
        self.ks._kernel_metadata.side_effect = lambda *args: {
            "id": 123, "ref": self.ref, "isPrivate": True, "currentVersionNumber": 3}
        self.ks._ownership_rpc.return_value = {"status": "ERROR"}
        self.clock = mock.patch.object(nr.time, "monotonic", side_effect=itertools.count(100, 6))
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.sleep = mock.patch.object(nr.time, "sleep", return_value=None)
        self.sleep.start()
        self.addCleanup(self.sleep.stop)
        self.dead = mock.patch.object(stage_watch, "process_identity", return_value=None)
        self.dead.start()
        self.addCleanup(self.dead.stop)

    @contextmanager
    def lock(self, ref):
        self.assertEqual(ref, self.ref)
        yield str(self.receipt)

    @staticmethod
    def write(path, value):
        path.write_text(json.dumps(value), encoding="utf-8")

    @staticmethod
    def pinned(path):
        return {"path": str(path), "sha256": digest(path.read_bytes())}

    def command(self):
        return ["kernels", "push", "-p", str(self.folder), "--timeout", "3600", "--accelerator", "none"]

    def completed_writer(self):
        entry = self.root / "entry.py"
        entry.write_text("# reviewed synchronous entrypoint", encoding="utf-8")
        callsite = self.root / "caller.py"
        callsite.write_text("# reviewed subprocess.run callsite", encoding="utf-8")
        state = self.root / "terminal-state.json"
        message = "exact-attempt failed; reconcile receipt"
        self.write(state, {"phase": "failed", "error_type": "RuntimeError", "error": message})
        receipt = json.loads(self.receipt.read_bytes())
        receipt["exitCode"] = 1
        self.write(self.receipt, receipt)
        submission = {key: receipt[key] for key in ("inputRef", "kernelId", "submissionStatus", "retryAllowed")
                      if key in receipt}
        submission["receiptPath"] = str(self.receipt)
        log = self.root / "launch.log"
        log.write_text("FAILED (exit 1)\nsubmission: " + json.dumps(submission) + "\n", encoding="utf-8")
        invocation = "python -B entry.py"
        command = ["pwsh.exe", "-Command", invocation]
        item = {"type": "CommandExecution", "id": "host-command-id", "process_id": "83049",
            "source": "unified_exec_startup", "status": "failed", "exit_code": 1,
            "command": command, "cwd": self.root.as_uri(),
            "aggregated_output": "Traceback (most recent call last):\nRuntimeError: " + message + "\n"}
        host = self.root / "host.jsonl"
        raw = (json.dumps({"payload": {"type": "item_completed", "item": item,
            "started_at_ms": 1000, "completed_at_ms": 2000}}) + "\n").encode("utf-8")
        host.write_bytes(raw)
        evidence = {"schema": "kaggle-writer-completed-call/v1", "invocation": invocation,
            "review": {"confirmed": True, "reviewer": "independent-auditor",
                "synchronousCallReviewed": True, "noDetachedWriterReviewed": True},
            "launchRequest": self.pinned(self.request), "entrypoint": self.pinned(entry),
            "callSite": self.pinned(callsite), "terminalState": self.pinned(state),
            "receipt": self.pinned(self.receipt), "launchLog": self.pinned(log), "packetFolder": str(self.folder),
            "hostRecord": {"path": str(host), "line": 1, "sha256": digest(raw),
                "itemId": item["id"], "sessionId": item["process_id"],
                "commandSha256": digest(json.dumps(command, ensure_ascii=False, separators=(",", ":")).encode())}}
        path = self.root / "writer-completion.json"
        self.write(path, evidence)
        return {"kind": "completed_call", **self.pinned(path)}, host, evidence

    def test_actual_completed_call_evidence_does_not_invent_an_os_pid(self):
        row, _, _ = self.completed_writer()
        nr._writers_stopped([row], launch_request=self.plan["launchRequest"])
        self.assertNotIn("pid", row)

    def test_completed_call_rejects_changed_record_running_and_timeout(self):
        for change in ("changed", "running", "timeout"):
            with self.subTest(change=change):
                row, host, evidence = self.completed_writer()
                record = json.loads(host.read_bytes())
                if change == "running":
                    record["payload"]["item"]["status"] = "running"
                elif change == "timeout":
                    record["payload"]["item"]["aggregated_output"] = "subprocess.TimeoutExpired"
                else:
                    record["payload"]["item"]["id"] = "another-command"
                raw = (json.dumps(record) + "\n").encode()
                host.write_bytes(raw)
                if change != "changed":
                    evidence["hostRecord"]["sha256"] = digest(raw)
                    self.write(Path(row["path"]), evidence)
                    row["sha256"] = digest(Path(row["path"]).read_bytes())
                with self.assertRaises(ValueError):
                    nr._writers_stopped([row], launch_request=self.plan["launchRequest"])

    def test_completed_session_identifier_cannot_be_misrepresented_as_a_pid(self):
        row, _, _ = self.completed_writer()
        row["pid"] = 83049
        with self.assertRaisesRegex(ValueError, "not a PID"):
            nr._writers_stopped([row], launch_request=self.plan["launchRequest"])

    def test_real_permit_consumes_once_retains_unknown_and_counts_second_slot(self):
        prepared = pr.prepare(self.ks, self.plan)
        self.assertEqual(prepared["workloadsStarted"], 0)
        self.assertEqual(self.receipt.read_bytes(), self.original)

        audit, metadata, source = pr.consume(self.ks, str(self.receipt), str(self.folder),
            "saved-alias", "nonsecret-test-token", self.command())
        self.assertEqual(metadata, (self.folder / "kernel-metadata.json").read_bytes())
        self.assertEqual(source, (self.folder / "notebook.ipynb").read_bytes())
        self.assertFalse(audit["remoteAtomicGuarantee"])
        self.assertEqual(audit["resourcePoolClaim"]["state"], "reserved")
        view = pool.status(active_only=True)
        self.assertEqual(len(view["claims"]), 2)
        self.assertEqual(next(c for c in view["claims"] if c["id"] == self.old["id"])["state"], "unknown")
        with self.assertRaises(ValueError):
            pr.consume(self.ks, str(self.receipt), str(self.folder), "saved-alias", "nonsecret-test-token", self.command())
        with self.assertRaises(ValueError):
            pr.prepare(self.ks, self.plan)
        with self.assertRaises(pool.ConflictError):
            pool.admit(provider="kaggle", account_id="testowner", notebook_ref=self.ref,
                run_id="unrelated-ordinary-admission", accelerator="cpu", thread_id=self.actor)
        self.assertEqual(self.receipt.read_bytes(), self.original)

    def test_linked_admission_cannot_be_replayed_after_its_reservation_is_released(self):
        prepared = pr.prepare(self.ks, self.plan)
        audit, _, _ = pr.consume(self.ks, str(self.receipt), str(self.folder),
            "saved-alias", "nonsecret-test-token", self.command())
        successor = audit["resourcePoolClaim"]
        pool.release(successor["id"], "not_submitted", self.actor, evidence={
            "confirmed": True, "source": "owner", "reference": "failed-before-save",
            "observed_state": "not_submitted", "remote_request_issued": False})
        with self.assertRaises(pool.ConflictError):
            pool.admit_recovery(previous_claim_id=self.old["id"], thread_id=self.actor,
                consumption_path=str(Path(prepared["evidencePath"]).parent / "consumed.json"),
                evidence_sha256=audit["evidenceSha256"], run_id="different-id-same-permit")

    def test_new_remote_version_refuses_prepare_without_a_permit(self):
        self.ks._kernel_metadata.side_effect = lambda *args: {
            "id": 123, "ref": self.ref, "isPrivate": True, "currentVersionNumber": 4}
        with self.assertRaisesRegex(ValueError, "version changed"):
            pr.prepare(self.ks, self.plan)
        self.assertFalse(pr.available(str(self.receipt)))

    def test_active_latest_session_refuses_prepare(self):
        self.ks._ownership_rpc.return_value = {"status": "RUNNING"}
        with self.assertRaisesRegex(ValueError, "terminal state"):
            pr.prepare(self.ks, self.plan)

    def test_payload_change_after_prepare_refuses_without_burning_or_admitting(self):
        prepared = pr.prepare(self.ks, self.plan)
        self.write(self.folder / "notebook.ipynb", {"changed": True})
        with self.assertRaisesRegex(ValueError, "payload changed"):
            pr.consume(self.ks, str(self.receipt), str(self.folder), "saved-alias", "nonsecret-test-token", self.command())
        self.assertFalse((Path(prepared["evidencePath"]).parent / "consumed.json").exists())
        self.assertEqual(len(pool.status(active_only=True)["claims"]), 1)

    def test_new_version_after_prepare_refuses_consumption(self):
        prepared = pr.prepare(self.ks, self.plan)
        self.ks._kernel_metadata.side_effect = lambda *args: {
            "id": 123, "ref": self.ref, "isPrivate": True, "currentVersionNumber": 4}
        with self.assertRaises(ValueError):
            pr.consume(self.ks, str(self.receipt), str(self.folder), "saved-alias", "nonsecret-test-token", self.command())
        self.assertFalse((Path(prepared["evidencePath"]).parent / "consumed.json").exists())

    def test_original_writer_live_or_unknown_refuses(self):
        for current in ({"status": "live", "start_token": "old"}, {"status": "unknown"}):
            with self.subTest(current=current), mock.patch.object(stage_watch, "process_identity", return_value=current):
                with self.assertRaisesRegex(ValueError, "writer"):
                    pr.prepare(self.ks, self.plan)

    def test_old_ambiguity_and_another_task_fill_capacity(self):
        pool.admit(provider="kaggle", account_id="testowner", notebook_ref="testowner/another",
            run_id="other-work", accelerator="cpu", thread_id="other-chat")
        with self.assertRaisesRegex(ValueError, "capacity"):
            pr.prepare(self.ks, self.plan)
        self.assertEqual(len(pool.status(active_only=True)["claims"]), 2)

    def test_formal_benchmark_or_missing_risk_review_refuses(self):
        for key, value in (("formalBenchmark", True), ("review", {"approved": True})):
            with self.subTest(key=key):
                changed = dict(self.plan, **{key: value})
                with self.assertRaises(ValueError):
                    pr.prepare(self.ks, changed)

    def test_wrong_thread_and_changed_launch_budget_refuse(self):
        for key, value in (("threadId", "another-chat"), ("timeoutSeconds", 7200)):
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    pr.prepare(self.ks, dict(self.plan, **{key: value}))

    def test_failed_admission_burns_permit_and_retains_old_unknown(self):
        prepared = pr.prepare(self.ks, self.plan)
        with mock.patch.object(pool, "admit_recovery", side_effect=pool.CapacityError("race")):
            with self.assertRaises(pool.CapacityError):
                pr.consume(self.ks, str(self.receipt), str(self.folder), "saved-alias", "nonsecret-test-token", self.command())
        self.assertTrue((Path(prepared["evidencePath"]).parent / "consumed.json").exists())
        self.assertEqual(len(pool.status(active_only=True)["claims"]), 1)
        with self.assertRaises(ValueError):
            pr.consume(self.ks, str(self.receipt), str(self.folder), "saved-alias", "nonsecret-test-token", self.command())


if __name__ == "__main__":
    unittest.main()

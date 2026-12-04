"""Claim ownership and exact stored witness behavior; no cloud/network calls."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import push_transport
import resource_pool as pool


class NotSentClaimTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        env = mock.patch.dict(os.environ, {"KAGGLE_AGENT_HOME": str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        self.claim = pool.admit(provider="kaggle", account_id="testowner", notebook_ref="testowner/cpu",
            run_id="one-attempt", accelerator="cpu", thread_id="same-chat")["claim"]
        pool.update(self.claim["id"], "submitting", "same-chat")
        folder = self.root / "packet"
        folder.mkdir()
        (folder / "kernel-metadata.json").write_text(json.dumps({"code_file": "notebook.ipynb"}))
        (folder / "notebook.ipynb").write_text("{}")
        _, self.expected = push_transport.parent_context(["kernels", "push", "-p", str(folder)],
            30, claim_id=self.claim["id"])
        context = self.expected
        self.witness = {"schema": "kaggle-push-witness/v1", "child_pid": 321,
            "parent_pid": context["parent_pid"], "nonce": context["nonce"],
            "claim_id": context["claim_id"], "context_sha256": context["context_sha256"],
            "metadata_sha256": context["metadata_sha256"], "source_sha256": context["source_sha256"],
            "phase": "pre_save_error", "save_calls": 0, "exception_type": "SDKReadError"}
        self.path = Path(context["witness_path"])
        self.path.write_text(json.dumps(self.witness))
        self.proof = push_transport.verify_witness(self.expected, 321, 1)

    def test_exact_pre_save_proof_releases_only_this_internal_slot_with_tombstone(self):
        result = pool.reconcile_not_sent(self.claim["id"], "same-chat", self.proof)
        self.assertEqual(result["claim"]["state"], "not_submitted")
        self.assertFalse(result["claim_deleted"])
        self.assertEqual(pool.status()["claims"][0]["state"], "not_submitted")
        self.assertEqual(pool.status()["usage"][0]["total"], 0)

    def test_changed_or_missing_witness_cannot_release_unknown(self):
        pool.update(self.claim["id"], "unknown", "same-chat")
        self.path.unlink()
        with self.assertRaises(ValueError):
            pool.reconcile_not_sent(self.claim["id"], "same-chat", self.proof)
        self.assertEqual(pool.status(active_only=True)["claims"][0]["state"], "unknown")

    def test_other_claim_or_chat_cannot_reuse_exact_proof(self):
        with self.assertRaises(ValueError):
            pool.reconcile_not_sent("f" * 32, "same-chat", self.proof)
        with self.assertRaises(pool.OwnershipError):
            pool.reconcile_not_sent(self.claim["id"], "different-chat", self.proof)

    def test_entered_save_stays_unknown_and_ordinary_release_remains_strict(self):
        pool.update(self.claim["id"], "unknown", "same-chat")
        self.witness.update(save_calls=1, phase="save_error")
        self.path.write_text(json.dumps(self.witness))
        proof = push_transport.verify_witness(self.expected, 321, 1)
        with self.assertRaises(ValueError):
            pool.reconcile_not_sent(self.claim["id"], "same-chat", proof)
        with self.assertRaises(pool.ConflictError):
            pool.release(self.claim["id"], "not_submitted", "same-chat", evidence={
                "confirmed": True, "source": "owner", "reference": "local-exit",
                "observed_state": "not_submitted", "remote_request_issued": False})


if __name__ == "__main__":
    unittest.main()

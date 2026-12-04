"""Resource-pool bridge at the one actual Kaggle push boundary.

This does not bypass ownership, duplicate-version or receipt guards. A network
attempt permanently retains occupancy until a confirmed provider observation
releases it; a local process exit is never such evidence.
"""
from __future__ import annotations

import os
import time
import uuid
from typing import Any

import resource_pool


def accelerator_class(metadata: dict, command: list[str]) -> str:
    gpu, tpu = metadata.get("enable_gpu"), metadata.get("enable_tpu")
    if type(gpu) is not bool or type(tpu) is not bool or (gpu and tpu):
        raise ValueError("Resource admission needs explicit, unambiguous enable_gpu/enable_tpu booleans")
    kind = "gpu" if gpu else "tpu" if tpu else "cpu"
    shape = str(metadata.get("machine_shape") or "").strip().lower()
    if kind == "cpu" and shape not in ("", "none", "cpu"):
        raise ValueError("CPU metadata conflicts with machine_shape; no hardware fallback is permitted")
    if "--accelerator" in command:
        index = command.index("--accelerator")
        if index + 1 >= len(command):
            raise ValueError("Accelerator option has no value")
        wire = command[index + 1].strip().lower()
        wire_kind = ("cpu" if wire in ("none", "cpu") else "gpu" if wire.startswith(("gpu", "nvidia"))
                     else "tpu" if wire.startswith("tpu") else "")
        if not wire_kind or wire_kind != kind:
            raise ValueError("Wire accelerator and metadata do not have the same verified resource class")
    return kind


class Reservation:
    def __init__(self, claim: dict, reference: str):
        self.claim = claim
        self.reference = reference
        self.attempted = False
        self.finished = False

    def begin_submission(self) -> None:
        result = resource_pool.update(self.claim["id"], "submitting", self.claim["thread_id"])
        self.claim = result["claim"]
        # Set before entering the network call. A crash in this gap is unknown,
        # never an authorization to discard occupancy or submit again.
        self.attempted = True

    def finish(self, submission: dict) -> list[str]:
        warnings = []
        if submission.get("submissionStatus") == "not_sent":
            try:
                result = resource_pool.reconcile_not_sent(
                    self.claim["id"], self.claim["thread_id"], submission.get("attemptWitness"))
                self.claim = result["claim"]
                self.finished = True
                return warnings
            except (OSError, ValueError):
                warnings.append("Pre-Save witness could not reconcile occupancy; its existing claim is retained.")
        known = (submission.get("submissionStatus") == "submitted"
                 and type(submission.get("version")) is int and submission["version"] > 0
                 and bool(submission.get("canonicalRef")))
        try:
            result = resource_pool.update(self.claim["id"], "queued" if known else "unknown",
                self.claim["thread_id"], **({"run_ref": str(submission["canonicalRef"]) + "/v" + str(submission["version"])} if known else {}))
            self.claim = result["claim"]
        except (OSError, ValueError):
            warnings.append("Resource registry update failed; its existing occupancy is retained. Inspect it; do not resubmit.")
        self.finished = True
        return warnings

    def abort(self) -> list[str]:
        if self.finished:
            return []
        try:
            if self.attempted:
                result = resource_pool.update(self.claim["id"], "unknown", self.claim["thread_id"])
            else:
                result = resource_pool.release(self.claim["id"], "not_submitted", self.claim["thread_id"],
                    evidence={"confirmed": True, "source": "owner", "reference": self.reference,
                              "observed_state": "not_submitted", "remote_request_issued": False})
            self.claim = result["claim"]
            self.finished = True
            return []
        except (OSError, ValueError):
            return ["Resource occupancy could not be reconciled and is retained for inspection."]


def reserve(server: Any, *, ref: str, account: str, token: str, folder: str,
            command: list[str], reference: str, thread_id: str = "") -> Reservation:
    metadata = server._read_metadata(folder)
    if metadata is None:
        raise ValueError("Resource admission requires readable frozen kernel metadata")
    kind = accelerator_class(metadata, command)
    # Saved username labels alone are not live identity evidence. This uses the
    # exact pinned token that the existing guarded push passes to its CLI call.
    server._verify_push_owner(ref, account, token, time.monotonic() + 45)
    owner = ref.split("/")[0].lower()
    actor = thread_id or os.environ.get("CODEX_THREAD_ID") or "unknown"
    admitted = resource_pool.admit(provider="kaggle", account_id=owner, notebook_ref=ref.lower(),
        run_id="kaggle-push-" + uuid.uuid4().hex, accelerator=kind, thread_id=actor)
    return Reservation(admitted["claim"], reference)

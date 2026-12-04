"""One reviewed CPU continuation after an ambiguous transport failure.

The earlier unknown claim is retained. Observations limit risk; they do not prove
that the earlier SaveKernel was rejected. This module never calls SaveKernel.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import time
import urllib.parse
import uuid

import resource_pool

SCHEMA = "reviewed-cpu-network-recovery/v1"
EVIDENCE_SCHEMA = "reviewed-cpu-network-recovery-evidence/v1"
PERMIT_SECONDS = 600
OBSERVATION_GAP = 5
MAX_CPU_SECONDS = 3600
TERMINAL = frozenset({"complete", "error", "cancelled", "canceled"})


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _json(path: str | Path) -> dict:
    value = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("Recovery evidence must be an object")
    return value


def _checked_file(row: dict) -> bytes:
    if not isinstance(row, dict) or set(row) != {"path", "sha256"}:
        raise ValueError("Recovery file requires an exact path and SHA256")
    raw = Path(row["path"]).read_bytes()
    if not re.fullmatch(r"[0-9a-f]{64}", str(row["sha256"])) or _sha(raw) != row["sha256"]:
        raise ValueError("Recovery evidence bytes changed")
    return raw


def _completed_call_stopped(row: dict, launch_request: dict | None) -> None:
    evidence = json.loads(_checked_file({"path": row["path"], "sha256": row["sha256"]}))
    review = evidence.get("review", {})
    if (evidence.get("schema") != "kaggle-writer-completed-call/v1"
            or review.get("confirmed") is not True or review.get("synchronousCallReviewed") is not True
            or review.get("noDetachedWriterReviewed") is not True or not review.get("reviewer")
            or launch_request is None or evidence.get("launchRequest") != launch_request):
        raise ValueError("Completed-call evidence requires a reviewed exact synchronous launch")
    request = json.loads(_checked_file(evidence["launchRequest"]))
    state = json.loads(_checked_file(evidence["terminalState"]))
    receipt = json.loads(_checked_file(evidence["receipt"]))
    log = _checked_file(evidence["launchLog"]).decode("utf-8-sig")
    _checked_file(evidence["entrypoint"])
    _checked_file(evidence["callSite"])
    for pinned in evidence.get("supportingEvidence", []):
        _checked_file(pinned)
    host = evidence["hostRecord"]
    if (type(host.get("line")) is not int or not 0 < host["line"] <= 1000000
            or not re.fullmatch(r"[0-9a-f]{64}", str(host.get("sha256", "")))):
        raise ValueError("Exact original host record and raw-line hash are required")
    raw = None
    with Path(host["path"]).open("rb") as stream:
        for number, value in enumerate(stream, 1):
            if number == host["line"]:
                raw = value
                break
    if raw is None or len(raw) > 1024 * 1024 or _sha(raw) != host["sha256"]:
        raise ValueError("Original host completion record changed or is missing")
    record = json.loads(raw)
    payload = record.get("payload", {})
    item = payload.get("item", {})
    command = item.get("command")
    command_raw = json.dumps(command, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if (payload.get("type") != "item_completed" or item.get("type") != "CommandExecution"
            or item.get("id") != host.get("itemId") or item.get("process_id") != host.get("sessionId")
            or item.get("source") != "unified_exec_startup" or item.get("status") != "failed"
            or type(item.get("exit_code")) is not int or item["exit_code"] != 1
            or _sha(command_raw) != host.get("commandSha256")
            or type(payload.get("started_at_ms")) is not int or type(payload.get("completed_at_ms")) is not int
            or payload["completed_at_ms"] <= payload["started_at_ms"]
            or not isinstance(command, list) or len(command) != 3 or command[1] != "-Command"
            or Path(command[0]).name.lower() not in ("pwsh.exe", "powershell.exe")
            or command[2] != evidence.get("invocation")):
        raise ValueError("Host record is not the exact completed failed synchronous invocation")
    match = re.fullmatch(r"python(?:\.exe)? -B ([A-Za-z0-9_./\\:-]+)", command[2])
    cwd = urllib.parse.urlsplit(str(item.get("cwd", "")))
    if match is None or cwd.scheme != "file":
        raise ValueError("Completed invocation must identify its one Python entrypoint")
    cwd_path = urllib.parse.unquote(cwd.path)
    if re.match(r"^/[A-Za-z]:/", cwd_path):
        cwd_path = cwd_path[1:]
    if (Path(cwd_path) / match[1]).resolve() != Path(evidence["entrypoint"]["path"]).resolve():
        raise ValueError("Host invocation does not identify the reviewed entrypoint")
    output = str(item.get("aggregated_output", ""))
    if (re.search(r"TimeoutExpired|timed out|KeyboardInterrupt|CancelledError|terminated by", output, re.I)
            or state.get("phase") != "failed" or state.get("error_type") != "RuntimeError"
            or not str(state.get("error", "")) or not output.rstrip().endswith("RuntimeError: " + state["error"])
            or "FAILED (exit 1)" not in log or receipt.get("exitCode") != 1
            or receipt.get("submissionStatus") != "unknown" or receipt.get("receiptVersion") is not None):
        raise ValueError("Timeout, orphan, truncated output or unrelated failure cannot prove writer completion")
    submissions = re.findall(r"^submission: (.+)$", log, re.M)
    if len(submissions) != 1:
        raise ValueError("Complete exact CLI response evidence is required")
    submission = json.loads(submissions[0])
    args = request.get("arguments", {})
    if (request.get("name") != "kaggle_kernel_launch" or args.get("force", False) is not False
            or any(submission.get(key) != receipt.get(key) for key in ("inputRef", "kernelId", "submissionStatus", "retryAllowed"))
            or Path(submission.get("receiptPath", "")).resolve() != Path(evidence["receipt"]["path"]).resolve()
            or Path(args.get("folder", "")).resolve() != Path(evidence["packetFolder"]).resolve()):
        raise ValueError("Completion response does not bind the exact launch and unknown receipt")


def _writers_stopped(rows: list[dict], *, launch_request: dict | None = None) -> None:
    import stage_watch
    if not isinstance(rows, list) or not rows:
        raise ValueError("Stopped original writer evidence is required")
    for row in rows:
        if isinstance(row, dict) and row.get("kind") == "completed_call":
            if set(row) != {"kind", "path", "sha256"}:
                raise ValueError("Completed call evidence is not a PID identity record")
            _completed_call_stopped(row, launch_request)
            continue
        owner = json.loads(_checked_file(row))
        identity = owner.get("identity")
        if (not isinstance(identity, dict) or type(owner.get("pid")) is not int or owner["pid"] <= 0
                or identity.get("pid") != owner["pid"] or not isinstance(identity.get("start_token"), str)
                or not identity["start_token"]):
            raise ValueError("Original writer identity is incomplete")
        current = stage_watch.process_identity(owner["pid"])
        if current is not None and current.get("status") != "dead":
            if current.get("status") != "live" or current.get("start_token") == identity.get("start_token"):
                raise ValueError("Original writer is alive or cannot be verified stopped")


def _payload(plan: dict, prior: dict) -> tuple[dict, bytes, bytes]:
    request = json.loads(_checked_file(plan["launchRequest"]))
    args = request.get("arguments", {})
    folder = Path(plan["folder"]).resolve()
    seconds = args.get("timeout_seconds")
    if (request.get("name") != "kaggle_kernel_launch"
            or Path(args.get("folder", "")).resolve() != folder
            or args.get("account") != plan["account"] or args.get("force", False) is not False
            or args.get("accelerator") != "none" or type(seconds) is not int
            or not 0 < seconds <= MAX_CPU_SECONDS or seconds != plan["timeoutSeconds"]
            or args.get("declares") != plan["declaration"] or not args.get("competition")
            or args.get("thread_id") != plan["threadId"]):
        raise ValueError("Recovery differs from the exact authorized CPU launch")
    hashes = plan["payloadHashes"]
    if not isinstance(hashes, dict) or not {"kernel-metadata.json", "notebook.ipynb", "protocol.json"}.issubset(hashes):
        raise ValueError("Frozen metadata, notebook and protocol hashes are required")
    for name, expected in hashes.items():
        if Path(name).name != name or not re.fullmatch(r"[0-9a-f]{64}", str(expected)):
            raise ValueError("Invalid frozen payload filename or digest")
        if _sha((folder / name).read_bytes()) != expected:
            raise ValueError("Frozen recovery payload changed")
    metadata = (folder / "kernel-metadata.json").read_bytes()
    source = (folder / "notebook.ipynb").read_bytes()
    meta = json.loads(metadata)
    if (meta.get("id") != plan["ref"] or meta.get("id_no") != prior["kernelId"]
            or meta.get("is_private") is not True or meta.get("enable_gpu") is not False
            or meta.get("enable_tpu") is not False or meta.get("code_file") != "notebook.ipynb"
            or meta.get("kernel_type") != "notebook" or meta.get("language") != "python"
            or str(meta.get("machine_shape") or "").lower() not in ("", "none", "cpu")
            or _sha(metadata) != prior.get("metadataSha256")):
        raise ValueError("Only the unchanged same-ref private CPU payload can continue")
    return {"folder": str(folder), "hashes": hashes, "timeoutSeconds": seconds,
            "declaration": args["declares"], "competition": args["competition"]}, metadata, source


def _old_claim(plan: dict, prior: dict) -> dict:
    view = resource_pool.status(provider="kaggle", account_id=plan["ref"].split("/")[0], active_only=True)
    claim_id = prior.get("resourcePoolClaim", {}).get("id")
    old = next((claim for claim in view["claims"] if claim["id"] == claim_id), None)
    if (old is None or old["state"] != "unknown" or old["external"]
            or old["accelerator"] != "cpu" or old["thread_id"] != plan["threadId"]
            or old["notebook_ref"] != plan["ref"].lower() or old["run_ref"]):
        raise ValueError("Original ambiguous CPU occupancy is absent or has changed")
    if len(view["claims"]) >= resource_pool.TOTAL_LIMIT:
        raise ValueError("Recovery must fit capacity while retaining the original unknown claim")
    return old


def _observe(ks, plan: dict, prior: dict, token: str, deadline: float) -> dict:
    ref, version = plan["ref"], prior["beforeVersion"]
    first = ks._kernel_metadata(ref, token, deadline)
    owner, slug = ref.split("/")
    request = {"userName": owner, "kernelSlug": slug}
    exact = ks._ownership_rpc("kernels.KernelsApiService/GetKernelSessionStatus",
                              dict(request, versionLabel=f"v{version}"), token, deadline)
    latest = ks._ownership_rpc("kernels.KernelsApiService/GetKernelSessionStatus", request, token, deadline)
    second = ks._kernel_metadata(ref, token, deadline)
    for row in (first, second):
        if (row.get("id") != prior["kernelId"] or row.get("currentVersionNumber") != version
                or row.get("ref") != ref or row.get("isPrivate") is not True):
            raise ValueError("Remote notebook identity, privacy or saved version changed")
    states = [str(row.get("status", "")).lower() for row in (exact, latest)]
    if states[0] not in TERMINAL or states[0] != states[1]:
        raise ValueError("Exact and latest sessions must agree on the old terminal state")
    return {"observedAt": time.time(), "id": prior["kernelId"], "ref": ref,
            "version": version, "exactState": states[0], "latestState": states[1]}


def prepare(pr, ks, plan: dict) -> dict:
    if (plan.get("schema") != SCHEMA or plan.get("mode") not in ("correctness_validation", "runtime_preparation")
            or plan.get("formalBenchmark") is not False or not re.fullmatch(r"[\w.-]+/[\w.-]+", str(plan.get("ref", "")), re.ASCII)):
        raise ValueError("Only an explicitly reviewed frozen CPU continuation is supported")
    review = plan.get("review", {})
    if (review.get("approved") is not True or review.get("acknowledgeUnknownSubmission") is not True
            or not str(review.get("reviewer", "")).strip() or not str(review.get("authorizationReference", "")).strip()):
        raise ValueError("Explicit review and acknowledgement of the remaining ambiguity are required")
    evidence_files = plan.get("reviewedEvidence")
    if not isinstance(evidence_files, list) or not evidence_files:
        raise ValueError("The independent review and exact failed attempt evidence must be pinned")
    for row in evidence_files:
        _checked_file(row)
    with ks._push_lock(plan["ref"]) as receipt_path:
        raw = Path(receipt_path).read_bytes()
        prior = json.loads(raw)
        if (plan.get("receiptSha256") != _sha(raw) or prior.get("ref") != plan["ref"]
                or prior.get("submissionStatus") != "unknown" or prior.get("receiptVersion") is not None
                or prior.get("retryAllowed") is not False or prior.get("recovery")
                or type(prior.get("beforeVersion")) is not int or prior["beforeVersion"] < 1
                or type(prior.get("kernelId")) is not int):
            raise ValueError("Receipt is not the exact reviewed unresolved first submission")
        directory = pr._evidence_dir(receipt_path, _sha(raw))
        if directory.exists():
            raise ValueError("This receipt already has recovery evidence; no permit reissue")
        _writers_stopped(plan["stoppedWriters"], launch_request=plan["launchRequest"])
        payload, _, _ = _payload(plan, prior)
        old = _old_claim(plan, prior)
        token = ks._push_token(plan["account"])
        if not token:
            raise ValueError("Selected saved credential is unavailable")
        deadline = time.monotonic() + 90
        ks._verify_push_owner(plan["ref"], plan["account"], token, deadline)
        first = _observe(ks, plan, prior, token, deadline)
        gap_started = time.monotonic()
        time.sleep(OBSERVATION_GAP)
        if time.monotonic() - gap_started < OBSERVATION_GAP:
            raise ValueError("The observation gap was not completed")
        second = _observe(ks, plan, prior, token, deadline)
        if first["exactState"] != second["exactState"]:
            raise ValueError("Old terminal state changed between observations")
        _writers_stopped(plan["stoppedWriters"], launch_request=plan["launchRequest"])
        _payload(plan, prior)
        _old_claim(plan, prior)
        for row in evidence_files:
            _checked_file(row)
        if Path(receipt_path).read_bytes() != raw or ks._push_token(plan["account"]) != token:
            raise ValueError("Receipt or credential changed during reconciliation")
        evidence = {"schema": EVIDENCE_SCHEMA, "plan": plan, "payload": payload,
                    "oldClaimId": old["id"], "receiptPath": str(receipt_path),
                    "receiptSha256": _sha(raw), "observations": [first, second],
                    "remoteAtomicGuarantee": False, "originalUnknownClaimRetained": True,
                    "maxRecoveryAttempts": 1, "createdAt": time.time()}
        directory.mkdir(parents=True, exist_ok=False)
        with (directory / "original-receipt.json").open("xb") as stream:
            stream.write(raw)
            stream.flush()
            import os
            os.fsync(stream.fileno())
        pr._exclusive_json(directory / "evidence.json", evidence)
        permit = {"evidenceSha256": _sha((directory / "evidence.json").read_bytes()),
                  "credentialSha256": _sha(token.encode()), "expiresAt": time.time() + PERMIT_SECONDS}
        pr._exclusive_json(directory / "permit.json", permit)
        return {"status": "prepared", "evidencePath": str(directory / "evidence.json"),
                "expiresAt": permit["expiresAt"], "receiptUnchanged": True,
                "remoteAtomicGuarantee": False, "workloadsStarted": 0, "oldClaimRetained": old["id"]}


def consume(pr, ks, receipt_path, folder, account, token, cmd, evidence, permit, raw):
    plan = evidence["plan"]
    prior = json.loads(raw)
    directory = pr._evidence_dir(receipt_path, _sha(raw))
    if account != plan["account"] or Path(folder).resolve() != Path(plan["folder"]).resolve():
        raise ValueError("Recovery account or folder differs from its exact permit")
    expected = ["kernels", "push", "-p", folder, "--timeout", str(plan["timeoutSeconds"]), "--accelerator", "none"]
    if cmd != expected or evidence.get("receiptSha256") != _sha(raw):
        raise ValueError("Recovery command or original receipt changed")
    _writers_stopped(plan["stoppedWriters"], launch_request=plan["launchRequest"])
    for row in plan["reviewedEvidence"]:
        _checked_file(row)
    payload, metadata, source = _payload(plan, prior)
    if payload != evidence["payload"] or _old_claim(plan, prior)["id"] != evidence["oldClaimId"]:
        raise ValueError("Frozen payload or original claim changed")
    deadline = time.monotonic() + 60
    ks._verify_push_owner(plan["ref"], account, token, deadline)
    observation = _observe(ks, plan, prior, token, deadline)
    if observation["exactState"] != evidence["observations"][-1]["exactState"]:
        raise ValueError("Remote terminal state changed before consumption")
    _writers_stopped(plan["stoppedWriters"], launch_request=plan["launchRequest"])
    if (Path(receipt_path).read_bytes() != raw or ks._push_token(account) != token
            or _payload(plan, prior)[0] != payload):
        raise ValueError("Recovery receipt, credential or payload changed before consumption")
    audit = {"schema": EVIDENCE_SCHEMA, "consumedAt": time.time(),
             "evidencePath": str(directory / "evidence.json"), "evidenceSha256": permit["evidenceSha256"],
             "originalReceiptSha256": _sha(raw), "oldClaimId": evidence["oldClaimId"],
             "expiresAt": permit["expiresAt"], "finalObservation": observation,
             "attemptBudget": 1, "remoteAtomicGuarantee": False, "originalUnknownClaimRetained": True}
    pr._exclusive_json(directory / "consumed.json", audit)
    # Burn first, then admit under the pool's own lock. An admission failure burns
    # this permit without entering Save; it cannot create an automatic retry loop.
    admitted = resource_pool.admit_recovery(previous_claim_id=evidence["oldClaimId"],
        thread_id=plan["threadId"], consumption_path=str(directory / "consumed.json"),
        evidence_sha256=permit["evidenceSha256"], run_id="kaggle-recovery-" + uuid.uuid4().hex)
    audit["resourcePoolClaim"] = admitted["claim"]
    return audit, metadata, source

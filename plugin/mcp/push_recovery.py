"""Bounded development recovery after a recorded SaveKernel validation failure.

This helper never submits code. It preserves the old receipt and creates a single-use,
payload-bound permit after two stable remote observations. The normal push guard consumes
that permit under its existing lock, with another remote check and a frozen local copy.
These observations are not a remote transaction and cannot exclude another host's race.

python -B mcp/push_recovery.py --json plan.json
Plan: mode=development, account, ref, receiptSha256, failedSpec, replacementSpec, controller.
Schema bounded-development-recovery/v2 additionally supports one GPU diagnostic
after an exact source-size rejection; its budget/config and controller are verified.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
from datetime import datetime, timezone

MAX_CPU_SECONDS = 180
PERMIT_SECONDS = 1800
OBSERVATION_GAP = 5


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _utc():
    return datetime.now(timezone.utc).isoformat()


def _same_path(a, b):
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _pid_alive(pid):
    if type(pid) is not int or pid <= 0:
        raise ValueError("controller process identity is incomplete")
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        dll = ctypes.WinDLL("kernel32", use_last_error=True)
        dll.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        dll.OpenProcess.restype = wintypes.HANDLE
        dll.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        dll.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = dll.OpenProcess(0x1000, False, pid)
        if not handle:
            if ctypes.get_last_error() == 87:  # invalid PID, not access denied
                return False
            raise ValueError("cannot verify the old controller process has exited")
        try:
            code = wintypes.DWORD()
            if not dll.GetExitCodeProcess(handle, ctypes.byref(code)):
                raise ValueError("cannot read old controller process state")
            return code.value == 259
        finally:
            dll.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        raise ValueError("cannot inspect old controller process") from None


def _stopped(controller):
    directory = Path(controller)
    state = _json(directory / "status.json")
    monitor = _json(directory / "monitor-state.json")
    job = _json(directory / "job.json")
    if (state.get("mode") != "development" or job.get("mode") != "development"
            or state.get("state") != "failed" or not state.get("exitCode")
            or monitor.get("state") != "needs_model"):
        raise ValueError("old development controller is not terminal failed")
    if any(_pid_alive(pid) for pid in (state.get("pid"), state.get("childPid"), monitor.get("pid"))):
        raise ValueError("old controller, child, or monitor is still alive")
    return job


def _payload(spec_path, ref, kernel_id, account):
    spec = _json(spec_path)
    args = spec.get("launchArguments") or {}
    folder = Path(spec["folder"]).resolve()
    metadata_path = folder / "kernel-metadata.json"
    source_path = folder / "notebook.ipynb"
    metadata, source = metadata_path.read_bytes(), source_path.read_bytes()
    meta = json.loads(metadata)
    seconds = args.get("timeout_seconds")
    if (spec.get("ref") != ref or spec.get("numericId") != kernel_id
            or not _same_path(args.get("folder", ""), folder) or args.get("account") != account
            or args.get("accelerator") != "none" or args.get("force")
            or type(seconds) is not int or not 0 < seconds <= MAX_CPU_SECONDS
            or spec.get("gpuQuotaHoursCap") != 0 or spec.get("cpuSecondsHardCap") != seconds
            or meta.get("id") != ref or meta.get("id_no") != kernel_id
            or meta.get("code_file") != "notebook.ipynb" or meta.get("language") != "python"
            or meta.get("kernel_type") != "notebook" or meta.get("is_private") is not True
            or any(meta.get(k) is not False for k in ("enable_gpu", "enable_tpu", "enable_internet"))
            or meta.get("machine_shape") not in (None, "", "None", "none")
            or not args.get("declares") or not args.get("competition")):
        raise ValueError("recovery is restricted to the same private CPU development notebook and bounded budget")
    hashes = {"kernel-metadata.json": _sha(metadata), "notebook.ipynb": _sha(source)}
    if spec.get("hashes") != hashes:
        raise ValueError("payload hashes no longer match the recorded development spec")
    return {"folder": str(folder), "hashes": hashes, "specPath": str(Path(spec_path).resolve()),
            "specSha256": _sha(Path(spec_path).read_bytes()), "timeoutSeconds": seconds,
            "declares": args["declares"], "title": meta.get("title")}, metadata, source


def _evidence_dir(receipt_path, receipt_sha):
    return Path(receipt_path).parent / "reconciliations" / receipt_sha


def available(receipt_path):
    raw = Path(receipt_path).read_bytes()
    directory = _evidence_dir(receipt_path, _sha(raw))
    return (directory / "permit.json").is_file() and not (directory / "consumed.json").exists()


def _observe(ks, ref, token, kernel_id, version, deadline):
    start = _utc()
    first = ks._kernel_metadata(ref, token, deadline)
    owner, slug = ref.split("/")
    request = {"userName": owner, "kernelSlug": slug}
    exact = ks._ownership_rpc("kernels.KernelsApiService/GetKernelSessionStatus",
                              dict(request, versionLabel=f"v{version}"), token, deadline)
    latest = ks._ownership_rpc("kernels.KernelsApiService/GetKernelSessionStatus", request, token, deadline)
    second = ks._kernel_metadata(ref, token, deadline)
    for row in (first, second):
        if row.get("id") != kernel_id or row.get("currentVersionNumber") != version or row.get("ref") != ref:
            raise ValueError("remote notebook identity or latest version changed; recovery refused")
    # Only COMPLETE is supported by this development recovery, never a failed formal run.
    if any(str(row.get("status", "")).lower() != "complete" for row in (exact, latest)):
        raise ValueError("saved-version or latest batch status is active, failed, or unknown")
    return {"startedAtUtc": start, "completedAtUtc": _utc(), "id": kernel_id,
            "ref": ref, "version": version, "versionState": "complete", "latestState": "complete"}


def _exclusive_json(path, value):
    with Path(path).open("x", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle, ensure_ascii=True, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())


def prepare(ks, plan):
    if plan.get("schema") == "reviewed-cpu-network-recovery/v1":
        import network_recovery
        return network_recovery.prepare(sys.modules[__name__], ks, plan)
    if plan.get("schema") == "bounded-development-recovery/v2":
        import development_recovery
        return development_recovery.prepare(sys.modules[__name__], ks, plan)
    ref, account = plan["ref"], plan["account"]
    if plan.get("mode") != "development" or not re.fullmatch(r"[\w.-]+/[\w.-]+", ref, re.ASCII):
        raise ValueError("only an explicit development reconciliation is supported")
    with ks._push_lock(ref) as receipt_path:
        raw = Path(receipt_path).read_bytes()
        receipt_sha = _sha(raw)
        prior = json.loads(raw)
        kernel_id, version = prior.get("kernelId"), prior.get("beforeVersion")
        if (receipt_sha != plan["receiptSha256"] or prior.get("ref") != ref
                or prior.get("receiptVersion") is not None or prior.get("submissionStatus") != "unknown"
                or prior.get("retryAllowed") is not False or prior.get("exitCode") != 1
                or prior.get("guardState") != "complete" or prior.get("recovery")
                or type(kernel_id) is not int or type(version) is not int or version < 1):
            raise ValueError("receipt is not the reviewed unresolved development failure")
        directory = _evidence_dir(receipt_path, receipt_sha)
        if directory.exists():
            raise ValueError("this receipt already has reconciliation evidence; it cannot be reissued")
        job = _stopped(plan["controller"])
        if not _same_path(job["command"][-1], plan["failedSpec"]):
            raise ValueError("controller is not linked to the failed development spec")
        failed, _, _ = _payload(plan["failedSpec"], ref, kernel_id, account)
        replacement, _, _ = _payload(plan["replacementSpec"], ref, kernel_id, account)
        if (failed["hashes"]["kernel-metadata.json"] != prior.get("metadataSha256")
                or replacement["hashes"]["notebook.ipynb"] == failed["hashes"]["notebook.ipynb"]
                or replacement["title"] != failed["title"] or replacement["declares"] == failed["declares"]):
            raise ValueError("original payload is unproven or replacement is not a changed, separately declared recovery")
        log_path = Path(failed["folder"]) / "launch.log"
        log = log_path.read_text(encoding="utf-8-sig")
        failures = re.findall(r"^(400 Client Error: Bad Request|422 Client Error: Unprocessable Entity) for url: https://api\.kaggle\.com/v1/kernels\.KernelsApiService/SaveKernel\s*$", log, re.M)
        submissions = re.findall(r"^submission: (.+)$", log, re.M)
        if (len(failures) != 1 or "FAILED (exit 1)" not in log or len(submissions) != 1
                or re.search(r"timed out|TimeoutError|ConnectionError|successfully pushed", log, re.I)):
            raise ValueError("no unambiguous recorded SaveKernel HTTP validation failure; network ambiguity is not recoverable here")
        submission = json.loads(submissions[0])
        if (any(submission.get(k) != prior.get(k) for k in ("inputRef", "kernelId", "submissionStatus", "retryAllowed"))
                or submission.get("version") is not None or not _same_path(submission.get("receiptPath", ""), receipt_path)):
            raise ValueError("launch failure does not match the reviewed receipt")
        paths = [Path(plan[k]) for k in ("failedSpec", "replacementSpec")]
        paths += [Path(plan["controller"]) / name for name in ("status.json", "monitor-state.json", "job.json")]
        paths += [log_path]
        paths += [Path(payload["folder"]) / name for payload in (failed, replacement)
                  for name in ("kernel-metadata.json", "notebook.ipynb")]
        hashes = {str(p.resolve()): _sha(p.read_bytes()) for p in paths}
        token = ks._push_token(account)
        if not token:
            raise ValueError("saved account token is unavailable")
        deadline = time.monotonic() + 50
        ks._verify_push_owner(ref, account, token, deadline)
        first = _observe(ks, ref, token, kernel_id, version, deadline)
        first_done = time.monotonic()
        time.sleep(OBSERVATION_GAP)
        gap = time.monotonic() - first_done
        if gap < OBSERVATION_GAP:
            raise ValueError("observations were not separated by the required elapsed time")
        second = _observe(ks, ref, token, kernel_id, version, deadline)
        _stopped(plan["controller"])
        for p, expected in hashes.items():
            if _sha(Path(p).read_bytes()) != expected:
                raise ValueError("local recovery evidence changed during remote checks")
        if (Path(receipt_path).read_bytes() != raw or ks._push_token(account) != token
                or _payload(plan["failedSpec"], ref, kernel_id, account)[0] != failed
                or _payload(plan["replacementSpec"], ref, kernel_id, account)[0] != replacement):
            raise ValueError("credential, receipt, or payload changed during reconciliation")
        evidence = {"schema": 1, "mode": "development", "createdAtUtc": _utc(),
                    "ref": ref, "account": account, "kernelId": kernel_id, "beforeVersion": version,
                    "receiptSha256": receipt_sha, "recordedHttpStatus": int(failures[0][:3]),
                    "responseBodyAvailable": False, "controller": str(Path(plan["controller"]).resolve()),
                    "failed": failed, "replacement": replacement, "localEvidenceSha256": hashes,
                    "observations": [first, second], "observationGapSeconds": gap,
                    "basis": "Recorded HTTP failure plus two stable saved-version/latest-session reads and stopped local writer; HTTP status alone is insufficient.",
                    "remoteAtomicGuarantee": False, "automaticRecoveryLimit": 1}
        directory.mkdir(parents=True, exist_ok=False)
        with (directory / "original-receipt.json").open("xb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        _exclusive_json(directory / "evidence.json", evidence)
        permit = {"evidenceSha256": _sha((directory / "evidence.json").read_bytes()),
                  "credentialSha256": _sha(token.encode()), "expiresAt": time.time() + PERMIT_SECONDS}
        _exclusive_json(directory / "permit.json", permit)
        return {"status": "prepared", "receiptUnchanged": True, "ref": ref,
                "evidencePath": str(directory / "evidence.json"), "expiresAt": permit["expiresAt"],
                "nextPayloadSha256": replacement["hashes"], "remoteAtomicGuarantee": False,
                "workloadsStarted": 0, "maxRecoveryAttempts": 1}


def consume(ks, receipt_path, folder, account, token, cmd):
    """Called only inside _push_lock, immediately before persisting the next intent."""
    raw = Path(receipt_path).read_bytes()
    directory = _evidence_dir(receipt_path, _sha(raw))
    permit = _json(directory / "permit.json")
    evidence_raw = (directory / "evidence.json").read_bytes()
    if (permit.get("evidenceSha256") != _sha(evidence_raw) or time.time() >= permit.get("expiresAt", 0)
            or permit.get("credentialSha256") != _sha(token.encode())
            or (directory / "original-receipt.json").read_bytes() != raw
            or (directory / "consumed.json").exists()):
        raise ValueError("recovery permit is expired, consumed, or differs from its recorded evidence")
    evidence = json.loads(evidence_raw)
    if evidence.get("schema") == "reviewed-cpu-network-recovery-evidence/v1":
        import network_recovery
        return network_recovery.consume(sys.modules[__name__], ks, receipt_path,
            folder, account, token, cmd, evidence, permit, raw)
    if evidence.get("schema") == 2:
        import development_recovery
        return development_recovery.consume(sys.modules[__name__], ks, receipt_path,
            folder, account, token, cmd, evidence, permit, raw)
    ref, kernel_id, version = evidence["ref"], evidence["kernelId"], evidence["beforeVersion"]
    replacement = evidence["replacement"]
    if account != evidence["account"] or not _same_path(folder, replacement["folder"]):
        raise ValueError("recovery account or replacement folder differs from its permit")
    expected_cmd = ["kernels", "push", "-p", folder, "--timeout", str(replacement["timeoutSeconds"]), "--accelerator", "none"]
    if cmd != expected_cmd:
        raise ValueError("recovery requires its exact bounded CPU launch command")
    _stopped(evidence["controller"])
    deadline = time.monotonic() + 35
    ks._verify_push_owner(ref, account, token, deadline)
    observation = _observe(ks, ref, token, kernel_id, version, deadline)
    for p, expected in evidence["localEvidenceSha256"].items():
        if _sha(Path(p).read_bytes()) != expected:
            raise ValueError("reconciliation evidence changed before submission")
    checked, metadata, source = _payload(replacement["specPath"], ref, kernel_id, account)
    if (checked != replacement or ks._push_token(account) != token
            or Path(receipt_path).read_bytes() != raw):
        raise ValueError("recovery payload, credentials, or receipt changed before submission")
    _stopped(evidence["controller"])
    audit = {"consumedAtUtc": _utc(), "evidencePath": str(directory / "evidence.json"),
             "evidenceSha256": permit["evidenceSha256"], "originalReceiptSha256": _sha(raw),
             "finalObservation": observation, "attemptBudget": 1, "remoteAtomicGuarantee": False}
    _exclusive_json(directory / "consumed.json", audit)  # A crash burns this permit, never retries.
    return audit, metadata, source


def main(argv):
    if len(argv) != 2 or argv[0] != "--json":
        print("usage: push_recovery.py --json plan.json", file=sys.stderr)
        return 2
    import kaggle_server as ks
    try:
        result = prepare(ks, _json(argv[1]))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(json.dumps({"status": "refused", "reason": str(exc), "workloadsStarted": 0}))
        return 3
    print(json.dumps(result, ensure_ascii=True, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

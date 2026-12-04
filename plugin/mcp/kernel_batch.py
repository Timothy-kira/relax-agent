"""Bounded, explicitly account-scoped CPU and GPU notebook submissions.

This coordinates launch requests, not notebook execution or a background watcher. Each
job still passes the server's existing declaration, owner, live-run and receipt guards.
Plan reads local metadata only. A persisted submitting/unknown job is evidence to inspect,
never permission to resubmit it after a process crash.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import kaggle_pool
import resource_pool

MAX_WORKERS = 4
MAX_JOBS = 8


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def _integer(value: Any, label: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{label} must be an integer from {minimum} through {maximum}")
    return value


def _job_accelerator(server: Any, folder: Path, metadata: dict[str, Any], job: dict[str, Any]) -> tuple[str, str]:
    requested = job.get("accelerator", "none")
    if not isinstance(requested, str) or not requested.strip():
        raise ValueError("Each accelerator must be none, gpu or a named NVIDIA machine shape")
    requested = requested.strip()
    if requested.lower() in ("none", "cpu"):
        requested = "none"
    elif requested.lower() == "gpu":
        requested = "gpu"
    elif not re.fullmatch(r"nvidia[a-z0-9_-]+", requested, re.I | re.ASCII):
        raise ValueError(f"Unsupported batch accelerator: {requested!r}")
    shape = str(metadata.get("machine_shape") or "").strip().lower()
    if requested != "none" and shape in {"none", "cpu", "tpu"}:
        raise ValueError("GPU job conflicts with kernel-metadata.json machine_shape")
    wire = server._launch_accelerator(str(folder), requested, metadata=metadata)["wireAccelerator"]
    kaggle_pool.accelerator_class(metadata, ["--accelerator", wire])
    return requested, wire


def plan(server: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Freeze source bytes and explicit identities before any network mutation."""
    jobs = args.get("jobs")
    if isinstance(jobs, str):
        jobs = json.loads(jobs)
    if not isinstance(jobs, list) or not 1 <= len(jobs) <= MAX_JOBS:
        raise ValueError(f"jobs must contain 1 through {MAX_JOBS} objects")
    workers = _integer(args.get("max_parallel", 2), "max_parallel", 1, MAX_WORKERS)
    threads = {key: args.get(key, "") for key in ("thread_id", "review_thread_id")}
    for key, value in threads.items():
        if (not isinstance(value, str) or len(value) > 128
                or any(ord(character) < 32 for character in value)):
            raise ValueError(f"{key} must be a short, nonsecret current-chat identifier")
    records = []
    account_hardware: dict[str, list[str]] = {}
    identities: dict[str, set[str]] = {key: set() for key in ("id", "folder", "ref", "declaration")}
    for job in jobs:
        if not isinstance(job, dict):
            raise ValueError("each job must be an object")
        allowed = {"id", "folder", "account", "competition", "declares", "timeout_seconds", "accelerator"}
        if set(job) - allowed:
            raise ValueError("unknown job fields: " + ", ".join(sorted(set(job) - allowed)))
        job_id = str(job.get("id") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", job_id):
            raise ValueError("each job needs a short, unique id")
        account = str(job.get("account") or "").strip()
        if not account:
            raise ValueError(f"{job_id}: an explicit saved account is required")
        server.credentials.token_for(account)
        username = server._account_username(account)
        if not username:
            raise ValueError(f"{job_id}: saved account has no username label; do not infer identity from its alias")
        canonical_account = username.lower()
        folder = Path(str(job.get("folder") or "")).resolve(strict=True)
        if not folder.is_dir():
            raise ValueError(f"{job_id}: folder must be a directory")
        metadata_path = folder / "kernel-metadata.json"
        metadata_raw = metadata_path.read_bytes()
        metadata = json.loads(metadata_raw)
        if not isinstance(metadata, dict):
            raise ValueError(f"{job_id}: metadata must be an object")
        ref = str(metadata.get("id") or "").strip()
        if (not re.fullmatch(r"[\w.-]+/[\w.-]+", ref, re.ASCII)
                or ref.split("/")[0].lower() != username.lower()):
            raise ValueError(f"{job_id}: metadata owner must match the named account")
        if metadata.get("is_private") not in (True, "true"):
            raise ValueError(f"{job_id}: batch notebooks must be explicitly private")
        accelerator, wire = _job_accelerator(server, folder, metadata, job)
        hardware = account_hardware.setdefault(canonical_account, [])
        hardware.append(accelerator)
        if len(hardware) > resource_pool.TOTAL_LIMIT or hardware.count("none") > resource_pool.CPU_LIMIT:
            raise ValueError(f"{job_id}: per-account capacity is {resource_pool.TOTAL_LIMIT} notebooks "
                             f"in total and {resource_pool.CPU_LIMIT} CPU notebooks for {canonical_account}")
        code_file = metadata.get("code_file")
        if not isinstance(code_file, str) or not code_file:
            raise ValueError(f"{job_id}: code_file is required")
        code_parts = code_file.replace("\\", "/").split("/")
        if (Path(code_file).is_absolute() or re.match(r"^[A-Za-z]:", code_file)
                or ".." in code_parts or "" in code_parts or "." in code_parts):
            raise ValueError(f"{job_id}: code_file must be a simple relative path without traversal")
        source = (folder / code_file).resolve(strict=True)
        if not source.is_file() or not source.is_relative_to(folder):
            raise ValueError(f"{job_id}: code_file must remain inside its job folder")
        competition = str(job.get("competition") or "").strip()
        declaration = str(job.get("declares") or "").strip()
        if not competition or not declaration:
            raise ValueError(f"{job_id}: competition and declares are required")
        pending = {item["id"] for item in server.experiment_tree.pending_declarations(competition)}
        if declaration not in pending:
            raise ValueError(f"{job_id}: declaration is not open in the named experiment tree")
        tree = server.experiment_tree.load(competition)
        if tree.get("forks"):
            raise ValueError(f"{job_id}: experiment tree identity is ambiguous")
        key = server.experiment_tree._slug(competition)
        owners = [directory for directory, document in server.experiment_tree._sibling_trees()
                  if key in (document.get("competitionKeys") or [])]
        if len(owners) > 1:
            raise ValueError(f"{job_id}: experiment alias is claimed by multiple trees")
        tree_path = os.path.normcase(os.path.realpath(server.experiment_tree.tree_path_resolved(competition)))
        declaration_identity = {"tree_path": tree_path, "round": tree.get("currentRound", 1),
                                "declaration": declaration}
        timeout = _integer(job.get("timeout_seconds", 3600), "timeout_seconds", 1, server.MAX_RUN_SECONDS)
        record = {"id": job_id, "folder": str(folder), "account": account,
                  "username": username, "ref": ref, "competition": competition,
                  "declares": declaration, "timeout_seconds": timeout,
                  "accelerator": accelerator, "code_file": code_file,
                  "declaration_identity": declaration_identity,
                  "source_sha256": _sha(source.read_bytes()),
                  "metadata_sha256": _sha(metadata_raw)}
        if accelerator != "none":
            record["wire_accelerator"] = wire
        keys = {"id": job_id, "folder": os.path.normcase(str(folder)),
                "ref": ref.lower(), "declaration": _sha(_canonical(declaration_identity))}
        for field, value in keys.items():
            if value in identities[field]:
                raise ValueError(f"duplicate {field} in batch: {job_id}")
            identities[field].add(value)
        records.append(record)
    classes = {"none" if record["accelerator"] == "none" else "gpu" for record in records}
    manifest = {"schema_version": 1, "max_parallel": workers, "jobs": records,
                "retry_policy": "never automatically resubmit",
                "accelerator": next(iter(classes)) if len(classes) == 1 else "mixed"}
    manifest.update({key: value for key, value in threads.items() if value})
    if "review_workspace" in args:
        workspace = args["review_workspace"]
        if not isinstance(workspace, str) or not Path(workspace).is_absolute():
            raise ValueError("review_workspace must be an absolute workspace path")
        manifest["review_workspace"] = workspace
    return {"manifest": manifest, "plan_sha256": _sha(_canonical(manifest)),
            "network_mutations": 0, "active_account_changed": False,
            "watcher_started": False}


def _paths(server: Any, batch_id: Any) -> tuple[Path, Path]:
    if not isinstance(batch_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", batch_id):
        raise ValueError("batch_id must be a short identifier containing letters, digits, '.', '_' or '-'")
    folder = Path(server._home()) / "kernel-batches" / batch_id
    return folder / "status.json", folder / "events.jsonl"


def _persist(path: Path, state: dict[str, Any]) -> None:
    state["updated_at"] = time.time()
    temporary = path.with_suffix(".json.tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2, ensure_ascii=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _event(path: Path, kind: str, job_id: str = "", **fields: Any) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"at": time.time(), "event": kind, "job_id": job_id, **fields}) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _redact(value: Any, tokens: list[str]) -> Any:
    if isinstance(value, str):
        for token in tokens:
            value = value.replace(token, "[REDACTED]")
        return value
    if isinstance(value, dict):
        return {key: _redact(item, tokens) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact(item, tokens) for item in value]
    return value


def _submit(server: Any, job: dict[str, Any], thread_id: str = "",
            review_thread_id: str = "", review_workspace: str | None = None) -> dict[str, Any]:
    # The worker reads frozen bytes before entering existing launch guards. An unknown
    # network outcome is recorded by _guarded_push; neither layer performs a retry.
    folder = Path(job["folder"])
    source_raw = (folder / job["code_file"]).read_bytes()
    metadata_raw = (folder / "kernel-metadata.json").read_bytes()
    if (_sha(source_raw) != job["source_sha256"]
            or _sha(metadata_raw) != job["metadata_sha256"]):
        raise ValueError("job source or metadata changed after batch preflight")
    # The CLI can spend minutes in live-run checks before reading source. Submit a
    # private snapshot rather than the caller's mutable folder; guard delays cannot
    # change the bytes pinned by the reviewed plan. The Kaggle CLI uploads code_file
    # and metadata; referenced datasets remain explicit metadata references.
    with tempfile.TemporaryDirectory(prefix="ka-kernel-batch-") as staging:
        snapshot = Path(staging)
        source = (snapshot / job["code_file"]).resolve()
        if not source.is_relative_to(snapshot.resolve()):
            raise ValueError("snapshot code_file escaped its staging directory")
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(source_raw)
        (snapshot / "kernel-metadata.json").write_bytes(metadata_raw)
        return server.tool_call("kaggle_kernel_launch", {
            "folder": staging, "account": job["account"],
            "competition": job["competition"], "declares": job["declares"],
            "timeout_seconds": job["timeout_seconds"], "accelerator": job["accelerator"],
            "force": False, "thread_id": thread_id, "review_thread_id": review_thread_id,
            **({"review_workspace": review_workspace} if review_workspace is not None else {}),
        })


def _claim_declarations(server: Any, state: dict[str, Any]) -> None:
    """Refuse reuse through another batch or competition alias before any push."""
    folder = Path(server._home()) / "kernel-batch-declarations"
    folder.mkdir(parents=True, exist_ok=True)
    created = []
    try:
        for job, job_state in zip(state["manifest"]["jobs"], state["jobs"]):
            identity = job["declaration_identity"]
            path = folder / (_sha(_canonical(identity)) + ".json")
            try:
                with path.open("x", encoding="utf-8") as handle:
                    created.append(path)
                    json.dump({"batch_id": state["batch_id"], "job_id": job["id"],
                               "identity": identity, "claimed_at": time.time()}, handle)
                    handle.flush()
                    os.fsync(handle.fileno())
            except FileExistsError:
                raise ValueError("declaration already claimed by a batch; inspect its state, do not resubmit") from None
            job_state["declaration_claim"] = str(path)
    except Exception:
        # No worker exists yet, so these reservations may safely be released. A hard
        # process crash leaves claims in place, conservatively requiring inspection.
        for path in created:
            path.unlink(missing_ok=True)
        raise


def launch(server: Any, args: dict[str, Any]) -> dict[str, Any]:
    checked = plan(server, args)
    if args.get("expected_plan_sha256") != checked["plan_sha256"]:
        raise ValueError("expected_plan_sha256 must match a fresh plan; no job was submitted")
    status_path, events_path = _paths(server, args.get("batch_id"))
    # Directory creation is the cross-process idempotency gate. Never reuse an existing
    # batch, even if it looks incomplete: a dead client may have lost an accepted reply.
    status_path.parent.parent.mkdir(parents=True, exist_ok=True)
    try:
        status_path.parent.mkdir()
    except FileExistsError:
        raise ValueError("batch_id already exists; inspect status and push receipts, never relaunch it") from None
    state = {"schema_version": 1, "batch_id": args["batch_id"], "phase": "submitting",
             "created_at": time.time(), "plan_sha256": checked["plan_sha256"],
             "manifest": checked["manifest"], "watcher_started": False,
             "monitor_targets": [],
             "active_account_changed": False, "jobs": []}
    for job in checked["manifest"]["jobs"]:
        state["jobs"].append({"id": job["id"], "account": job["account"], "ref": job["ref"],
                              "phase": "pending", "retry_allowed": False})
    _persist(status_path, state)
    _event(events_path, "batch_created", plan_sha256=checked["plan_sha256"])
    try:
        _claim_declarations(server, state)
    except Exception:
        state["phase"] = "blocked_before_submission"
        _persist(status_path, state)
        _event(events_path, "declaration_claim_blocked")
        raise
    _persist(status_path, state)
    tokens = [server.credentials.token_for(job["account"])[0] for job in checked["manifest"]["jobs"]]
    with ThreadPoolExecutor(max_workers=checked["manifest"]["max_parallel"]) as pool:
        futures = {}
        for index, job in enumerate(checked["manifest"]["jobs"]):
            state["jobs"][index]["phase"] = "submitting"
            _persist(status_path, state)
            _event(events_path, "submission_started", job["id"], account=job["account"], ref=job["ref"])
            manifest = checked["manifest"]
            futures[pool.submit(_submit, server, job, manifest.get("thread_id", ""),
                                manifest.get("review_thread_id", ""), manifest.get("review_workspace"))] = index
        for future in as_completed(futures):
            index = futures[future]
            job_state = state["jobs"][index]
            try:
                result = _redact(future.result(), tokens)
                submission = result.get("structuredContent") or {}
                phase = "submitted" if (not result.get("isError")
                    and submission.get("submissionStatus") == "submitted") else "needs_inspection"
                job_state.update(phase=phase, result=result)
                if phase == "submitted" and submission.get("canonicalRef"):
                    hook = submission.get("runEvidence") or {}
                    state["watcher_started"] |= bool(hook.get("pid"))
                    job = checked["manifest"]["jobs"][index]
                    state["monitor_targets"].append({"kind": "kaggle",
                        "ref": submission["canonicalRef"], "account": job_state["account"],
                        "version": submission.get("version"), "job_id": job_state["id"],
                        "accelerator": job["accelerator"], "wire_accelerator": job.get("wire_accelerator", "none"),
                        "timeout_seconds": job["timeout_seconds"],
                        "accelerator_readback": submission.get("acceleratorReadback"),
                        "runEvidence": hook})
            except Exception as exc:
                job_state.update(phase="needs_inspection", error=_redact(str(exc), tokens))
            _persist(status_path, state)
            _event(events_path, "submission_finished", job_state["id"], phase=job_state["phase"])
    state["phase"] = "submissions_complete" if all(
        job["phase"] == "submitted" for job in state["jobs"]) else "needs_inspection"
    _persist(status_path, state)
    _event(events_path, "batch_submission_finished", phase=state["phase"])
    return dict(state, status_path=str(status_path), events_path=str(events_path))


def status(server: Any, args: dict[str, Any]) -> dict[str, Any]:
    path, events = _paths(server, args.get("batch_id"))
    if args.get("refresh"):
        raise ValueError("batch status reads persisted submissions only; read cloud status with each job's explicit account")
    state = json.loads(path.read_text(encoding="utf-8"))
    return dict(state, status_path=str(path), events_path=str(events),
                note="submitting after a crash means unknown: inspect push receipts and read remote status by account; do not resubmit")


def tool(server: Any, args: dict[str, Any]) -> dict[str, Any]:
    action = args.get("action", "plan")
    try:
        handler = {"plan": plan, "launch": launch, "status": status}.get(action)
        if handler is None:
            raise ValueError("action must be plan, launch or status")
        result = handler(server, args)
        return {"content": [{"type": "text", "text": json.dumps(result, indent=2)}],
                "structuredContent": result, "isError": False}
    except (ValueError, OSError, server.credentials.AccountError) as exc:
        return server.text_response("kaggle kernel batch " + str(action), 2, "", str(exc))

"""Declared Colab experiments; source snapshots and process ownership stay local.

Only the official CLI transports code to the remote runtime. This module never
imports or executes the user's script on the agent's computer.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid

import credentials
import colab_allocation
import colab_inputs
import experiment_tree
import resource_pool

ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
ACCELERATORS = {"none", "T4", "L4", "G4", "H100", "A100", "v5e1", "v6e1"}
WATCH_OVERHEAD_SECONDS = 900
CLEANUP_SECONDS = 90
ARCHIVE_GRACE_SECONDS = 20
IDENTITY_RECHECK_SECONDS = 45
TERMINAL = {"complete", "error", "timeout", "stopped", "allocation_unknown", "cleanup_unknown",
            "owner_error", "review_archive_error"}


def _save(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    temporary.write_text(json.dumps(value, indent=2), encoding="utf-8")
    temporary.replace(path)


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def jobs_home() -> Path:
    return credentials.home_dir() / "colab" / "experiments"


def job_directory(run_id: str) -> Path:
    if not ID.fullmatch(run_id):
        raise ValueError("Use a nonempty run id containing letters, digits, dot, dash or underscore")
    return jobs_home() / run_id


def _sha(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def _profile_fingerprint(profile: dict) -> str:
    return _sha(json.dumps({key: profile.get(key, "") for key in
        ("name", "id", "credential_file", "config_path", "transport", "distribution",
         "executable", "verified_email", "expected_email", "network_route_spec", "network_route_sha256")}, sort_keys=True).encode())


def _declaration_identity(competition: str, declares: str) -> dict:
    tree = experiment_tree.load(competition)
    identity = experiment_tree.identity(competition)
    if tree.get("forks") or identity.get("forks"):
        raise ValueError("Experiment tree identity is ambiguous; resolve aliases before launch")
    return {"tree_path": os.path.normcase(os.path.realpath(experiment_tree.tree_path_resolved(competition))),
            "round": tree.get("currentRound", 1), "declaration": declares}


def _declaration_path(identity: dict) -> Path:
    # Shared with the Kaggle batch guard: aliases, accounts and providers cannot
    # submit the same declared experiment twice.
    digest = _sha(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode())
    return credentials.home_dir() / "kernel-batch-declarations" / (digest + ".json")


def _owns_declaration(manifest: dict) -> bool:
    path = Path(manifest["declaration_claim"])
    value = _read(path)
    return (value.get("run_id") == manifest["run_id"] and value.get("claim_token") == manifest["claim_token"]
            and value.get("identity") == manifest["declaration_identity"])


def _profile_claims(manifest: dict) -> tuple[Path, dict]:
    import colab_accounts
    path = colab_accounts.home_dir() / "experiments/account-claims" / (manifest["profile_id"] + ".json")
    value = _read(path) if path.exists() else {"schema": 2, "profile_id": manifest["profile_id"], "holders": {}}
    if (value.get("schema") != 2 or value.get("profile_id") != manifest["profile_id"]
            or not isinstance(value.get("holders"), dict)):
        raise ValueError("Legacy or unreadable Colab claim must be inspected; never bypass an unresolved owner")
    return path, value


def _release_claim(manifest: dict, *, final_state: str = "not_submitted", evidence: dict | None = None) -> bool:
    """Release only this admitted owner, under the account mutation lock."""
    import colab_accounts
    claim = Path(manifest["account_claim"])
    with colab_accounts._transaction():
        if not claim.exists():
            return False
        value = _read(claim)
        if any(value.get(key) != manifest.get(key) for key in ("run_id", "profile_id", "claim_token")):
            return False
        sentinel, aggregate = _profile_claims(manifest)
        holder = aggregate["holders"].get(manifest["run_id"])
        if not holder or holder.get("claim_token") != manifest["claim_token"]:
            return False
        if not _owns_declaration(manifest):
            return False
        resource_pool.release(manifest["resource_claim_id"], final_state, manifest["thread_id"],
            evidence=evidence or {"confirmed": True, "source": "owner", "reference": str(claim.parent.parent / manifest["run_id"] / "status.json"),
                "observed_state": "not_submitted", "remote_request_issued": False})
        claim.unlink()
        del aggregate["holders"][manifest["run_id"]]
        if aggregate["holders"]:
            _save(sentinel, aggregate)
        else:
            sentinel.unlink(missing_ok=True)
        if final_state == "not_submitted":
            Path(manifest["declaration_claim"]).unlink()
    return True


def plan(args: dict) -> dict:
    import colab_accounts
    profile = colab_accounts.resolve(str(args.get("account") or ""))
    source = Path(str(args.get("script") or "")).expanduser().resolve()
    if not source.is_file() or source.suffix != ".py":
        raise ValueError("script must name an existing Python file; it will execute only on Colab")
    if source.stat().st_size > 8 * 1024 * 1024:
        raise ValueError("Script exceeds the 8 MiB source limit")
    timeout = args.get("timeout_seconds", 1800)
    if type(timeout) is not int or not 1 <= timeout <= 42300:
        raise ValueError("timeout_seconds must be 1..42300, reserving 900s for monitored setup and cleanup")
    if profile.get("network_route_spec"):
        import colab_network
        route = colab_network.load_spec(profile["network_route_spec"], profile["network_route_sha256"])
        if route["expires_at"] - time.time() < timeout + WATCH_OVERHEAD_SECONDS:
            raise ValueError("Colab route lifetime must cover the full experiment plus900s setup/cleanup reserve")
    if not profile.get("verified_email"):
        raise ValueError("Verify this Colab profile's Google identity before planning an experiment")
    accelerator = str(args.get("accelerator") or "none")
    if accelerator not in ACCELERATORS:
        raise ValueError("Unknown accelerator; no alternative hardware is requested silently")
    competition = str(args.get("competition") or "").strip()
    declares = str(args.get("declares") or "").strip()
    if not competition or not declares:
        raise ValueError("Name the experiment tree and its open declaration")
    if declares not in {item["id"] for item in experiment_tree.pending_declarations(competition)}:
        raise ValueError("declares must be an unsettled declaration in the named experiment tree")
    from tree_integrity import assert_declaration_scope

    assert_declaration_scope(competition, declares)
    arguments = args.get("script_args") or []
    artifacts = args.get("artifacts") or []
    if (not isinstance(arguments, list) or not all(isinstance(item, str) for item in arguments)
            or not isinstance(artifacts, list) or len(artifacts) > 32):
        raise ValueError("script_args must be strings; artifacts is a list of at most 32 remote paths")
    for artifact in artifacts:
        if (not isinstance(artifact, str) or not artifact.startswith("/content/")
                or ".." in artifact.split("/") or "\x00" in artifact):
            raise ValueError("Artifacts must be explicit absolute /content paths without parent traversal")
    keywords = args.get("log_keywords", [])
    if (not isinstance(keywords, list) or len(keywords) > 8
            or any(not isinstance(word, str) or not 1 <= len(word) <= 120 or word != word.strip()
                   or not word.isprintable() for word in keywords)
            or len({word.casefold() for word in keywords}) != len(keywords)):
        raise ValueError("Supply up to eight distinct printable log keywords, each 1..120 characters")
    manifest = {"engine": "colab", "account": profile["name"], "profile_id": profile["id"],
        "verified_email": profile["verified_email"],
        "profile_fingerprint": _profile_fingerprint(profile),
        "network_route_spec": profile.get("network_route_spec", ""),
        "network_route_sha256": profile.get("network_route_sha256", ""),
        "script": str(source), "script_sha256": _sha(source.read_bytes()),
        "script_args": arguments, "competition": competition, "declares": declares,
        "declaration_identity": _declaration_identity(competition, declares),
        "timeout_seconds": timeout, "accelerator": accelerator,
        "high_mem": bool(args.get("high_mem", False)), "artifacts": artifacts,
        "automatic_retries": 0, "local_project_execution": False}
    if keywords:
        manifest["log_keywords"] = keywords
    inputs = colab_inputs.plan_inputs(args.get("inputs", []))
    if inputs:
        manifest["inputs"] = inputs
    frozen = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    return {"manifest": manifest, "plan_sha256": _sha(frozen), "remote_mutations": 0,
            "note": "Planning checks local metadata only; launch verifies the selected Google identity."}


def launch(args: dict) -> dict:
    import colab_accounts
    prepared = plan(args)
    if args.get("expected_plan_sha256") != prepared["plan_sha256"]:
        raise ValueError("Supply the exact plan_sha256; source and profile must remain unchanged")
    run_id = str(args.get("run_id") or "")
    directory = job_directory(run_id)
    manifest = prepared["manifest"]
    watch = args.get("watch")
    if not isinstance(watch, dict):
        raise ValueError("Provide the current-chat stage-watch authorization before background launch")
    keywords = manifest.get("log_keywords", [])
    if keywords and (type(watch.get("max_events", len(keywords) + 2)) is not int
                     or watch.get("max_events", len(keywords) + 2) < len(keywords) + 2):
        raise ValueError("Watch needs a budget of at least the number of log keywords plus two events")
    directory.mkdir(parents=True, exist_ok=False)
    claim_dir = colab_accounts.home_dir() / "experiments" / "account-claims"
    claim_dir.mkdir(parents=True, exist_ok=True)
    claim = claim_dir / (manifest["profile_id"] + "-" + run_id + ".json")
    worker_manifest = {**manifest, "run_id": run_id, "session": "ka-" + uuid.uuid4().hex[:20],
        "plan_sha256": prepared["plan_sha256"], "account_claim": str(claim),
        "claim_token": uuid.uuid4().hex, "event_nonce": uuid.uuid4().hex, "created_at": time.time(),
        "thread_id": str(watch.get("thread_id") or "")}
    declaration = _declaration_path(manifest["declaration_identity"])
    declaration.parent.mkdir(parents=True, exist_ok=True)
    worker_manifest["declaration_claim"] = str(declaration)
    claim_created = False
    declaration_created = False
    try:
        # Account rename/remove and launch admission share one cross-process
        # transaction. No profile can disappear between the check and claim.
        with colab_accounts._transaction() as data:
            current = data["accounts"].get(manifest["account"])
            if (not current or current.get("id") != manifest["profile_id"]
                    or current.get("verified_email") != manifest["verified_email"]
                    or _profile_fingerprint(current) != manifest["profile_fingerprint"]):
                raise ValueError("Colab profile changed before launch admission; replan explicitly")
            sentinel, aggregate = _profile_claims(worker_manifest)
            with declaration.open("x", encoding="utf-8") as stream:
                declaration_created = True
                json.dump({"provider": "colab", "run_id": run_id, "claim_token": worker_manifest["claim_token"],
                    "identity": manifest["declaration_identity"], "claimed_at": time.time(),
                    "preserved_after_remote_attempt": True}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            reservation = resource_pool.admit(provider="colab", account_id=manifest["profile_id"],
                notebook_ref=worker_manifest["session"], run_id=run_id,
                accelerator="cpu" if manifest["accelerator"] == "none" else "tpu" if manifest["accelerator"].startswith("v") else "gpu",
                thread_id=worker_manifest["thread_id"])
            worker_manifest["resource_claim_id"] = reservation["claim"]["id"]
            with claim.open("x", encoding="utf-8") as stream:
                claim_created = True
                json.dump({key: worker_manifest[key] for key in
                    ("run_id", "account", "profile_id", "claim_token", "resource_claim_id", "thread_id")}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            aggregate["holders"][run_id] = {"claim_token": worker_manifest["claim_token"],
                "claim_path": str(claim), "resource_claim_id": worker_manifest["resource_claim_id"]}
            _save(sentinel, aggregate)
    except BaseException as error:
        if declaration_created or "resource_claim_id" in worker_manifest:
            # No worker exists yet. The O_EXCL-created path is still ours even
            # if its initial write or the account-store commit failed.
            with colab_accounts._transaction():
                if "resource_claim_id" in worker_manifest:
                    resource_pool.release(worker_manifest["resource_claim_id"], "not_submitted", worker_manifest["thread_id"],
                        evidence={"confirmed": True, "source": "owner", "reference": str(directory / "status.json"),
                            "observed_state": "not_submitted", "remote_request_issued": False})
                if declaration_created:
                    declaration.unlink(missing_ok=True)
                if claim_created:
                    claim.unlink(missing_ok=True)
                sentinel, aggregate = _profile_claims(worker_manifest)
                holder = aggregate["holders"].get(run_id)
                if holder and holder.get("claim_token") == worker_manifest["claim_token"]:
                    aggregate["holders"].pop(run_id)
                if aggregate["holders"]:
                    _save(sentinel, aggregate)
                else:
                    sentinel.unlink(missing_ok=True)
        _save(directory / "status.json", {"run_id": run_id, "phase": "refused",
            "reason": "Profile admission did not complete; no runtime created", "automatic_retries": 0})
        if isinstance(error, FileExistsError):
            raise ValueError("Run already has an owned or unresolved experiment; inspect it, never force") from error
        raise
    child = None
    try:
        # All pre-gate failures unwind the owned claim. No network occurs here.
        source = directory / "script.py"
        source.write_bytes(Path(manifest["script"]).read_bytes())
        if _sha(source.read_bytes()) != manifest["script_sha256"]:
            raise ValueError("Script changed during snapshot; no runtime was created")
        worker_manifest["frozen_script"] = str(source)
        colab_inputs.snapshot_inputs(directory, manifest.get("inputs", []))
        _save(directory / "manifest.json", worker_manifest)
        _save(directory / "status.json", {"run_id": run_id, "account": manifest["account"],
            "engine": "colab", "phase": "prepared", "local_project_execution": False})
        import stage_watch
        keyword_rules = [{"id": f"keyword_{i}", "path": f"log_keyword_hits.hit_{i}",
                          "equals": True, "event_kind": "stage", "terminal": False}
                         for i in range(1, len(keywords) + 1)]
        config = {"max_events": max(3, len(keywords) + 2), **watch,
            "progress_file": str(directory / "status.json"),
            "reserve_terminal_event": True, "workflow": "colab_review",
            "identity": {"path": "run_id", "equals": run_id},
            "progress_keys": ["phase", "progress_counter"],
            "deadline_seconds": manifest["timeout_seconds"] + WATCH_OVERHEAD_SECONDS,
            "stalled_seconds": max(colab_allocation.CREATE_SECONDS + IDENTITY_RECHECK_SECONDS + colab_allocation.INSPECT_SECONDS,
                                   min(manifest["timeout_seconds"] + 300, 1800)),
            "rules": [{"id": phase, "path": "phase", "equals": phase,
                "event_kind": "complete" if phase == "complete" else "error", "terminal": True}
                for phase in sorted(TERMINAL)] + keyword_rules}
        with (directory / "owner.stdout.log").open("wb") as output, (directory / "owner.stderr.log").open("wb") as error:
            options = ({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt"
                       else {"start_new_session": True})
            child = subprocess.Popen([sys.executable, "-B", str(Path(__file__).with_name("colab_worker.py")),
                str(directory / "manifest.json")], stdin=subprocess.DEVNULL, stdout=output, stderr=error, **options)
        config["watch_pid"] = child.pid
        prepared_watch = stage_watch.prepare("colab-" + run_id, config)
        started_watch = stage_watch.start("colab-" + run_id, prepared_watch["config_sha256"])
        if started_watch.get("started") is not True:
            raise RuntimeError("Independent current-chat watcher did not start; no remote command permitted")
        _save(directory / "owner.json", {"pid": child.pid, "watch": started_watch})
        # The owner cannot issue any remote command until the independent
        # watcher is live and its PID identity has been recorded.
        (directory / "go").write_bytes(b"go")
    except BaseException:
        if not (directory / "go").exists():
            if child is not None:
                try:
                    child.terminate()
                    child.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    child.kill()
                    child.wait(timeout=5)
            released = _release_claim(worker_manifest)
            _save(directory / "status.json", {"run_id": run_id, "phase": "owner_error",
                "account": manifest["account"], "remote_mutations_started": False,
                "claim_released": released})
        raise
    return {"run_id": run_id, "account": manifest["account"], "engine": "colab",
        "phase": "starting", "owner_pid": child.pid, "status_file": str(directory / "status.json"),
        "log_file": str(directory / "execution.log"), "manifest": str(directory / "manifest.json"),
        "stage_watch": started_watch, "local_project_execution": False, "automatic_retries": 0}


def status(run_id: str) -> dict:
    from experiment_run_review import colab_diagnostics

    directory = job_directory(run_id)
    value = _read(directory / "status.json")
    value["status_file"] = str(directory / "status.json")
    if value.get("phase") in TERMINAL:
        value["diagnostics"] = colab_diagnostics(directory, value)
    return value


def logs(run_id: str, max_characters: int = 12000) -> dict:
    if not 1 <= max_characters <= 50000:
        raise ValueError("max_characters must be between 1 and 50000")
    path = job_directory(run_id) / "execution.log"
    if not path.exists():
        return {"run_id": run_id, "text": "", "note": "No remote output captured yet"}
    with path.open("rb") as stream:
        stream.seek(max(0, path.stat().st_size - max_characters * 4))
        text = stream.read().decode("utf-8", errors="replace")[-max_characters:]
    return {"run_id": run_id, "text": text, "log_file": str(path)}


def stop(run_id: str) -> dict:
    directory = job_directory(run_id)
    current = status(run_id)
    if current.get("phase") in TERMINAL:
        return current
    _save(directory / "stop-request.json", {"run_id": run_id, "at": time.time()})
    return {"run_id": run_id, "phase": "stop_requested",
            "note": "The owner stops only this experiment's dedicated Colab runtime."}


def review(run_id: str, action: str, args: dict) -> dict:
    from experiment_run_review import archive_colab, colab_diagnostics, review_workflow

    directory = job_directory(run_id)
    manifest = _read(directory / "manifest.json")
    state = status(run_id)
    if manifest["run_id"] != run_id or state["run_id"] != run_id or state.get("session") != manifest["session"]:
        raise ValueError("Colab run state does not match the immutable manifest identity")
    if action == "sync":
        if state["phase"] not in TERMINAL:
            raise ValueError("Only terminal Colab runs can be added to RSI review")
        state["phase"] = state.get("evidence_phase", state["phase"])
        archive_colab(directory, manifest, state)
        action = "status"
    if action == "claim":
        from stage_watch import status as watch_status

        watch = watch_status("colab-" + run_id)
        event = watch["state"]["events"].get(args["event_id"], {})
        terminal_phase = state["phase"]
        if (watch["thread_id"] != manifest["thread_id"] or terminal_phase not in TERMINAL
                or event.get("reason") != "rule_" + terminal_phase
                or event.get("status") not in {"dispatching", "accepted", "duplicate"}):
            raise ValueError("Audit claim requires the exact terminal event for this run and chat")
    result = review_workflow(manifest["competition"], f'colab/{manifest["session"]}', action, args)
    if action == "status" and state["phase"] in TERMINAL:
        result["diagnostics"] = colab_diagnostics(directory, state, result.get("evidenceFiles", {}))
    return result

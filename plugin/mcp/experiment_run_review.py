"""Durable provider run evidence and review decisions in the RSI tree directory."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import uuid

import experiment_tree


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _record_once(path: Path, value: dict) -> None:
    if path.exists():
        if _read(path) != value:
            raise ValueError("The workflow record already exists with different contents")
        return
    temporary = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(value, indent=2, allow_nan=False), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _root(competition: str) -> Path:
    return Path(experiment_tree.tree_path_resolved(competition)).parent / "run-evidence"


def colab_diagnostics(directory: Path, state: dict, evidence_files: dict | None = None) -> dict:
    """Read terminal facts from native receipts without publishing command output or changing the archive."""
    unreadable = []

    def receipt(name):
        if evidence_files is not None and name not in evidence_files:
            return {}
        path = directory / name
        try:
            raw = path.read_bytes()
            if evidence_files is not None and hashlib.sha256(raw).hexdigest() != evidence_files[name]["sha256"]:
                raise ValueError("Archived receipt changed")
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError("Unexpected receipt format")
            return value
        except FileNotFoundError:
            if evidence_files is not None:
                unreadable.append(name)
        except (OSError, ValueError, KeyError, TypeError):
            unreadable.append(name)
        return {}

    result = {"failure_stages": []}
    if state.get("failure_type"):
        result["owner_exception"] = {"phase": state.get("failure_phase"), "type": state["failure_type"]}
    allocation = receipt("allocation-receipt.json")
    intent = receipt("allocation-intent.json")
    observed = receipt("allocation-observation.json")
    observation_status = None
    if observed:
        keys = ("run_id", "session", "notebook_id", "profile_id", "profile_fingerprint")
        if (intent and observed.get("run_id") == state.get("run_id") and observed.get("session") == state.get("session")
                and all(intent.get(k) is not None and observed.get(k) == intent[k] for k in keys)):
            observation_status = observed.get("status")
        else:
            unreadable.append("allocation-observation.json")
    if allocation:
        result["allocation"] = {"exit_code": allocation.get("exit_code"),
                                "receipt": str(directory / "allocation-receipt.json")}
        if observation_status:
            result["allocation"].update(observation=observation_status,
                observation_receipt=str(directory / "allocation-observation.json"))
        if "capacity_released" in state:
            result["allocation"]["capacity_released"] = state["capacity_released"]
    if state.get("phase") == "allocation_unknown" or (allocation and allocation.get("exit_code") != 0 and observation_status != "owned"):
        result["failure_stages"].append("allocation")
    inputs = receipt("input-receipts.json")
    if inputs:
        rows = inputs.get("files", [])
        if (inputs.get("run_id") != state.get("run_id") or inputs.get("session") != state.get("session") or
                not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows)):
            unreadable.append("input-receipts.json")
        else:
            result["inputs"] = {"files": [{k: row[k] for k in ("remote", "expected_bytes", "expected_sha256",
                "bytes", "sha256", "verified", "exit_code", "http_status", "observed_bytes", "observed_sha256")
                if k in row} for row in rows], "receipt": str(directory / "input-receipts.json")}
            if any(row.get("verified") is not True for row in rows):
                result["failure_stages"].append("staging_inputs")
    execution = receipt("execution-receipt.json")
    if execution:
        markers = execution.get("remote_terminal", [])
        terminal = markers[0] if (not execution.get("terminal_invalid") and isinstance(markers, list) and len(markers) == 1
                                  and isinstance(markers[0], dict) and markers[0].get("run_id") == state["run_id"]) else {}
        code = execution.get("cli_exit_code")
        result["execution"] = {"cli_exit_code": code, "remote_phase": terminal.get("phase"),
                               "remote_exit_code": terminal.get("exit_code"), "timed_out": terminal.get("timed_out"),
                               "receipt": str(directory / "execution-receipt.json")}
        if execution.get("failure_type"):
            result["execution"]["failure_type"] = execution["failure_type"]
        if code != 0 or terminal.get("phase") != "complete":
            result["failure_stages"].append("execution")
    artifacts = receipt("artifact-receipts.json")
    if artifacts:
        raw_items = artifacts.get("files")
        if not isinstance(raw_items, list) or not all(isinstance(row, dict) for row in raw_items):
            unreadable.append("artifact-receipts.json")
            raw_items = []
        items = [{k: row[k] for k in ("remote", "local", "exit_code", "failure_type") if k in row} for row in raw_items]
        # Older owners wrote this receipt only after all requests returned.
        expected = artifacts.get("expected_count", len(items))
        received = sum(item.get("exit_code") == 0 for item in items)
        result["collection"] = {"expected": expected, "attempted": len(items), "cli_succeeded": received,
                                "files": items, "receipt": str(directory / "artifact-receipts.json")}
        if received != expected:
            result["failure_stages"].append("collection")
    elif state.get("failure_phase") == "collecting":
        result["failure_stages"].append("collection")
    stop = receipt("cleanup.json")
    stop_name = "cleanup.json"
    if not stop:
        stop = receipt("watchdog-stop.json")
        stop_name = "watchdog-stop.json"
    if stop:
        result["cleanup"] = {"exit_code": stop.get("exit_code"),
                             "official_stop_confirmed": stop.get("official_stop_confirmed"),
                             "receipt": str(directory / stop_name)}
        if "allocation_still_unknown" in stop:
            result["cleanup"]["allocation_still_unknown"] = stop["allocation_still_unknown"]
        if "stop_attempted" in stop:
            result["cleanup"]["stop_attempted"] = stop["stop_attempted"]
        if "current_occupancy" in stop:
            result["cleanup"]["current_occupancy"] = stop["current_occupancy"]
        if stop.get("failure_type"):
            result["cleanup"]["failure_type"] = stop["failure_type"]
    phase = state.get("phase")
    if phase == "cleanup_unknown" or (stop and stop.get("stop_attempted") is not False and
                                      stop.get("official_stop_confirmed") is not True):
        result["failure_stages"].append("cleanup")
    if state.get("failure_phase") and not result["failure_stages"]:
        result["failure_stages"].append(state["failure_phase"])
    if phase == "review_archive_error":
        result["failure_stages"].append("review_archive")
    if unreadable:
        result["unreadable_receipts"] = unreadable
    if (directory / "execution.log").is_file():
        result["execution_log"] = str(directory / "execution.log")
    return result


def archive_colab(directory: Path, manifest: dict, state: dict) -> Path:
    """Index collected artifacts and exact terminal facts before notifying the chat."""
    competition = manifest["competition"]
    ref = f'colab/{manifest["session"]}'
    target = _root(competition) / hashlib.sha256(ref.encode()).hexdigest()[:24]
    files = {}
    for name in ("manifest.json", "allocation-intent.json", "allocation-receipt.json", "allocation-observation.json",
                 "hardware-verification.json", "input-receipts.json",
                 "execution-receipt.json", "artifact-receipts.json", "cleanup.json", "watchdog-stop.json"):
        path = directory / name
        if path.is_file():
            files[name] = {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    receipt = {"provider": "colab", "competition": competition, "declaration": manifest["declares"],
               "account": manifest["account"], "accountId": manifest["profile_id"], "ref": ref,
               "runId": manifest["run_id"], "session": manifest["session"], "threadId": manifest["thread_id"],
               "sourceSha256": manifest["script_sha256"], "planSha256": manifest["plan_sha256"],
               "acceptedAt": manifest["created_at"], "evidenceDirectory": str(directory)}
    phase = state["phase"]
    outcomes = {"complete": "success", "error": "error", "timeout": "timeout", "stopped": "interrupted"}
    progress = {"phase": phase, "outcome": outcomes.get(phase, "unverified"),
                "hardwareVerified": state.get("hardware_verified", False),
                "cleanupConfirmed": state.get("cleanup_confirmed", False),
                "logKeywordHits": state.get("log_keyword_hits", {}), "evidenceFiles": files}
    with experiment_tree.tree_lock(competition):
        target.mkdir(parents=True, exist_ok=True)
        _record_once(target / "progress.json", progress)
        _record_once(target / "receipt.json", receipt)
    return target / "progress.json"


def _resume_state(receipt_path: Path, row: dict) -> dict | None:
    """Disclose an explicit recovery watcher, whose state lives outside run-evidence."""
    try:
        import run_resume

        inspected = run_resume.inspect_run(receipt_path, account=row.get("account"))
    except (ImportError, OSError, ValueError):
        # A receipt the recovery path cannot inspect, such as one frozen without a kernel id,
        # still belongs in the evidence list. It simply has no resume disclosure.
        return None
    state = inspected.get("state") or {}
    if not state:
        return None
    observation = state.get("observation") or {}
    return {
        "phase": inspected.get("phase"),
        "monitorDeadline": state.get("monitor_deadline"),
        "observedStatus": observation.get("status"),
        "observedAt": observation.get("checked_at"),
        "nextObservationAt": state.get("next_observation_at"),
        "statePath": inspected.get("state_path"),
        "note": (
            "This run is also under an explicit recovery watcher whose state lives outside "
            "run-evidence. phase, deadline and effectiveDeadline above describe the original "
            "observer only; while this phase is monitoring the run IS being watched."
        ),
    }


def _recovery_refusal(receipt_path: Path, row: dict) -> dict | None:
    """Disclose a receipt the recovery path refuses outright, so it is not discovered late.

    Measured on a live queued run: a receipt frozen without a stable kernel ID is refused by
    run_resume with "Registered Kaggle receipt lacks its stable kernel ID", while the evidence
    row showed kernelId null and nothing else - so the run read as watchable until the moment
    recovery was needed. The refusal text is matched exactly, so this discloses what recovery
    actually refuses and stays silent if that refusal ever changes.
    """
    try:
        import run_resume

        run_resume.inspect_run(receipt_path, account=row.get("account"))
    except (ImportError, OSError):
        return None
    except ValueError as exc:
        if str(exc) != "Registered Kaggle receipt lacks its stable kernel ID":
            return None
        return {
            "available": False,
            "note": (
                "The recovery path refuses this receipt: it carries no stable kernel ID, so no "
                "recovery watcher can ever be attached to it. If its observer stops, this run "
                "can only be closed by hand - read the provider log for the exact version, "
                "settle the declaration and release the pool claim."
            ),
        }
    return None


def evidence(competition: str) -> list[dict]:
    entries = []
    for receipt_path in _root(competition).glob("*/receipt.json"):
        directory = receipt_path.parent
        try:
            progress = directory / "progress.json"
            row = {**_read(receipt_path), **(_read(progress) if progress.exists() else {"phase": "registered"}),
                   "progressPath": str(progress)}
            for key, name in (("audit", "audit.json"), ("reviewDecision", "review-decision.json"),
                              ("followup", "followup.json"), ("reviewWatch", "review-watch.json"),
                              ("topicExperienceRequest", "topic-experience-request.json")):
                path = directory / name
                if path.exists():
                    row[key] = _read(path)
            row["auditState"] = ("completed" if "reviewDecision" in row else "in_progress" if "audit" in row
                                 else "pending" if row.get("outcome") else "waiting")
            hold_path = directory / "queue-hold.json"
            if hold_path.exists():
                try:
                    hold = _read(hold_path)
                except (OSError, ValueError):
                    hold = None
                held = hold.get("deadline") if isinstance(hold, dict) else None
                current = row.get("deadline")
                if (isinstance(hold, dict) and hold.get("ref") == row.get("ref")
                        and isinstance(held, (int, float)) and not isinstance(held, bool)
                        and isinstance(current, (int, float)) and not isinstance(current, bool)
                        and held > current):
                    row["queueHoldDeadline"] = held
                    row["effectiveDeadline"] = held
                    row["deadlineNote"] = (
                        "deadline is the original watch deadline written into the push "
                        "receipt. While the platform held this submission queued, the "
                        "observer extended its own deadline and recorded each extension "
                        "in queue-hold.json; effectiveDeadline is that bounded hold. "
                        "Compare it with the current time: a hold in the past means the "
                        "watch has ended."
                    )
            resume = _resume_state(receipt_path, row)
            if resume:
                row["resume"] = resume
            else:
                refusal = _recovery_refusal(receipt_path, row)
                if refusal:
                    row["recovery"] = refusal
        except (OSError, ValueError):
            continue
        entries.append(row)
    entries.sort(key=lambda row: row["acceptedAt"], reverse=True)
    for row in entries:
        followup = row.get("followup")
        if followup:
            children = [child for child in entries if child["declaration"] == followup["declaration"]]
            followup["acceptedRefs"] = [child["ref"] for child in children]
            decision = children[0].get("reviewDecision", {}).get("decision") if children else None
            followup["state"] = {"accepted": "verified", "needs_changes": "changes_requested",
                                 "blocked": "blocked"}.get(decision, "verification_submitted" if children
                                                            else "ready_for_verification")
    return entries


def review_workflow(competition: str, ref: str, action: str, args: dict) -> dict:
    with experiment_tree.tree_lock(competition):
        entries = evidence(competition)
        run = next((row for row in entries if row["ref"] == ref), None)
        if run is None:
            raise ValueError("No RSI receipt for that exact run")
        if action == "status":
            return run
        directory = Path(run["progressPath"]).parent
        if action == "claim":
            event_id = args["event_id"]
            if not run.get("outcome") or not re.fullmatch(r"[a-f0-9]{64}", event_id):
                raise ValueError("Audit claim requires a terminal outcome and an exact event ID")
            if run["auditState"] != "pending":
                return {**run, "claimed": False}
            audit = {"eventId": event_id, "assignedTo": args["assigned_to"]}
            _record_once(directory / "audit.json", audit)
            return {**run, "audit": audit, "auditState": "in_progress", "claimed": True}
        if action == "record":
            decision = args["decision"]
            fields = {key: str(args.get(key) or "").strip() for key in ("summary", "acceptance", "reviewer")}
            if not run.get("outcome") or decision not in {"accepted", "needs_changes", "blocked"}:
                raise ValueError("Review requires a recorded outcome and a valid decision")
            if not all(fields.values()):
                raise ValueError("Review requires a reviewer, findings and acceptance criteria")
            if decision == "accepted" and run["outcome"] != "success":
                raise ValueError("A failed, interrupted or unverified run cannot close the workflow")
            _record_once(directory / "review-decision.json", {"decision": decision, **fields})
            import topic_skills
            topic_skills.review_request(competition, ref)
            import public_skill_sources
            public_skill_sources.workflow_event('review-completed', offline=True)
            import team_relay
            team_relay.checkpoint(competition)
        elif action == "bind":
            if run.get("reviewDecision", {}).get("decision") != "needs_changes":
                raise ValueError("Only a review requesting changes can bind another declaration")
            declaration = args["next_declaration"]
            nodes = experiment_tree._current(experiment_tree.load(competition)).get("nodes") or {}
            if declaration == run["declaration"] or not experiment_tree.is_planned(nodes.get(declaration) or {}):
                raise ValueError("Bind a distinct, already declared RSI experiment")
            if any(other["ref"] != ref and other.get("followup", {}).get("declaration") == declaration
                   for other in entries):
                raise ValueError("That declaration already follows another reviewed run")
            _record_once(directory / "followup.json", {"declaration": declaration})
        else:
            raise ValueError("Unknown review action")
        return next(row for row in evidence(competition) if row["ref"] == ref)

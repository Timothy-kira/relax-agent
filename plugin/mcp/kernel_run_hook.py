"""Link accepted Kaggle submissions to durable, unreviewed RSI run evidence."""

from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from types import SimpleNamespace
import uuid

import experiment_tree
from background_process import background_session, hidden_window
from kernel_log_follow import LogFollow


TERMINAL = {"complete", "error", "cancelled", "canceled", "cancel_acknowledged"}
STATUS = re.compile(r'has status ["\'](?:KernelWorkerStatus\.)?(in queue|\w+)', re.I)
NAME = re.compile(r"[A-Za-z0-9_.-]{1,120}")

# A queued submission has not started its run clock, so the watcher deadline - the run
# timeout plus a grace - must not expire while the platform is still holding it. Without
# this a submission that waits in the queue longer than its own timeout is abandoned with
# outcome "unverified" while it is still queued and will still run. The allowance is
# bounded by the platform maximum run window so a forgotten queue entry cannot keep an
# observer alive forever.
QUEUED = {"queued", "pending", "in queue"}
STARTED = {"running", "starting", "initializing"}
QUEUE_HOLD_SECONDS = 900
QUEUE_ALLOWANCE_SECONDS = 43200


def _save(path: Path, data: dict) -> None:
    temporary = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(data, indent=2, allow_nan=False), encoding="utf-8")
        from stage_watch import replace_atomic

        replace_atomic(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _resolve_kernel_id(ref: str, account: str) -> int | None:
    """Best effort: the stable kernel id the provider holds for this notebook.

    A first push can answer without one, and run_resume refuses a receipt that has none, so
    that run could never be recovered. A failed read is not an error here: the receipt keeps
    the kernelId it was given, which is exactly what happened before this helper existed.
    """
    try:
        import kaggle_server as server

        token = server._push_token(account)
        if not token:
            return None
        metadata = server._kernel_metadata(ref, token, time.monotonic() + 20)
    except Exception:
        return None
    kernel_id = metadata.get("id")
    return kernel_id if type(kernel_id) is int and kernel_id > 0 else None


def _root(competition: str) -> Path:
    return Path(experiment_tree.tree_path_resolved(competition)).parent / "run-evidence"


def evidence(competition: str) -> list[dict]:
    from experiment_run_review import evidence as read_evidence

    return read_evidence(competition)


def review_workflow(competition: str, ref: str, action: str, args: dict) -> dict:
    from experiment_run_review import review_workflow as review_run

    return review_run(competition, ref, action, args)


def register(competition: str, declaration: str, account: str, submission: dict,
             timeout: int, monitor: bool, review_thread: str = "", review_workspace: str | None = None) -> dict:
    ref, version = submission.get("canonicalRef"), submission.get("version")
    if (submission.get("submissionStatus") != "submitted" or type(version) is not int or version < 1
            or not isinstance(ref, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", ref)):
        raise ValueError("Run evidence requires an accepted canonical Kaggle ref and version")
    exact = f"{ref}/{version}"
    directory = _root(competition) / hashlib.sha256(exact.lower().encode()).hexdigest()[:24]
    directory.mkdir(parents=True, exist_ok=True)
    manifest = directory / "receipt.json"
    progress = directory / "progress.json"
    kernel_id = submission.get("kernelId")
    if type(kernel_id) is not int or kernel_id <= 0:
        # A first push can answer without a kernel id, and recovery refuses a receipt that has
        # none. Resolve it once here, best effort: a failed read leaves the receipt exactly as
        # it would have been.
        kernel_id = _resolve_kernel_id(ref, account)
    receipt = {"competition": competition, "declaration": declaration, "account": account, "ref": exact,
               "kernelId": kernel_id, "pushReceipt": submission.get("receiptPath"),
               "pushReceiptArchive": submission.get("archivedReceipt"),
               "acceptedAt": time.time(), "deadline": time.time() + max(300, timeout) + 900}
    # An exclusive claim keeps two callers from owning the same provider version.
    try:
        claim = (directory / "registration").open("x", encoding="ascii")
    except FileExistsError:
        if manifest.exists():
            bound = _read(manifest)
            if any(bound[key] != receipt[key] for key in ("ref", "account", "declaration")):
                raise ValueError("This provider version is already bound to another experiment or account")
        return {"phase": "already_registered", "progressPath": str(progress)}
    with claim:
        _save(manifest, receipt)
        phase = "starting" if monitor and account else "external_monitor" if not monitor else "account_required"
        _save(progress, {"phase": phase, "ref": exact})
        if phase != "starting":
            return {"phase": phase, "progressPath": str(progress)}
        # The review watch is deliberately NOT bound to the observer's PID. stage_watch already
        # notices a dead observer from observer-identity.json and drives recover_terminal from
        # there, so recovery never depended on the PID. Binding it as well stores a
        # process_identity that turns the observer's death into a terminal
        # 'watched_process_dead_or_reused' event: an observer that dies while the run is still
        # queued would close the review as blocked, and the real terminal review would never be
        # delivered when the run later completes. The spawn block and the failure handling below
        # are unchanged.
        try:
            with (directory / "owner.log").open("a", encoding="utf-8") as output:
                child = subprocess.Popen([sys.executable, "-B", __file__, str(directory)],
                                         stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                         **background_session())
        except OSError as exc:
            _save(progress, {"ref": exact, "phase": "observer_error", "outcome": "unverified",
                             "error": type(exc).__name__})
            raise
        review = {}
        if review_thread:
            try:
                review = _start_review(directory, receipt, review_thread, review_workspace)
            except (OSError, ValueError) as exc:
                review = {"started": False, "error": type(exc).__name__}
            _save(directory / "review-watch.json", review)
    return {"phase": phase, "progressPath": str(progress), "pid": child.pid, "reviewWatch": review}


def _start_review(directory: Path, receipt: dict, thread: str, workspace: str | None = None) -> dict:
    import stage_watch

    progress = str(directory / "progress.json")
    authorization = directory / "review-authorization.json"
    _save(authorization, {"authorized": True, "thread_id": thread, "allowed_thread_id": thread,
                          "allowed_progress_files": [progress],
                          **({"workspace": workspace} if workspace is not None else {}),
                          "user_request": "Trigger independent review of this run in the named current chat.",
                          "authorization_source": "Explicit review_thread_id on the authorized launch."})
    watch_id = "kernel-review-" + hashlib.sha256(str(directory).encode()).hexdigest()[:24]
    prepared = stage_watch.prepare(watch_id, {
        "thread_id": thread, "authorization_receipt": str(authorization), "progress_file": progress,
        "purpose": "independent_run_review",
        "identity": {"path": "ref", "equals": receipt["ref"]}, "interval_seconds": 15,
        # The observer now holds its deadline while the platform holds the submission, so the
        # review watch has to be given the same window or it expires during the queue and the
        # terminal outcome is never delivered. A queued run keeps publishing progress, so the
        # stall rule does not fire early, and the terminal rule closes the watch as soon as the
        # outcome appears - so this widens the upper bound, not the normal lifetime.
        "deadline_seconds": QUEUE_ALLOWANCE_SECONDS,
        "stalled_seconds": 1800, "max_events": 2,
        "progress_keys": ["phase", "cloudStatus", "logCharacters", "checkedAt"],
        # No PID binding here on purpose: see the note in register().
        "rules": [{"id": "review-" + outcome, "path": "outcome", "equals": outcome,
                   "event_kind": kind, "terminal": True}
                  for outcome, kind in (("success", "complete"), ("failure", "error"),
                                        ("interrupted", "error"), ("unverified", "blocked"))],
    })
    return stage_watch.start(watch_id, prepared["config_sha256"])


def summarize(logs: str) -> dict:
    stages, metrics = {}, {}
    nonzero_events = []
    stage_positions = {}
    stage_count = 0
    last_stage_position = -1
    result_outcome, result_metrics, result_position = None, {}, -1
    for position, line in enumerate(logs.splitlines()):
        marker = "KAGGLE_RESULT "
        if line.startswith(marker):
            # A malformed or incomplete final result must not inherit an earlier success.
            result_outcome, result_metrics, result_position = None, {}, position
        candidate = line.removeprefix(marker) if line.startswith(marker) else line
        if not candidate.startswith("{"):
            continue
        try:
            row = json.loads(candidate)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        stage, code = row.get("stage"), row.get("returncode")
        if isinstance(stage, str) and NAME.fullmatch(stage) and type(code) is int:
            stage_count += 1
            last_stage_position = position
            if code and len(nonzero_events) < 512:
                nonzero_events.append({"stage": stage, "returncode": code})
            if stage in stages or len(stages) < 512:
                stages[stage] = code
                stage_positions[stage] = position
        reported = row.get("metrics")
        if line.startswith(marker) and isinstance(reported, dict):
            result_outcome = row.get("outcome")
            for key, value in reported.items():
                if (NAME.fullmatch(key) and type(value) in (int, float)
                        and abs(value) <= 1e300 and math.isfinite(value)
                        and (key in metrics or len(metrics) < 64)):
                    metrics[key] = value
                    result_metrics[key] = value
    counters = ("pytest_passed", "pytest_failed", "pytest_errors", "pytest_skipped", "pytest_stages")
    rechecked = (nonzero_events == [{"stage": "format-all-files", "returncode": 1}]
                 and stages.get("verify-formatted-all-files") == 0
                 and stage_positions.get("verify-formatted-all-files", -1) > stage_positions.get("format-all-files", -1) >= 0
                 and result_position > last_stage_position and stage_count <= 512
                 and result_outcome == "success"
                 and all(type(result_metrics.get(key)) is int for key in counters)
                 and result_metrics["pytest_passed"] > 0 and result_metrics["pytest_stages"] > 0
                 and all(result_metrics[key] == 0 for key in ("pytest_failed", "pytest_errors", "pytest_skipped")))
    completion = ({"kind": "autoformat-rechecked/v1", "firstFormatReturncode": 1,
                   "verificationStage": "verify-formatted-all-files", "verificationReturncode": 0,
                   "reportedOutcome": "success", "reportedMetrics": result_metrics}
                  if rechecked else None)
    return {"completedStages": len(stages), "failedStages": {k: v for k, v in stages.items() if v},
            "nonzeroStageEvents": nonzero_events, "completionEvidence": completion,
            "reportedMetrics": metrics, "review": "pending"}


def _outcome(status: str, summary: dict) -> str:
    if status == "complete":
        failed = bool(summary["failedStages"] or summary.get("nonzeroStageEvents"))
        return "failure" if failed and not summary.get("completionEvidence") else "success"
    if status == "error":
        return "failure"
    return "interrupted" if status in TERMINAL else "unverified"


def record_external(progress: Path, ref: str, account: str, status: str, log_path: Path) -> None:  # noqa: KA-uncalled
    receipt = _read(progress.with_name("receipt.json"))
    previous = _read(progress)
    if (receipt["ref"], receipt["account"], previous["phase"]) != (ref, account, "external_monitor"):
        raise ValueError("External observer does not own this RSI run")
    logs = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
    summary = summarize(logs)
    _save(progress, {"ref": ref, "phase": "terminal" if status in TERMINAL else "observer_error",
                     "cloudStatus": status, "outcome": _outcome(status, summary),
                     "logPath": str(log_path) if logs else None, **summary})


@contextmanager
def _owned(command, _gate, **options):
    child = subprocess.Popen(command, **hidden_window(), **options)
    try:
        yield SimpleNamespace(process=child)
    finally:
        if child.poll() is None:
            child.kill()
        child.wait()


def recover_terminal(progress: Path, expected_ref: str) -> dict | None:
    """Reconcile a stopped observer against its exact Kaggle receipt."""
    receipt = _read(progress.with_name("receipt.json"))
    if receipt["ref"] != expected_ref or not receipt["account"]:
        raise ValueError("Recovery receipt does not match the authorized run")
    previous = _read(progress)
    if previous["ref"] != expected_ref:
        raise ValueError("Recovery progress does not match the authorized run")
    if previous["phase"] == "terminal":
        log_path = progress.with_name("kernel.log")
        if (previous.get("cloudStatus") == "complete" and previous.get("outcome") == "failure"
                and log_path.is_file() and not log_path.is_symlink()):
            raw_log = log_path.read_bytes()
            summary = summarize(raw_log.decode("utf-8"))
            if summary["completionEvidence"] and _outcome("complete", summary) == "success":
                original = progress.read_bytes()
                if json.loads(original) != previous:
                    raise ValueError("Terminal projection changed during reconciliation")
                original_sha = hashlib.sha256(original).hexdigest()
                history = progress.parent / "projection-history"
                history.mkdir(exist_ok=True)
                snapshot = history / ("before-autoformat-" + original_sha + ".json")
                if snapshot.exists():
                    if snapshot.read_bytes() != original:
                        raise ValueError("Terminal projection history checksum mismatch")
                else:
                    temporary = snapshot.with_suffix("." + uuid.uuid4().hex + ".tmp")
                    try:
                        temporary.write_bytes(original)
                        os.replace(temporary, snapshot)
                    finally:
                        temporary.unlink(missing_ok=True)
                state = {**previous, **summary, "outcome": "success", "checkedAt": time.time(),
                         "reconciledProjection": {"reason": "autoformat-rechecked/v1",
                            "previousProjectionPath": str(snapshot), "previousProjectionSha256": original_sha,
                            "logSha256": hashlib.sha256(raw_log).hexdigest()}}
                _save(progress, state)
                return state
        return previous
    import kaggle_server as server

    code, output, _ = server.run_kaggle(["kernels", "status", expected_ref], receipt["account"],
                                       _stream_seconds=25)
    match = STATUS.search(output) if code == 0 else None
    status = match[1].lower() if match else "unknown"
    if status not in TERMINAL:
        return None
    code, final, _ = server.run_kaggle(["kernels", "logs", expected_ref], receipt["account"],
                                      _stream_seconds=40)
    log_path = progress.with_name("kernel.log")
    if code == 0 and final.strip():
        logs = _plain_log(final)
        log_path.write_text(logs, encoding="utf-8")
    else:
        logs = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
    if status == "complete" and not logs.strip():
        # No log means no evidence. summarize("") reports no failed stage, so _outcome
        # would call a cloud-complete run a success, and writing that projection would
        # freeze the directory: recovering a terminal projection only echoes it. Refuse
        # instead, so a transient log read failure stays retryable.
        return None
    summary = summarize(logs)
    state = {**previous, **summary, "phase": "terminal", "cloudStatus": status,
             "outcome": _outcome(status, summary), "streamActive": False, "checkedAt": time.time(),
             "logCharacters": len(logs), "logPath": str(log_path) if logs else None,
             "recoveredVia": "exact-provider-terminal-query"}
    _save(progress, state)
    return state


def _queued_hold_needed(directory: Path, receipt: dict) -> bool:
    """True when this directory's own durable record shows the run still queued under watch."""
    if time.time() < receipt["deadline"]:
        return False
    for name in ("queue-hold.json", "progress.json"):
        try:
            record = _read(directory / name)
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict) or record.get("ref") != receipt["ref"]:
            continue
        if name == "queue-hold.json":
            return True
        if record.get("phase") == "watching" and str(record.get("cloudStatus") or "").lower() in QUEUED:
            return True
    return False


def observe(directory: Path) -> None:
    import kaggle_server as server
    from stage_watch import process_identity

    receipt = _read(directory / "receipt.json")
    # Read the durable queue evidence before publish() overwrites progress.json below.
    resume_hold = _queued_hold_needed(directory, receipt)
    owner = process_identity(os.getpid())
    if owner and owner.get("status") == "live":
        _save(directory / "observer-identity.json", {**owner, "ref": receipt["ref"]})
    progress = directory / "progress.json"
    log_path = directory / "kernel.log"
    follow = None
    status = "unknown"
    logs = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
    outcome = ""
    summary = summarize(logs)

    def publish(phase: str, active: bool, **extra) -> None:
        _save(progress, {"ref": receipt["ref"], "phase": phase, "cloudStatus": status,
                         "declaration": receipt["declaration"], "competition": receipt["competition"],
                         "outcome": outcome, "streamActive": active, "checkedAt": time.time(),
                         "logCharacters": len(logs), "logPath": str(log_path) if logs else None,
                         **summary, **extra})
    try:
        follow = LogFollow(receipt["ref"], receipt["account"], directory, _owned)
        publish('watching', True)
        import public_skill_sources
        public_skill_sources.workflow_event('workflow-start')
        next_status = 0.0
        phase = "watching"
        misses = 0
        accepted_at = receipt.get("acceptedAt")
        run_timeout = (max(300, int(receipt["deadline"] - accepted_at - 900))
                       if type(accepted_at) in (int, float) else None)
        queue_allowance_end = (accepted_at + QUEUE_ALLOWANCE_SECONDS
                               if run_timeout is not None else receipt["deadline"])
        started = False
        confirmed_queue = resume_hold
        if resume_hold:
            # The queue hold only ever lived in the previous observer's memory, so a receipt
            # whose deadline has passed ends this loop before the first status poll and the run
            # is frozen as unverified while the platform is still holding it. Re-establish the
            # same bounded hold when this directory's own record says the run was still being
            # watched in the queue; the first poll below confirms it against the provider.
            held = min(time.time() + QUEUE_HOLD_SECONDS, queue_allowance_end)
            if held > receipt["deadline"]:
                receipt["deadline"] = held
                # Persist it now: publish() below rewrites progress.json with the status this
                # process has not polled yet, so the record that justified the hold would
                # otherwise disappear before the first poll confirms it.
                _save(directory / "queue-hold.json",
                      {"ref": receipt["ref"], "deadline": held, "at": time.time(), "resumed": True})
        while time.time() < receipt["deadline"]:
            snapshot, active = follow.read()
            if snapshot != logs and (not logs or snapshot.startswith(logs)):
                logs = snapshot
                log_path.write_text(logs, encoding="utf-8")
                summary = summarize(logs)
            if time.monotonic() >= next_status:
                code, output, _ = server.run_kaggle(["kernels", "status", receipt["ref"]],
                                                     receipt["account"])
                match = STATUS.search(output) if code == 0 else None
                misses = 0 if match else misses + 1
                status = match[1].lower() if match else "unknown"
                next_status = time.monotonic() + 180
                if status in QUEUED and not started:
                    confirmed_queue = True
                    held = min(time.time() + QUEUE_HOLD_SECONDS, queue_allowance_end)
                    if held > receipt["deadline"]:
                        receipt["deadline"] = held
                        _save(directory / "queue-hold.json",
                              {"ref": receipt["ref"], "deadline": held, "at": time.time()})
                elif status in STARTED and not started:
                    started = True
                    confirmed_queue = False
                    # The stream endpoint answers 500 while the platform holds the submission,
                    # so the reconnect budget is normally spent before the run prints a line.
                    # Starting the run is the one moment that deserves a fresh budget.
                    follow.renew()
                    if run_timeout is not None:
                        receipt["deadline"] = max(receipt["deadline"], time.time() + run_timeout + 900)
                if status in TERMINAL:
                    code, final, _ = server.run_kaggle(["kernels", "logs", receipt["ref"]],
                                                       receipt["account"])
                    if code == 0 and final.strip():
                        (directory / "terminal.log").write_text(final, encoding="utf-8")
                        logs = _plain_log(final)
                        summary = summarize(logs)
                    if status != "complete" or logs.strip():
                        if logs.strip():
                            log_path.write_text(logs, encoding="utf-8")
                        phase = "terminal"
                        outcome = _outcome(status, summary)
                        break
                    # No log means no evidence: summarize("") reports no failed stage, so
                    # _outcome would call a cloud-complete run a success and freeze that
                    # projection. Keep watching so the next status poll retries - the same
                    # rule the recovery path already applies.
                # A queued run has no evidence to gather, so three unreadable statuses say
                # nothing about the run and must not abandon it; the deadline still bounds the
                # wait. Once the run has started, three misses still end the watch.
                if misses >= 3 and not confirmed_queue:
                    phase = "observer_error"
                    outcome = "unverified"
                    break
            publish(phase, active)
            time.sleep(10)
        else:
            phase = "deadline"
            outcome = "unverified"
        publish(phase, False)
    except Exception as exc:
        outcome = "unverified"
        publish("observer_error", False, error=type(exc).__name__)
        raise
    finally:
        if follow:
            follow.close()


def _plain_log(log: str) -> str:
    try:
        rows = json.loads(log)
    except ValueError:
        return log
    if isinstance(rows, list) and all(isinstance(row, dict) and isinstance(row.get("data"), str) for row in rows):
        return "".join(row["data"] for row in rows)
    return log


if __name__ == "__main__":
    observe(Path(sys.argv[1]))

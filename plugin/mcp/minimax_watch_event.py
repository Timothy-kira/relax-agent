"""Deliver a watch event as a native headless turn in its bound MiniMax Code Session."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time

from stage_watch import WatchOwnerBusy, _owner_lock, _read, _save

BUSY_DELAYS = (5, 15, 30)
WATCH_RETRY_DELAYS = (15, 30, 60, 120, 180)
INTERACTIVE_INPUT_RETRY_SECONDS = 300
TEMPORARY_REFUSALS = frozenset({"session_busy", "session_locked", "interactive_input_pending"})


def watch_retry_delay(reason: str | None, attempts: int) -> int | None:
    """Return the next delay after a confirmed pre-admission refusal."""
    if reason not in TEMPORARY_REFUSALS or attempts < 1:
        return None
    if attempts <= len(WATCH_RETRY_DELAYS):
        return WATCH_RETRY_DELAYS[attempts - 1]
    if reason == "interactive_input_pending":
        return INTERACTIVE_INPUT_RETRY_SECONDS
    return None


def mcode_command() -> list[str]:
    executable = shutil.which("mcode")
    if not executable:
        raise FileNotFoundError("MiniMax Code CLI is unavailable")
    if os.name != "nt" or Path(executable).suffix.lower() == ".exe":
        return [executable]
    # The Windows installer provides sibling .cmd and PowerShell launchers.
    # The latter forwards an argv array without reparsing through cmd.exe.
    script = Path(executable).with_suffix(".ps1")
    powershell = shutil.which("pwsh.exe") or shutil.which("powershell.exe")
    if script.is_file() and powershell:
        # A Restricted LocalMachine policy blocks -File, so every dispatch would
        # exit 1 with an unclassified stderr. Bypass is scoped to this launcher.
        return [powershell, "-NoLogo", "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-File", str(script)]
    if Path(executable).is_file():
        return [executable]
    raise FileNotFoundError("MiniMax Code's native or PowerShell launcher is unavailable")


def _classify(completed, thread_id):
    try:
        result = json.loads(completed.stdout)
    except (ValueError, UnicodeError):
        result = None
    basic = {"exit_code": completed.returncode}
    if isinstance(result, dict) and result.get("type") == "exec.result" and result.get("schemaVersion") == 1:
        if result.get("sessionId") != thread_id:
            return dict(basic, status="unknown", reason="native_receipt_session_mismatch")
        native_status = result.get("status")
        basic["native_status"] = native_status
        for field in ("runId", "turnId"):
            if isinstance(result.get(field), str) and result[field].strip():
                basic[field] = result[field]
        if completed.returncode == 0 and native_status == "succeeded" and "turnId" in basic and "runId" in basic:
            return dict(basic, status="accepted", delivery_verified=True)
        error = result.get("error")
        if isinstance(error, dict) and isinstance(error.get("code"), str):
            basic["native_error_code"] = error["code"]
            if (completed.returncode != 0 and native_status == "failed" and "runId" in basic
                    and "turnId" in basic and error.get("category") == "runtime"
                    and error["code"] == "local_session_busy"):
                return dict(basic, status="rejected", reason="session_busy")
        # An unsuccessful Run can already have processed this message.
        return dict(basic, status="unknown", reason="native_turn_not_confirmed")
    if completed.returncode:
        diagnostic = completed.stderr.decode("utf-8", "replace").casefold()
        for text, reason in (
            ("session not found", "session_not_found"),
            ("session is archived", "session_archived"),
            ("session workspace does not match --cwd", "workspace_mismatch"),
            ("requires an interactive host", "interactive_input_pending"),
            ("sub-agent sessions are internal", "internal_subagent_session"),
            ("session is busy", "session_busy"),
            ("session is locked", "session_locked"),
        ):
            if text in diagnostic:
                explicit_refusal = False
                if completed.returncode == 4 and not completed.stdout.strip():
                    for line in diagnostic.splitlines():
                        if not line.strip().startswith("mcode exec failed:"):
                            continue
                        if reason == "interactive_input_pending":
                            explicit_refusal = (
                                f"session {thread_id.casefold()} has " in line and text in line
                            )
                        else:
                            explicit_refusal = text in line
                        if explicit_refusal:
                            break
                return dict(basic, status="rejected", reason=reason,
                            pre_admission_refusal=explicit_refusal)
    return dict(basic, status="unknown", reason="no_matching_native_receipt")


def _busy_backoff(seconds, stop_request):
    for _ in range(seconds):
        if stop_request is not None and stop_request.exists():
            break
        time.sleep(1)


def dispatch_event(*, thread_id, workspace, event_id, prompt, receipt_dir, stop_request=None,
                   deadline_at=None):
    """Dispatch to one Session. Its watcher may retry only a documented pre-admission refusal."""
    if not isinstance(thread_id, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,199}", thread_id):
        raise ValueError("MiniMax Code needs an explicit Session id")
    if not isinstance(event_id, str) or not 1 <= len(event_id) <= 200:
        raise ValueError("Invalid watch event id")
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt.encode("utf-8")) > 16384:
        raise ValueError("Invalid watch event prompt")
    if not workspace or not Path(workspace).is_absolute() or not Path(workspace).is_dir():
        raise ValueError("MiniMax Code needs the existing Session's absolute workspace")
    workspace = str(Path(workspace).resolve())
    key = hashlib.sha256((thread_id + "\0" + event_id).encode()).hexdigest()
    folder = Path(receipt_dir).resolve() / key
    target = folder / "receipt.json"
    receipt = {"delivery_host": "minimax", "thread_id": thread_id, "event_id": event_id,
               "receipt_path": str(target), "workspace": workspace, "delivery_verified": False,
               "idle_wakeup_verified": False, "retry_allowed": False}
    try:
        folder.mkdir(parents=True)
        created = True
    except FileExistsError:
        created = False

    def duplicate(previous):
        return dict(receipt, status="duplicate", prior_status=previous.get("status", "unknown"),
                    delivery_verified=previous.get("delivery_verified") is True)

    # Older adapters create the directory before persisting dispatch intent.
    # A missing receipt in an existing directory therefore proves nothing.
    if not created and not target.is_file():
        return duplicate({})

    prompt_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    try:
        with _owner_lock(folder):
            if created:
                previous = {}
            else:
                try:
                    previous = _read(target)
                except (OSError, ValueError):
                    return duplicate({})
                if not (deadline_at is not None and time.time() < deadline_at
                        and previous.get("retry_allowed") is True
                        and previous.get("status") == "rejected"
                        and previous.get("deadline_at", deadline_at) == deadline_at
                        and previous.get("prompt_sha256") == prompt_hash
                        and previous.get("workspace") == workspace
                        and watch_retry_delay(previous.get("reason"),
                                              len(previous.get("attempts", []))) is not None):
                    return duplicate(previous)

            receipt.update(status="dispatching", started_at=previous.get("started_at", time.time()),
                           attempts=previous.get("attempts", []), prompt_sha256=prompt_hash)
            if deadline_at is not None:
                receipt["deadline_at"] = deadline_at
            _save(target, receipt)
            _invoke(receipt, prompt, stop_request, deadline_at)
            receipt["finished_at"] = time.time()
            _save(target, receipt)
            return receipt
    except WatchOwnerBusy:
        return duplicate({"status": "dispatching"})


def _invoke(receipt, prompt, stop_request, deadline_at):
    thread_id, workspace = receipt["thread_id"], receipt["workspace"]
    target = Path(receipt["receipt_path"])
    try:
        # A bare "-" argument cannot be forwarded by the PowerShell launcher, so the
        # stdin source uses the --input=- spelling of the same option.
        argv = [*mcode_command(), "exec", "--session", thread_id, "--cwd", workspace,
                "--input=-", "--output-format", "json", "--timeout", "10m"]
        stop_file = Path(stop_request) if stop_request is not None else None
        # Existing direct callers get the short inline busy retry. A watcher persists
        # one attempt at a time, so its retry budget survives an owner restart.
        delays = BUSY_DELAYS if deadline_at is None else ()
        for attempt in range(len(delays) + 1):
            if stop_file is not None and stop_file.exists():
                receipt.update(status="rejected", reason="watch_stop_requested")
                break
            # The native run deadline leaves room for orderly CLI startup and shutdown.
            remaining = deadline_at - time.time() if deadline_at is not None else 750
            if remaining <= 0 and receipt["attempts"]:
                receipt.update(status="rejected", reason="watch_deadline")
                break
            completed = subprocess.run(argv, input=prompt.encode("utf-8"), capture_output=True,
                                       cwd=workspace, timeout=min(750, remaining) if remaining > 0 else 750,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            outcome = _classify(completed, thread_id)
            receipt["attempts"].append(dict(outcome, at=time.time()))
            if not (outcome.get("reason") == "session_busy" and
                    outcome.get("native_error_code") == "local_session_busy" and attempt < len(delays)):
                receipt.update(outcome)
                explicit = (outcome.get("native_error_code") == "local_session_busy"
                            or outcome.get("pre_admission_refusal"))
                receipt["retry_allowed"] = bool(
                    deadline_at is not None and outcome["status"] == "rejected" and explicit
                    and watch_retry_delay(outcome.get("reason"), len(receipt["attempts"])) is not None
                )
                break
            delay = delays[attempt]
            receipt["attempts"][-1]["retry_delay_seconds"] = delay
            _save(target, receipt)
            _busy_backoff(delay, stop_file)
    except subprocess.TimeoutExpired:
        receipt.update(status="unknown", reason="native_result_timeout")
    except OSError as error:
        receipt.update(status="rejected", reason="cli_start_failed", detail=str(error))

"""Relay authorized stage events using the Antigravity App's managed agentapi."""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import time
import uuid

import stage_watch as watch

EVENT_ID = re.compile(r"[a-f0-9]{64}")
ACK_SECONDS = 16
SEND_SECONDS = 8


def _root() -> Path:
    return watch._directory("antigravity").parents[1] / "antigravity-wake"


def _result(status: str, error_type: str | None = None) -> dict:
    result = {"status": status, "delivery_verified": False}
    if error_type:
        result["error_type"] = error_type
    return result


def submit(watch_id: str, event_id: str) -> dict:
    """Wait for the sidecar receipt without spending an agent turn."""
    watch._directory(watch_id)
    if not EVENT_ID.fullmatch(event_id):
        raise ValueError("Invalid stage event ID")
    root = _root()
    try:
        heartbeat = watch._read(root / "heartbeat.json")
        if not 0 <= time.time() - heartbeat["at"] <= 12:
            return _result("rejected", "AntigravitySidecarInactive")
    except (OSError, ValueError, TypeError, KeyError):
        return _result("rejected", "AntigravitySidecarInactive")
    receipt = root / "receipts" / (event_id + ".json")
    request = root / "requests" / (event_id + ".json")
    if receipt.exists() or (root / "claims" / event_id).exists() or request.exists():
        return _result("duplicate")
    deadline = time.time() + ACK_SECONDS
    watch._save(request, {"watch_id": watch_id, "event_id": event_id, "expires_at": deadline})
    end = time.monotonic() + ACK_SECONDS
    while time.monotonic() < end:
        if receipt.exists():
            return watch._read(receipt)
        time.sleep(0.2)
    return _result("unknown", "AntigravityReceiptTimeout")


def _agentapi() -> list[str]:
    if not os.environ.get("ANTIGRAVITY_LS_ADDRESS") or not os.environ.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR"):
        raise RuntimeError("Run the relay as an Antigravity App managed Sidecar")
    executable = shutil.which("agentapi")
    if not executable:
        raise RuntimeError("Official Sidecar agentapi is missing from PATH")
    if os.name == "nt" and Path(executable).suffix.lower() == ".bat":
        # The official Windows wrapper forwards %*. Resolve its installed
        # executable instead of passing a prompt through cmd.exe.
        launcher = Path(executable).resolve()
        trusted = Path.home() / ".gemini" / "antigravity" / "bin" / "agentapi.bat"
        if launcher != trusted.resolve():
            raise RuntimeError("Unexpected agentapi Windows wrapper")
        match = re.fullmatch(
            r'(?i)@echo off\s+"([^"\r\n]+)"\s+agentapi\s+%\*\s*',
            launcher.read_text(encoding="utf-8-sig"),
        )
        if not match:
            raise RuntimeError("Unrecognized official agentapi wrapper")
        native = Path(match[1])
        if not native.is_absolute() or native.name.lower() != "language_server.exe" or not native.is_file():
            raise RuntimeError("Official Antigravity language server executable is unavailable")
        return [str(native), "agentapi"]
    if os.name == "nt" and Path(executable).suffix.lower() != ".exe":
        raise RuntimeError("Unsupported agentapi launcher format")
    return [executable]


def _deliver(request: dict, command: list[str]) -> dict:
    try:
        event_id = request["event_id"]
        directory, config, state = watch._load(request["watch_id"])
        event = state["events"][event_id]
        kind = event["event_kind"]
        conversation = config["thread_id"]
        if (
            config.get("delivery_host") != "antigravity"
            or event["status"] != "dispatching"
            or kind not in watch.EVENT_KINDS
            or str(uuid.UUID(conversation)) != conversation
            or not time.time() + SEND_SECONDS < min(request["expires_at"], event["at"] + ACK_SECONDS + 4)
            or (directory / "stop-request.json").exists()
        ):
            return _result("rejected", "AntigravityEventNotAuthorizedOrExpired")
        # Reconstruct the message from frozen, receipt-bound metadata. Neither
        # the queue entry nor logs can supply a command, recipient or prompt.
        prompt = watch._event_prompt(directory, config, event_id, kind)
    except (ValueError, OSError, TypeError, KeyError):
        return _result("rejected", "AntigravityEventBindingInvalid")
    try:
        result = subprocess.run(
            [*command, "send-message", conversation, prompt],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=SEND_SECONDS, check=False,
            **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}),
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return _result("unknown", type(error).__name__)
    if result.returncode:
        return _result("unknown", "AntigravityAgentApiNonzeroExit")
    return _result("accepted")


def process_request(path: Path, command: list[str]) -> None:
    root = _root()
    event_id = path.stem
    if not EVENT_ID.fullmatch(event_id):
        return
    try:
        request = watch._read(path)
    except (OSError, ValueError):
        request = {}
    claim = root / "claims" / event_id
    try:
        claim.touch(exist_ok=False)
    except FileExistsError:
        # A relay crash after the claim is ambiguous; never send it again.
        path.unlink(missing_ok=True)
        return
    try:
        if request.get("event_id") != event_id:
            raise ValueError("Request identity mismatch")
        result = _deliver(request, command)
    except (OSError, ValueError):
        result = _result("rejected", "AntigravityEventBindingInvalid")
    watch._save(root / "receipts" / path.name, result)
    path.unlink(missing_ok=True)


def main() -> None:
    from agent_messages import process_antigravity
    from cross_host_work import process_launches

    command = _agentapi()
    root = _root()
    for name in ("claims", "requests", "receipts"):
        (root / name).mkdir(parents=True, exist_ok=True)
    while True:
        watch._save(root / "heartbeat.json", {"at": time.time(), "pid": os.getpid()})
        for path in sorted((root / "requests").glob("*.json"))[:32]:
            process_request(path, command)
            watch._save(root / "heartbeat.json", {"at": time.time(), "pid": os.getpid()})
        process_antigravity(command)
        process_launches(command)
        time.sleep(2)


if __name__ == "__main__":
    main()

"""Deduplicated current-chat events through OpenAI's installed official stdio MCP.

No private IPC implementation, endpoint discovery, auth reads, UI automation,
new chats, model overrides or codex-exec sessions. App acceptance is distinct
from a verified visible message or an idle chat being awakened.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import threading
import time
import uuid

from codex_event_process import OwnedMcpProcess

MAX_LINE_BYTES = 1024 * 1024
MAX_PROMPT_BYTES = 16384


def _now():
    return datetime.now(timezone.utc).isoformat()


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _save(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def validate_authorization(path, thread_id, expected_sha256=None):
    raw = Path(path).read_bytes()
    if expected_sha256 is not None and _sha(raw) != expected_sha256:
        raise ValueError("Human authorization receipt changed")
    value = json.loads(raw)
    if (value.get("authorized") is not True or value.get("thread_id") != thread_id
            or value.get("allowed_thread_id") != thread_id
            or not str(value.get("user_request") or "").strip()
            or not str(value.get("authorization_source") or "").strip()):
        raise ValueError("Explicit human authorization must bind this exact current thread")
    if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", thread_id):
        raise ValueError("A real authorized thread id is required")
    return value, _sha(raw)


def official_manifest(path=None):
    if path is None:
        root = Path.home() / ".codex/plugins/cache/openai-bundled/codex-app-tools"
        candidates = sorted(root.glob("*/.mcp.json"), key=lambda item: tuple(
            int(part) for part in item.parent.name.split(".") if part.isdigit()), reverse=True)
        if not candidates:
            raise ValueError("Installed official Codex app-tools MCP manifest is unavailable")
        path = candidates[0]
    path = Path(path).resolve(strict=True)
    plugin = json.loads((path.parent / ".codex-plugin/plugin.json").read_text(encoding="utf-8"))
    if plugin.get("name") != "codex-app-tools" or plugin.get("author", {}).get("name") != "OpenAI":
        raise ValueError("Expected the installed official OpenAI app-tools bundle")
    manifest = json.loads(path.read_text(encoding="utf-8-sig"))
    config = manifest["mcpServers"]["codex_app"]
    return path, config


class OfficialMcpClient:
    def __init__(self, directory, timeout_seconds=30, manifest_path=None):
        if not os.environ.get("CODEX_APP_TOOLS_PIPE_PATH"):
            raise ValueError("Codex did not inject the official app-tools environment; no endpoint discovery is attempted")
        self.manifest_path, self.config = official_manifest(manifest_path)
        self.timeout_seconds = timeout_seconds
        self.directory = Path(directory)
        self.owner = None
        self.lines = queue.Queue()
        self.request_id = 0
        self.call_may_have_been_sent = False

    def __enter__(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        # Use the official launcher/server exactly as installed. Only its declared
        # environment variables and OS process essentials are forwarded; none saved.
        names = {name.upper() for name in self.config.get("env_vars", [])} | {"SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "PYTHONIOENCODING"}
        env = {name: value for name, value in os.environ.items() if name.upper() in names}
        env.update(self.config.get("env", {}))
        command = [self.config["command"], *self.config.get("args", [])]
        self.owner = OwnedMcpProcess(command, self.directory / "official-mcp.gate",
            cwd=self.config.get("cwd") or str(self.manifest_path.parent), env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.process = self.owner.process

        def stdout_reader():
            try:
                while True:
                    line = self.process.stdout.readline(MAX_LINE_BYTES + 1)
                    if not line:
                        self.lines.put(None)
                        return
                    if len(line) > MAX_LINE_BYTES:
                        self.lines.put(ValueError("Official MCP response exceeds metadata bound"))
                        return
                    self.lines.put(line)
            except (OSError, ValueError):
                self.lines.put(None)

        def stderr_drain():
            try:
                while self.process.stderr.read(4096):
                    pass
            except (OSError, ValueError):
                pass

        threading.Thread(target=stdout_reader, daemon=True).start()
        threading.Thread(target=stderr_drain, daemon=True).start()
        try:
            initialized = self.request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                "clientInfo": {"name": "kaggle-agent-current-chat-events", "version": "1"}})
            if "error" in initialized:
                raise ValueError("Official MCP initialize was rejected")
            self.process.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
            self.process.stdin.flush()
            return self
        except BaseException:
            self.owner.close()
            raise

    def request(self, method, params):
        self.request_id += 1
        identifier = self.request_id
        message = {"jsonrpc": "2.0", "id": identifier, "method": method, "params": params}
        if method == "tools/call" and params.get("name") == "send_message_to_thread":
            self.call_may_have_been_sent = True
        self.process.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
        self.process.stdin.flush()
        deadline = time.monotonic() + self.timeout_seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Official MCP request timed out")
            try:
                line = self.lines.get(timeout=remaining)
            except queue.Empty:
                raise TimeoutError("Official MCP request timed out") from None
            if line is None:
                raise RuntimeError("Official MCP closed without a confirmed response")
            if isinstance(line, Exception):
                raise line
            response = json.loads(line)
            if response.get("id") == identifier:
                return response

    def tools(self):
        result = self.request("tools/list", {})
        if "error" in result:
            raise ValueError("Official app-tools catalog unavailable")
        return {tool["name"]: tool for tool in result["result"].get("tools", [])}

    def read_thread(self, thread_id):
        return self.request("tools/call", {"name": "read_thread", "arguments": {
            "threadId": thread_id, "turnLimit": 1, "includeOutputs": False, "maxOutputCharsPerItem": 256},
            "_meta": {"openai/threadId": thread_id}})

    def send_event(self, thread_id, prompt):
        # Current real thread metadata is supplied using the keys supported by the
        # official MCP server. Do not fabricate host/turn/call identities or overrides.
        return self.request("tools/call", {"name": "send_message_to_thread",
            "arguments": {"threadId": thread_id, "prompt": prompt},
            "_meta": {"openai/threadId": thread_id}})

    def __exit__(self, *unused):
        if self.owner:
            self.owner.close()


def dispatch_event(*, thread_id, event_id, prompt, receipt_dir, authorization_receipt,
                   event_kind="stage", timeout_seconds=30, expected_authorization_sha256=None):
    """Attempt at most one event send; unknown/accepted outcomes are never retried."""
    _, authorization_sha = validate_authorization(authorization_receipt, thread_id, expected_authorization_sha256)
    if event_kind not in {"canary", "stage", "error", "complete", "blocked"}:
        raise ValueError("Event kind is outside the authorized progress/error/completion scope")
    if not isinstance(event_id, str) or not 1 <= len(event_id) <= 200:
        raise ValueError("Stable event_id must have 1 through 200 characters")
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt.encode("utf-8")) > MAX_PROMPT_BYTES:
        raise ValueError("Event prompt is empty or exceeds the metadata bound")
    if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 60:
        raise ValueError("Official MCP timeout must be 1 through 60 seconds")
    folder = Path(receipt_dir).resolve() / _sha((thread_id + "\0" + event_id).encode())
    folder.parent.mkdir(parents=True, exist_ok=True)
    try:
        folder.mkdir()
    except FileExistsError:
        previous = None
        try:
            previous = json.loads((folder / "receipt.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        return {"status": "duplicate", "thread_id": thread_id, "event_id": event_id,
                "prior_status": previous.get("status") if previous else "unknown",
                "receipt_path": str(folder / "receipt.json"), "retry_allowed": False,
                "delivery_verified": bool(previous and previous.get("delivery_verified"))}
    receipt = {"status": "intent_recorded", "thread_id": thread_id, "event_id": event_id,
        "event_kind": event_kind, "created_at": _now(), "prompt_sha256": _sha(prompt.encode("utf-8")),
        "authorization_receipt_sha256": authorization_sha, "delivery_verified": False,
        "idle_wakeup_verified": False, "automatic_retries": 0, "retry_allowed": False,
        "official_stdio_MCP": True, "private_IPC_implemented": False, "endpoint_values_saved": False,
        "new_chat_created": False, "model_override": False}
    target = folder / "receipt.json"
    _save(target, receipt)
    client = None
    try:
        client = OfficialMcpClient(folder / "mcp", timeout_seconds=timeout_seconds)
        with client:
            tools = client.tools()
            if "send_message_to_thread" not in tools:
                raise ValueError("Current official app-tools catalog does not expose send_message_to_thread")
            receipt.update(status="sending", call_started_at=_now(),
                           official_mcp_manifest=str(client.manifest_path),
                           official_mcp_manifest_sha256=_sha(client.manifest_path.read_bytes()),
                           official_server_sha256=_sha((client.manifest_path.parent / "server.mjs").read_bytes()))
            _save(target, receipt)
            result = client.send_event(thread_id, prompt)
            receipt["tool_response_sha256"] = _sha(json.dumps(result, sort_keys=True).encode())
            if "error" in result or result.get("result", {}).get("isError"):
                receipt["status"] = "rejected"
                receipt["reason"] = "Official app tool rejected the call or requires app confirmation; no approval setting is changed"
            elif "result" in result:
                receipt["status"] = "accepted"
                receipt["app_accepted"] = True
            else:
                receipt["status"] = "unknown"
    except Exception as error:
        receipt["status"] = "unknown" if client and client.call_may_have_been_sent else "rejected"
        receipt["error_type"] = type(error).__name__
        receipt["reason"] = "Official MCP route unavailable or outcome uncertain; no private endpoint discovery, approval bypass, or retry"
    receipt.update(finished_at=_now(), owned_process_tree_closed=bool(
        client is None or client.owner is None or client.owner.closed), receipt_path=str(target))
    _save(target, receipt)
    return receipt


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--thread-id", required=True)
    parser.add_argument("--event-id")
    parser.add_argument("--prompt-file", type=Path)
    parser.add_argument("--receipt-dir", type=Path, required=True)
    parser.add_argument("--authorization-receipt", type=Path, required=True)
    parser.add_argument("--event-kind", default="stage")
    parser.add_argument("--timeout-seconds", type=int, default=30)
    parser.add_argument("--expected-authorization-sha256")
    parser.add_argument("--send", action="store_true")
    args = parser.parse_args()
    validate_authorization(args.authorization_receipt, args.thread_id, args.expected_authorization_sha256)
    if not args.send:
        path, _ = official_manifest()
        print(json.dumps({"mode": "preflight", "thread_id": args.thread_id,
            "official_manifest": str(path), "host_environment_present": bool(os.environ.get("CODEX_APP_TOOLS_PIPE_PATH")),
            "messages_sent": 0, "delivery_verified": False}))
        return
    if not args.event_id or not args.prompt_file:
        parser.error("Sending requires --event-id and --prompt-file")
    result = dispatch_event(thread_id=args.thread_id, event_id=args.event_id,
        prompt=args.prompt_file.read_text(encoding="utf-8-sig"), receipt_dir=args.receipt_dir,
        authorization_receipt=args.authorization_receipt, event_kind=args.event_kind,
        timeout_seconds=args.timeout_seconds, expected_authorization_sha256=args.expected_authorization_sha256)
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(0 if result["status"] in ("accepted", "duplicate") else 2)


if __name__ == "__main__":
    main()

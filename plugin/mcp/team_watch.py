"""Explicit, durable team state synchronization; no model or workflow execution."""

from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time

import resume_backoff
from background_process import background_session
from stage_watch import _owner_lock, process_identity
from team_tasks import (GitHubTaskCAS, RevisionConflict, TeamTaskError, TeamTasks,
                        _atomic, _branch, _lock, _login, _sha, _validate_remote)

PAUSED = {"needs_reconciliation", "unknown_read", "needs_auth", "permanent_error", "quiet_paused"}


class TypedTransportError(OSError):
    """Optional adapter error preserving an original typed exception chain."""
    def __init__(self, message="transport failed", *, http_status=None, retry_after=None):
        super().__init__(message)
        self.http_status = http_status
        self.retry_after = retry_after


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class TeamWatch:
    def __init__(self, repo, task_id, store_root=None, *, api=None, classify_error=None):
        self.task = TeamTasks(repo, task_id, store_root)
        self.directory = self.task.directory / "watch"
        self.api = api
        self.classify_error = classify_error or resume_backoff.classify_error

    def prepare(self, *, actor, branch, interval_seconds=180, deadline_seconds=3600,
                authorize_remote_write=False, now=None):
        """Only save local configuration. Never start or contact a remote service."""
        now = time.time() if now is None else now
        if not isinstance(now, (int, float)) or isinstance(now, bool) or not math.isfinite(now):
            raise TeamTaskError("finite preparation time required")
        if type(interval_seconds) is not int or not 60 <= interval_seconds <= 3600:
            raise TeamTaskError("interval_seconds must be between 60 and 3600")
        if type(deadline_seconds) is not int or not 60 <= deadline_seconds <= 86400:
            raise TeamTaskError("deadline_seconds must be between 60 and 86400")
        if type(authorize_remote_write) is not bool:
            raise TeamTaskError("authorize_remote_write must be a boolean")
        data = self.task.inspect()
        actor = self.task._member(data, actor)
        config = {"schema": 1, "repo": self.task.repo, "task_id": self.task.task_id,
                  "actor": _login(actor), "branch": _branch(branch),
                  "interval_seconds": interval_seconds, "deadline_seconds": deadline_seconds,
                  "authorize_remote_write": authorize_remote_write}
        self.directory.mkdir(parents=True, exist_ok=True)
        with _owner_lock(self.directory):
            if (self.directory / "config.json").exists():
                existing, state = self._load()
                if existing != config:
                    raise TeamTaskError("watch identity, authorization and timing are immutable; stop and review before creating a new watch")
                return self.status()
            _atomic(self.directory / "config.json", config)
            _atomic(self.directory / "state.json", {"schema": 1, "config_sha256": _hash(config),
                    "phase": "prepared", "deadline_at": now + deadline_seconds,
                    "next_check_at": now, "last_remote_sha": None, "events_watermark": [],
                    "owner_identity": None, "write_intent": None, "backoff": {},
                    "summary": {"pending_merge": False, "new_events": []}, "terminal": False})
        return self.status()

    def _load(self):
        config = json.loads((self.directory / "config.json").read_text(encoding="utf-8"))
        state = json.loads((self.directory / "state.json").read_text(encoding="utf-8"))
        if (state["config_sha256"] != _hash(config) or config["repo"] != self.task.repo
                or config["task_id"] != self.task.task_id):
            raise TeamTaskError("watch configuration identity changed")
        return config, state

    def _save(self, state):
        _atomic(self.directory / "state.json", state)

    def status(self):
        config, state = self._load()
        owner = state.get("owner_identity")
        return {"config": config, "state": state, "directory": str(self.directory),
                "owner_observation": process_identity(owner["pid"]) if owner else None,
                "model_calls": 0, "automatic_merge": False}

    def stop(self):
        _atomic(self.directory / "stop.json", {"requested_at": time.time()})
        return {"stop_requested": True}

    def start(self, *, expected_config_sha256):
        """Spawn one independent owner; an unknown PID observation blocks a duplicate."""
        gate = self.directory / "start-gate"
        gate.mkdir(exist_ok=True)
        with _owner_lock(gate):
            config, state = self._load()
            if expected_config_sha256 != state["config_sha256"]:
                raise TeamTaskError("start requires the exact prepared config hash")
            if state["terminal"] or state["phase"] in PAUSED:
                raise TeamTaskError("terminal or paused watch requires explicit reconciliation")
            for path in (self.directory / "spawn.json",):
                saved = json.loads(path.read_text()) if path.exists() else None
                if saved:
                    observed = process_identity(saved["pid"])
                    if observed and (saved.get("status") == "unknown" or observed.get("status") == "unknown" or observed == saved):
                        return {"started": False, "already_running": True, "owner_identity": observed}
            owner = state.get("owner_identity")
            if owner:
                observed = process_identity(owner["pid"])
                if observed and (observed.get("status") == "unknown" or observed == owner):
                    return {"started": False, "already_running": True, "owner_identity": observed}
            with (self.directory / "owner.log").open("a", encoding="utf-8") as stream:
                child = subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()), "run",
                         "--repo", config["repo"], "--task-id", config["task_id"],
                         "--store-root", str(self.task.directory.parents[2])],
                         stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT, **background_session())
            identity = process_identity(child.pid) or {"pid": child.pid, "status": "unknown"}
            _atomic(self.directory / "spawn.json", identity)
            return {"started": True, "pid": child.pid, "directory": str(self.directory)}

    def _network_failure(self, state, error, now, *, status=None, serialized=False):
        if serialized and status == 0:
            state.update(phase="unknown_read", needs_online=True)
            self._save(state)
            return
        http_status = status if type(status) is int and 100 <= status <= 599 else None
        # Let a real HTTPError supply both its status and Retry-After first.
        # The tuple's integer status remains the fallback for serialized errors.
        event = self.classify_error(error, http_status=None if error is not None else http_status, now=now)
        if error is not None and http_status is not None and event.get("http_status") is None:
            event = self.classify_error(error, http_status=http_status, now=now)
        budget = resume_backoff.advance(state["backoff"], event, now=now,
                    wall_deadline=state["deadline_at"], max_attempts=12)
        state.update(backoff=budget, phase=budget["status"], needs_online=True,
                     next_check_at=max(now + 60, budget.get("next_retry_at") or now))
        self._save(state)

    def _read(self, transport, state, now, *, synthetic_now=False):
        try:
            remote, error, status = transport.read()
        except Exception as exc:
            failure_at = now if synthetic_now else time.time()
            self._network_failure(state, exc, failure_at)
            return None
        # github_sync keeps typed causes locally while preserving its string API.
        # A serialized plain string still cannot establish network retryability.
        original_error = getattr(error, "original_error", None)
        original_error = original_error if isinstance(original_error, BaseException) else None
        failure_at = now if synthetic_now else time.time()
        if status == 0:
            self._network_failure(state, original_error, failure_at, status=0,
                                  serialized=original_error is None)
            return None
        if status not in {200, 404}:
            self._network_failure(state, original_error, failure_at, status=status)
            return None
        state["backoff"] = resume_backoff.advance(state["backoff"], {"kind": "online"},
                            now=now, wall_deadline=state["deadline_at"])
        state["needs_online"] = False
        if status == 404:
            return {"sha": None, "content": None, "status": 404}
        try:
            content = json.loads(base64.b64decode(remote["content"]).decode("utf-8"))
            digest = _sha(remote["sha"])
            _validate_remote(content, self.task.repo, self.task.task_id)
        except (TypeError, KeyError, ValueError, UnicodeDecodeError) as exc:
            state.update(phase="needs_reconciliation", error_type=type(exc).__name__)
            self._save(state)
            return None
        return {"sha": digest, "content": content, "status": 200}

    def _confirm_publication(self, state, remote, snapshot, config):
        with _lock(self.task.directory / "sync.lock"):
            _atomic(self.task.directory / "transport.json", {"branch": config["branch"],
                    "remote_sha": remote["sha"], "remote_revision": snapshot["revision"]})
            self.task._ack_outbox(snapshot["revision"])
        state.update(last_remote_sha=remote["sha"], write_intent=None, phase="watching")

    def _summary(self, state):
        path = self.task.events_path
        events = json.loads(path.read_text()) if path.exists() else {"inbox": {}, "outbox": {}}
        ids = sorted(events["inbox"])
        new = [event for event in ids if event not in state["events_watermark"]]
        state["events_watermark"] = sorted(set(state["events_watermark"]) | set(ids))
        state["summary"] = {"new_events": new,
                "pending_local_events": sum(event["status"] == "pending" for event in events["outbox"].values()),
                "pending_merge": state["phase"] == "needs_reconciliation",
                "task_status": self.task.inspect().get("status"), "merge_authorized": False}

    def _tick(self, *, now=None):
        config, state = self._load()
        synthetic_now = now is not None
        now = time.time() if now is None else now
        if state["terminal"] or state["phase"] in PAUSED:
            return state
        if (self.directory / "stop.json").exists() or now >= state["deadline_at"]:
            state.update(phase="stopped" if (self.directory / "stop.json").exists() else "deadline", terminal=True)
            self._save(state)
            return state
        if now < state.get("last_checked_at", now):
            state.update(phase="quiet_paused", reason="clock_rollback")
            self._save(state)
            return state
        if now < state["next_check_at"]:
            return state
        state["last_checked_at"] = now
        state["next_check_at"] = now + config["interval_seconds"]
        transport = GitHubTaskCAS(self.task.repo, self.task.task_id, config["branch"], api=self.api)
        remote = self._read(transport, state, now, synthetic_now=synthetic_now)
        if remote is None:
            return state
        intent = state.get("write_intent")
        if intent is not None:
            # A crash or missing PUT response can only be resolved by reading back.
            if remote["content"] == intent["snapshot"]:
                self._confirm_publication(state, remote, intent["snapshot"], config)
            else:
                state.update(phase="needs_reconciliation", needs_online=False)
            self._summary(state)
            self._save(state)
            return state
        local = self.task.inspect()
        observed = self.task._transport_state()
        if observed and observed["branch"] != config["branch"]:
            raise TeamTaskError("transport branch differs from immutable watch branch")
        pending = not local.get("needs_setup") and local["revision"] != observed.get("remote_revision", 0)
        if remote["content"] == local:
            self._confirm_publication(state, remote, local, config)
            pending = False
        elif remote["status"] == 200 and pending:
            if remote["sha"] != observed.get("remote_sha"):
                state.update(phase="needs_reconciliation", last_remote_sha=remote["sha"])
        elif remote["status"] == 200 and remote["sha"] != state["last_remote_sha"]:
            # Refresh consumes this already-observed response, avoiding a second GET race.
            result = self.task.refresh(branch=config["branch"], api=lambda *args, **kwargs: (
                {"sha": remote["sha"], "content": base64.b64encode(json.dumps(remote["content"]).encode()).decode()}, "", 200))
            state.update(last_remote_sha=remote["sha"], phase="watching")
        elif remote["status"] == 404 and observed.get("remote_sha") is not None:
            state.update(phase="needs_reconciliation")
        events = json.loads(self.task.events_path.read_text()) if self.task.events_path.exists() else {"outbox": {}}
        queued_write = any(event["status"] == "pending" and event["revision"] <= local.get("revision", 0)
                           for event in events["outbox"].values())
        if pending and queued_write and config["authorize_remote_write"] and state["phase"] != "needs_reconciliation":
            # Persist BEFORE the mutation; recovery never assumes an unreceived response means failure.
            snapshot = copy.deepcopy(local)
            state["write_intent"] = {"snapshot": snapshot, "expected_sha": remote["sha"], "attempted_at": now}
            self._save(state)
            try:
                result = transport.compare_and_swap(actor=config["actor"], content=snapshot,
                    expected_sha=remote["sha"], authorized=True)
            except Exception as exc:
                state.update(phase="write_unknown", error_type=type(exc).__name__)
                self._save(state)
                return state
            if result["status"] in {200, 201}:
                digest = _sha(result["data"]["content"]["sha"])
                self._confirm_publication(state, {"sha": digest}, snapshot, config)
            elif result["status"] == 0:
                state.update(phase="write_unknown", needs_online=True)
            else:
                state.update(phase="needs_reconciliation", write_intent=None,
                             last_http_status=result["status"])
        elif state["phase"] not in PAUSED:
            state["phase"] = "pending_sync" if pending else "watching"
        self._summary(state)
        self._save(state)
        return state

    def _safe_tick(self, *, now=None):
        try:
            return self._tick(now=now)
        except (TeamTaskError, OSError) as exc:
            unused, state = self._load()
            state.update(phase="needs_reconciliation", error_type=type(exc).__name__)
            self._summary(state)
            self._save(state)
            return state

    def tick(self, *, now=None):
        with _owner_lock(self.directory):
            return self._safe_tick(now=now)

    def run(self):
        with _owner_lock(self.directory):
            config, state = self._load()
            state["owner_identity"] = process_identity(os.getpid())
            self._save(state)
            monotonic_end = time.monotonic() + max(0, state["deadline_at"] - time.time())
            while True:
                state = self._safe_tick(now=state["deadline_at"] if time.monotonic() >= monotonic_end else None)
                if state["terminal"] or state["phase"] in PAUSED:
                    return state
                remaining = min(state["next_check_at"] - time.time(), state["deadline_at"] - time.time())
                end = time.monotonic() + max(0, remaining)
                while time.monotonic() < end and not (self.directory / "stop.json").exists():
                    time.sleep(min(1, max(0, end - time.monotonic())))


def dispatch(action, payload):
    args = dict(payload)
    watch = TeamWatch(args.pop("repo"), args.pop("task_id"), args.pop("store_root", None))
    actions = {"prepare": watch.prepare, "start": watch.start, "status": watch.status,
               "stop": watch.stop, "tick": watch.tick, "run": watch.run}
    if action not in actions:
        raise TeamTaskError("unknown team watch action")
    return actions[action](**args)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["run"])
    parser.add_argument("--repo", required=True)
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--store-root", required=True)
    options = parser.parse_args()
    worker = TeamWatch(options.repo, options.task_id, options.store_root)
    print(json.dumps(worker.run(), sort_keys=True))

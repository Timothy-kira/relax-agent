"""Versioned worker notifications; never execute events or grant merge authority."""
from __future__ import annotations

from datetime import datetime, timezone
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import uuid
from urllib.parse import quote

from team_tasks import TeamTaskError, TeamTasks, _atomic, _branch, _lock, _login, _sha

KINDS = {"registered", "claimed", "progress", "blocked", "submitted", "review_requested",
         "reviewed", "revision_requested", "completed", "disconnected"}
ROLES = {"worker", "reviewer"}
REVIEW_KINDS = {"reviewed", "revision_requested"}
IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}")
HEX_ID = re.compile(r"[a-f0-9]{32}")


def _identifier(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise TeamTaskError("invalid worker/event routing identifier")
    return value


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True, allow_nan=False).encode()).hexdigest()


class TeamEvents:
    """Local durable outbox/inbox behind an explicitly joined task policy.

    Delivery order uses per-agent sequence and task revision. UTC timestamps are
    observations, not locks. GitHub task CAS remains the assignment authority.
    """

    def __init__(self, repo, task_id, store_root=None):
        self.task = TeamTasks(repo, task_id, store_root)
        self.directory = self.task.directory / "agent-events"

    def _state(self):
        path = self.directory / "state.json"
        return json.loads(path.read_text()) if path.exists() else {
            "schema_version": 1, "sequences": {}, "outbox": {}, "inbox": [], "deliveries": {}, "agents": {}}

    def validate(self, event, *, authenticated_actor=None):
        fields = {"schema_version", "event_id", "repo", "task_id", "sender", "recipient",
                  "kind", "work_item", "task_revision", "sequence", "source_binding", "occurred_at", "evidence"}
        task = self.task.inspect()
        if (not isinstance(event, dict) or set(event) != fields or event["schema_version"] != 1
                or event["repo"] != self.task.repo or event["task_id"] != self.task.task_id
                or not isinstance(event["event_id"], str) or not HEX_ID.fullmatch(event["event_id"])
                or event["kind"] not in KINDS):
            raise TeamTaskError("event schema or task identity mismatch")
        sender = event["sender"]
        if not isinstance(sender, dict) or set(sender) != {"agent_id", "github_login", "role"}:
            raise TeamTaskError("sender requires agent_id, github_login and role")
        _identifier(sender["agent_id"])
        login = _login(sender["github_login"])
        if login not in task.get("members", {}) or sender["role"] not in ROLES:
            raise TeamTaskError("sender is not an assigned task member")
        if authenticated_actor is not None and login != _login(authenticated_actor):
            raise TeamTaskError("authenticated delivery actor differs from sender")
        if sender["role"] == "reviewer" and login not in task["policy"]["leader_ids"]:
            raise TeamTaskError("reviewer nodes require explicit task leader assignment")
        if event["kind"] in REVIEW_KINDS and sender["role"] != "reviewer":
            raise TeamTaskError("worker notifications cannot assert a review")
        if event["recipient"] is not None:
            _identifier(event["recipient"])
        if event["work_item"] is not None and event["work_item"] not in task["work_items"]:
            raise TeamTaskError("event references an unknown work item")
        if any(type(event[key]) is not int or event[key] < 1 for key in ("sequence", "task_revision")):
            raise TeamTaskError("positive task revision and sender sequence required")
        if event["task_revision"] > task["revision"]:
            raise TeamTaskError("refresh the task before consuming a future revision")
        binding = event["source_binding"]
        if (not isinstance(binding, dict) or set(binding) != {"head_sha", "integration_base_sha", "requirements_revision", "policy_revision"}
                or type(binding["policy_revision"]) is not int or binding["policy_revision"] < 1
                or not isinstance(binding["requirements_revision"], str) or not binding["requirements_revision"]):
            raise TeamTaskError("complete source/requirements/policy binding required")
        _sha(binding["head_sha"]); _sha(binding["integration_base_sha"])
        stamp = event["occurred_at"]
        try:
            if not isinstance(stamp, str) or not stamp.endswith("Z"):
                raise ValueError()
            datetime.fromisoformat(stamp[:-1] + "+00:00")
        except ValueError as exc:
            raise TeamTaskError("UTC RFC3339 event time required") from exc
        if not isinstance(event["evidence"], list) or len(event["evidence"]) > 32:
            raise TeamTaskError("bounded immutable evidence references required")
        for ref in event["evidence"]:
            if (not isinstance(ref, dict) or set(ref) != {"id", "sha256"}
                    or not isinstance(ref["sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", ref["sha256"])):
                raise TeamTaskError("evidence requires an opaque id and SHA256")
            _identifier(ref["id"])
        return task

    def emit(self, *, sender, recipient, kind, work_item, task_revision, source_binding,
             evidence=None, event_id=None):
        """Persist a local hook event. No network, model, work execution or votes."""
        self.directory.mkdir(parents=True, exist_ok=True)
        with _lock(self.directory / "events.lock"):
            state = self._state()
            if not isinstance(sender, dict) or "agent_id" not in sender:
                raise TeamTaskError("structured sender required")
            agent = _identifier(sender["agent_id"])
            event_id = event_id or uuid.uuid4().hex
            if not isinstance(event_id, str) or not HEX_ID.fullmatch(event_id):
                raise TeamTaskError("event_id must be a stable 32-character lowercase hex ID")
            old = state["outbox"].get(event_id)
            if old:
                comparable = {"sender": sender, "recipient": recipient, "kind": kind, "work_item": work_item,
                              "task_revision": task_revision, "source_binding": source_binding, "evidence": evidence or []}
                if any(old["event"][key] != value for key, value in comparable.items()):
                    raise TeamTaskError("event ID reused for different content")
                return old
            event = {"schema_version": 1, "event_id": event_id, "repo": self.task.repo,
                "task_id": self.task.task_id, "sender": sender, "recipient": recipient,
                "kind": kind, "work_item": work_item, "task_revision": task_revision,
                "sequence": state["sequences"].get(agent, 0) + 1, "source_binding": source_binding,
                "occurred_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"), "evidence": evidence or []}
            self.validate(event)
            record = {"event": event, "sha256": _digest(event), "status": "pending",
                      "repository_path": f".kaggle-agent/team-tasks/{self.task.task_id}/events/{event_id}.json"}
            state["sequences"][agent] = event["sequence"]
            state["outbox"][event_id] = record
            _atomic(self.directory / "state.json", state)
            return record

    def receive(self, event, *, authenticated_actor):
        task = self.validate(event, authenticated_actor=authenticated_actor)
        self.directory.mkdir(parents=True, exist_ok=True)
        with _lock(self.directory / "events.lock"):
            state = self._state()
            for row in state["inbox"]:
                if row["event"]["event_id"] == event["event_id"]:
                    if row["sha256"] != _digest(event):
                        raise TeamTaskError("delivered event ID conflicts with existing content")
                    return dict(row, duplicate=True)
            candidate_stale = task.get("candidate") is not None and event["source_binding"] != self.task._binding(task)
            row = {"cursor": len(state["inbox"]) + 1, "event": event, "sha256": _digest(event),
                   "received_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                   "stale": candidate_stale or event["task_revision"] != task["revision"]
                       or event["source_binding"]["requirements_revision"] != task["requirements_revision"]
                       or event["source_binding"]["policy_revision"] != task["policy"]["revision"],
                   "authority": "notification_only", "executes_work": False, "merge_authorized": False}
            state["inbox"].append(row)
            key = event["sender"]["agent_id"]
            previous = state["agents"].get(key)
            if previous and previous["sender"]["github_login"] != event["sender"]["github_login"]:
                raise TeamTaskError("agent ID belongs to a different authenticated member")
            if previous is None or event["sequence"] > previous["sequence"]:
                state["agents"][key] = {"sender": event["sender"], "sequence": event["sequence"],
                    "work_item": event["work_item"], "phase": event["kind"], "observed_at": row["received_at"],
                    "occurred_at": event["occurred_at"], "stale": row["stale"]}
            _atomic(self.directory / "state.json", state)
            return row

    def read(self, *, after_cursor=0, limit=50):
        if type(after_cursor) is not int or after_cursor < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise TeamTaskError("bounded cursor and limit required")
        state = self._state()
        rows = [row for row in state["inbox"] if row["cursor"] > after_cursor][:limit]
        return {"events": rows, "next_cursor": rows[-1]["cursor"] if rows else after_cursor,
                "agents": state["agents"], "model_calls": 0, "merge_authorized": False}

    def pending(self, *, limit=50):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise TeamTaskError("bounded outbox limit required")
        return list(self._state()["outbox"].values())[:limit]

    def receive_webhook(self, body: bytes, *, signature: str, delivery_id: str,
                        secret: bytes, branch: str, event_type: str = "push", api=None):
        """Consume a queued GitHub push, fetching only pinned task event blobs.

        This is an explicit receiver adapter, not a deployed listener or Codex
        execution bridge. A webhook HTTP listener should acknowledge its durable
        queue first, then call this bounded consumer outside the request handler.
        """
        validated = validate_webhook(body, signature=signature, secret=secret, delivery_id=delivery_id)
        payload = validated["payload"]
        if not isinstance(payload, dict) or event_type != "push":
            raise TeamTaskError("only GitHub push deliveries are supported")
        repository, sender = payload.get("repository"), payload.get("sender")
        if not isinstance(repository, dict) or not isinstance(sender, dict):
            raise TeamTaskError("structured webhook repository and sender required")
        if (str(repository.get("full_name", "")).lower() != self.task.repo
                or payload.get("ref") != "refs/heads/" + _branch(branch)):
            raise TeamTaskError("webhook repository or branch differs from the selected task")
        actor = _login(sender.get("login"))
        if actor not in self.task.inspect().get("members", {}):
            raise TeamTaskError("webhook publisher is not a task member")
        head = _sha(payload.get("after"))
        prefix = f".kaggle-agent/team-tasks/{self.task.task_id}/events/"
        commits = payload.get("commits")
        if not isinstance(commits, list) or len(commits) > 100:
            raise TeamTaskError("bounded GitHub commit list required")
        paths = set()
        for commit in commits:
            if not isinstance(commit, dict):
                raise TeamTaskError("invalid webhook commit entry")
            for field in ("added", "modified"):
                values = commit.get(field, [])
                if not isinstance(values, list) or any(not isinstance(path, str) for path in values):
                    raise TeamTaskError("invalid webhook changed-file list")
                for path in values:
                    if path.startswith(prefix) and re.fullmatch(r"[a-f0-9]{32}\.json", path[len(prefix):]):
                        paths.add(path)
        if len(paths) > 32:
            raise TeamTaskError("delivery has too many task events; reconcile explicitly")
        self.directory.mkdir(parents=True, exist_ok=True)
        with _lock(self.directory / "delivery.lock"):
            state = self._state()
            previous = state["deliveries"].get(delivery_id)
            if previous and previous["body_sha256"] != validated["body_sha256"]:
                raise TeamTaskError("delivery ID reused for different signed content")
            if previous and previous["status"] == "complete":
                return dict(previous, duplicate=True, ok=True, model_calls=0, merge_authorized=False)
            # Persist before network I/O; an interruption does not discard delivery identity.
            with _lock(self.directory / "events.lock"):
                state = self._state()
                state["deliveries"][delivery_id] = {"body_sha256": validated["body_sha256"],
                    "status": "pending", "head_sha": head, "event_ids": []}
                _atomic(self.directory / "state.json", state)
            if api is None:
                import github_sync
                api = github_sync.api
            received = []
            for path in sorted(paths):
                record, error, status = api("GET", f"/repos/{self.task.repo}/contents/{path}?ref={quote(head, safe='')}")
                if status != 200:
                    return {"ok": False, "pending_delivery": True, "status": status,
                            "delivery_id": delivery_id, "received_event_ids": received,
                            "model_calls": 0, "remote_writes": 0}
                try:
                    if not isinstance(record, dict) or record.get("encoding") != "base64" or len(record["content"]) > 96 * 1024:
                        raise ValueError()
                    raw = base64.b64decode("".join(record["content"].split()), validate=True)
                    if len(raw) > 64 * 1024:
                        raise ValueError()
                    blob = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
                    if blob != record["sha"]:
                        raise ValueError()
                    event = json.loads(raw)
                except (KeyError, TypeError, ValueError, UnicodeDecodeError) as exc:
                    raise TeamTaskError("invalid immutable task event blob") from exc
                if not isinstance(event, dict) or event.get("event_id") != path[len(prefix):-5]:
                    raise TeamTaskError("event ID differs from its immutable repository path")
                self.receive(event, authenticated_actor=actor)
                received.append(event["event_id"])
            with _lock(self.directory / "events.lock"):
                state = self._state()
                result = {"body_sha256": validated["body_sha256"], "status": "complete",
                          "head_sha": head, "event_ids": received}
                state["deliveries"][delivery_id] = result
                _atomic(self.directory / "state.json", state)
            return dict(result, ok=True, model_calls=0, remote_writes=0, merge_authorized=False)

    def webhook_file(self, *, payload_file, signature, delivery_id, branch, event_type="push"):
        """CLI adapter; the shared JSON never contains the webhook secret."""
        secret = os.environ.get("RELAX_AGENT_WEBHOOK_SECRET")
        if not secret:
            raise TeamTaskError("RELAX_AGENT_WEBHOOK_SECRET is required in the local environment")
        with Path(payload_file).open("rb") as stream:
            body = stream.read(256 * 1024 + 1)
        return self.receive_webhook(body, signature=signature, delivery_id=delivery_id,
                                    secret=secret.encode(), branch=branch, event_type=event_type)


def validate_webhook(body: bytes, *, signature: str, secret: bytes, delivery_id: str):
    """Validate the GitHub delivery before a caller queues pinned event fetches.

    This pure boundary does not deploy a receiver, trust a payload's code, contact
    Codex, or make the notification itself an approval.
    """
    if not secret or len(body) > 256 * 1024 or not re.fullmatch(r"[A-Za-z0-9-]{16,80}", delivery_id):
        raise TeamTaskError("bounded signed webhook delivery required")
    expected = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
    if not isinstance(signature, str) or not hmac.compare_digest(expected, signature):
        raise TeamTaskError("webhook signature verification failed")
    payload = json.loads(body)
    return {"delivery_id": delivery_id, "body_sha256": hashlib.sha256(body).hexdigest(), "payload": payload}

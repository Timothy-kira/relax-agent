"""Local-first team task ledger and explicit GitHub Contents CAS transport.

No import, ledger operation or event delivery executes shared text or contacts GitHub.
Identity and CI assertions in a local ledger are review records, not GitHub permissions.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote, urlparse

SCHEMA_VERSION = 1
WORK_STATUSES = {"pending", "in_progress", "complete"}
TASK_STATUSES = {
    "in_progress", "ready_for_review", "approved", "integration_failed",
    "ready_to_merge", "merged",
}
_LOGIN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?$", re.I)
_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,79}$", re.I)
_SHA = re.compile(r"^[0-9a-f]{40}$")


class TeamTaskError(ValueError):
    """A rejected task operation, safe to report to a caller."""


class RevisionConflict(TeamTaskError):
    """The caller must read and reconcile before issuing a new operation."""


def canonical_repo(value: str) -> str:
    value = value.strip().removesuffix(".git")
    if value.startswith("https://github.com/"):
        value = value[len("https://github.com/"):].rstrip("/")
    parts = value.split("/")
    if len(parts) != 2 or not all(_ID.fullmatch(part) for part in parts):
        raise TeamTaskError("repo must be a GitHub owner/repository or HTTPS URL")
    return value.lower()


def _login(value: str) -> str:
    if not isinstance(value, str) or not _LOGIN.fullmatch(value):
        raise TeamTaskError("invalid GitHub login")
    return value.lower()


def _sha(value: str) -> str:
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise TeamTaskError("a full lowercase 40-character Git commit SHA is required")
    return value


def _relative(value: str) -> str:
    if not isinstance(value, str) or not value or "\\" in value or ":" in value:
        raise TeamTaskError("scope must be a repository-relative POSIX path")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or str(path) != value:
        raise TeamTaskError("scope must be a normalized repository-relative path")
    return value


def _branch(value: str) -> str:
    if (not isinstance(value, str) or not value or value.startswith(("-", "/"))
            or value.endswith(("/", ".", ".lock")) or ".." in value or "@{" in value
            or any(c.isspace() or ord(c) < 32 or c in "~^:?*[\\" for c in value)
            or "//" in value):
        raise TeamTaskError("invalid Git branch")
    return value


def _artifacts(values: list[dict[str, str]], repo: str) -> list[dict[str, str]]:
    result = []
    for artifact in values:
        if set(artifact) != {"url", "sha256"}:
            raise TeamTaskError("artifact requires only url and sha256")
        digest = artifact["sha256"]
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise TeamTaskError("artifact requires a SHA-256 content hash")
        url = urlparse(artifact["url"])
        prefix = f"/{repo}/blob/"
        rest = url.path[len(prefix):] if url.path.lower().startswith(prefix) else ""
        if (url.scheme != "https" or url.netloc != "github.com" or url.query
                or url.fragment or not rest or "/" not in rest):
            raise TeamTaskError("artifact URL must pin this repository's full commit SHA")
        commit, path = rest.split("/", 1)
        _sha(commit)
        _relative(path)
        result.append({"url": artifact["url"], "sha256": digest})
    return result


def _atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    try:
        with temp.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, sort_keys=True, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def _lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    # A lock another writer holds stays an immediate busy signal. Only the hand-off window, where
    # Windows answers an exclusive create with access denied while the previous holder's lock
    # file is still marked for deletion, is worth waiting out; a ledger directory that is never
    # writable still surfaces as PermissionError rather than as a busy ledger.
    deadline = time.monotonic() + 1.0
    while True:
        try:
            descriptor = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            break
        except FileExistsError as exc:
            raise RevisionConflict("ledger busy; read again before retrying") from exc
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)
    try:
        yield
    finally:
        os.close(descriptor)
        path.unlink()


class TeamTasks:
    def __init__(self, repo: str, task_id: str, store_root: str | Path | None = None):
        self.repo = canonical_repo(repo)
        if not isinstance(task_id, str) or not _ID.fullmatch(task_id):
            raise TeamTaskError("invalid task_id")
        self.task_id = task_id
        home = store_root or os.environ.get("KAGGLE_AGENT_HOME") or Path.home() / ".kaggle-agent"
        repo_key = hashlib.sha256(self.repo.encode()).hexdigest()
        self.directory = Path(home) / "team-tasks" / repo_key / task_id
        self.shared_path = self.directory / "task.json"
        self.local_path = self.directory / "local.json"
        self.events_path = self.directory / "events.json"
        self.remote_path = f".kaggle-agent/team-tasks/{task_id}/task.json"

    def inspect(self) -> dict[str, Any]:
        if not self.shared_path.exists():
            return {"needs_setup": True, "repo": self.repo, "task_id": self.task_id,
                    "required": ["members", "leaders", "quorum", "requirements_revision",
                                 "base_source_commit", "required_checks", "work_items"]}
        with self.shared_path.open(encoding="utf-8") as handle:
            data = json.load(handle)
        if (data.get("schema_version") != SCHEMA_VERSION or data.get("repo") != self.repo
                or data.get("task_id") != self.task_id):
            raise TeamTaskError("task schema or discovery identity does not match")
        return data

    def init(self, *, actor: str, members: list[dict[str, Any]], leaders: list[str],
             quorum: int, requirements_revision: str, base_source_commit: str,
             required_checks: list[str], work_items: list[dict[str, Any]]) -> dict[str, Any]:
        actor = _login(actor)
        people = {}
        for member in members:
            if set(member) != {"github_login", "roles"}:
                raise TeamTaskError("member requires github_login and roles")
            login = _login(member["github_login"])
            roles = member["roles"]
            if (login in people or not isinstance(roles, list) or not roles
                    or not set(roles) <= {"contributor", "reviewer", "leader"}):
                raise TeamTaskError("duplicate member or invalid roles")
            people[login] = {"github_login": login, "roles": sorted(set(roles))}
        leaders = [_login(login) for login in leaders]
        if (not leaders or len(set(leaders)) != len(leaders) or actor not in people
                or any(login not in people for login in leaders)):
            raise TeamTaskError("initializer and distinct explicit leaders must be task members")
        if {login for login, member in people.items() if "leader" in member["roles"]} != set(leaders):
            raise TeamTaskError("leader roles must exactly match the leader policy")
        if isinstance(quorum, bool) or not isinstance(quorum, int) or not 1 <= quorum <= len(leaders):
            raise TeamTaskError("quorum must satisfy 1 <= k <= number of leaders")
        if not isinstance(requirements_revision, str) or not requirements_revision.strip():
            raise TeamTaskError("requirements_revision is required")
        if (not isinstance(required_checks, list) or not required_checks
                or any(not isinstance(name, str) or not name.strip() for name in required_checks)
                or len(set(required_checks)) != len(required_checks)):
            raise TeamTaskError("explicit distinct required CI checks are required")
        items = {}
        for item in work_items:
            if set(item) != {"id", "responsibility", "depends_on", "scope_paths", "branch"}:
                raise TeamTaskError("work item requires id, responsibility, depends_on, scope_paths, branch")
            identifier = item["id"]
            if not isinstance(identifier, str) or not _ID.fullmatch(identifier) or identifier in items:
                raise TeamTaskError("invalid or duplicate work item id")
            if not isinstance(item["responsibility"], str) or not item["responsibility"].strip():
                raise TeamTaskError("work responsibility is required")
            if not isinstance(item["scope_paths"], list) or not item["scope_paths"]:
                raise TeamTaskError("work scope_paths are required")
            items[identifier] = dict(item, scope_paths=[_relative(p) for p in item["scope_paths"]],
                                     branch=_branch(item["branch"]), owner=None,
                                     revision=0, status="pending", artifacts=[])
        if not items:
            raise TeamTaskError("at least one work item is required")
        for identifier, item in items.items():
            dependencies = item["depends_on"]
            if (not isinstance(dependencies, list) or any(dep not in items for dep in dependencies)
                    or identifier in dependencies or len(set(dependencies)) != len(dependencies)):
                raise TeamTaskError("invalid work dependencies")
        def visit(identifier, active, visited):
            if identifier in active:
                raise TeamTaskError("work dependency cycle")
            if identifier in visited:
                return
            for dependency in items[identifier]["depends_on"]:
                visit(dependency, active | {identifier}, visited)
            visited.add(identifier)
        visited: set[str] = set()
        for identifier in items:
            visit(identifier, set(), visited)
        data = {"schema_version": SCHEMA_VERSION, "repo": self.repo, "task_id": self.task_id,
                "revision": 1, "requirements_revision": requirements_revision,
                "base_source_commit": _sha(base_source_commit), "members": people,
                "policy": {"revision": 1, "leader_ids": leaders, "approval_quorum": quorum,
                           "required_checks": required_checks},
                "status": "in_progress", "work_items": items, "candidate": None,
                "approvals": {}, "ci_evidence": [], "merge_evidence": None}
        with _lock(self.directory / "ledger.lock"):
            if self.shared_path.exists():
                raise RevisionConflict("task already exists; inspect it instead of reinitializing")
            _atomic(self.shared_path, data)
        self.event(event_id="revision-1", direction="outbox", kind="task_updated", revision=1)
        return copy.deepcopy(data)

    def join(self, *, actor: str, workspace: str) -> dict[str, Any]:
        data = self.inspect()
        self._member(data, actor)
        workspace_path = Path(workspace).expanduser().resolve()
        if not workspace_path.is_dir():
            raise TeamTaskError("local workspace must exist")
        with _lock(self.directory / "local.lock"):
            local = json.loads(self.local_path.read_text(encoding="utf-8")) if self.local_path.exists() else {}
            local[_login(actor)] = {"workspace": str(workspace_path)}
            _atomic(self.local_path, local)
        return {"repo": self.repo, "task_id": self.task_id, "actor": _login(actor), "joined": True}

    @staticmethod
    def _member(data: dict[str, Any], actor: str, leader: bool = False) -> str:
        actor = _login(actor)
        if actor not in data.get("members", {}):
            raise TeamTaskError("actor is not a task member")
        if leader and actor not in data["policy"]["leader_ids"]:
            raise TeamTaskError("operation requires a designated leader")
        return actor

    def _mutate(self, actor, expected_revision, operation, *, leader=False):
        with _lock(self.directory / "ledger.lock"):
            data = self.inspect()
            if data.get("needs_setup"):
                raise TeamTaskError("task requires setup")
            actor = self._member(data, actor, leader)
            if type(expected_revision) is not int or data["revision"] != expected_revision:
                raise RevisionConflict("shared revision conflict; inspect and reconcile before retrying")
            if data["status"] == "merged":
                raise TeamTaskError("merged task is immutable")
            operation(data, actor)
            data["revision"] += 1
            _atomic(self.shared_path, data)
        self.event(event_id=f"revision-{data['revision']}", direction="outbox",
                   kind="task_updated", revision=data["revision"])
        return copy.deepcopy(data)

    @staticmethod
    def _item(data, item_id, expected_item_revision):
        if item_id not in data["work_items"]:
            raise TeamTaskError("unknown work item")
        item = data["work_items"][item_id]
        if type(expected_item_revision) is not int or item["revision"] != expected_item_revision:
            raise RevisionConflict("work item revision conflict")
        return item

    def claim(self, *, actor: str, item_id: str, expected_revision: int,
              expected_item_revision: int) -> dict[str, Any]:
        def operation(data, login):
            item = self._item(data, item_id, expected_item_revision)
            if item["owner"] not in (None, login):
                raise TeamTaskError("work already owned; elapsed time never releases an owner")
            if any(data["work_items"][dep]["status"] != "complete" for dep in item["depends_on"]):
                raise TeamTaskError("work dependencies are incomplete")
            item.update(owner=login, status="in_progress", revision=item["revision"] + 1)
            self._invalidate(data)
        return self._mutate(actor, expected_revision, operation)

    @staticmethod
    def _invalidate(data):
        data.update(status="in_progress", candidate=None, ci_evidence=[], approvals={})

    def update(self, *, actor: str, item_id: str, expected_revision: int,
               expected_item_revision: int, status: str,
               artifacts: list[dict[str, str]] | None = None) -> dict[str, Any]:
        if status not in WORK_STATUSES:
            raise TeamTaskError("only work item progress statuses may be updated")
        def operation(data, login):
            item = self._item(data, item_id, expected_item_revision)
            if item["owner"] != login:
                raise TeamTaskError("only the claimed owner may update work")
            was_complete = item["status"] == "complete"
            previous_artifacts = item["artifacts"]
            item.update(status=status, revision=item["revision"] + 1)
            if artifacts is not None:
                item["artifacts"] = _artifacts(artifacts, self.repo)
            if status == "complete" and not item["artifacts"]:
                raise TeamTaskError("completed work requires commit-pinned hashed artifacts")
            if was_complete and (status != "complete" or item["artifacts"] != previous_artifacts):
                # A repaired dependency invalidates earlier downstream verification.
                # Preserve owners, but force them to refresh their work revision.
                changed = {item_id}
                while True:
                    descendants = {key for key, other in data["work_items"].items()
                                   if key not in changed and set(other["depends_on"]) & changed}
                    if not descendants:
                        break
                    for key in descendants:
                        other = data["work_items"][key]
                        other.update(status="pending", artifacts=[], revision=other["revision"] + 1)
                    changed.update(descendants)
            self._invalidate(data)
        return self._mutate(actor, expected_revision, operation)

    def propose(self, *, actor: str, expected_revision: int, head_sha: str,
                integration_base_sha: str, branch: str,
                requirements_revision: str, policy_revision: int,
                artifacts: list[dict[str, str]]) -> dict[str, Any]:
        candidate = {"head_sha": _sha(head_sha), "integration_base_sha": _sha(integration_base_sha),
                     "branch": _branch(branch), "requirements_revision": requirements_revision,
                     "policy_revision": policy_revision, "artifacts": _artifacts(artifacts, self.repo)}
        if not candidate["artifacts"]:
            raise TeamTaskError("candidate requires commit-pinned hashed artifacts")
        def operation(data, login):
            if any(item["status"] != "complete" for item in data["work_items"].values()):
                raise TeamTaskError("all work dependencies must be complete before proposal")
            if (requirements_revision != data["requirements_revision"]
                    or type(policy_revision) is not int or policy_revision != data["policy"]["revision"]):
                raise TeamTaskError("proposal requirement or policy revision is stale")
            data.update(candidate=candidate, status="ready_for_review", ci_evidence=[])
        return self._mutate(actor, expected_revision, operation)

    @staticmethod
    def _binding(data):
        candidate = data.get("candidate")
        if not candidate:
            raise TeamTaskError("no current candidate")
        if (candidate["requirements_revision"] != data["requirements_revision"]
                or candidate["policy_revision"] != data["policy"]["revision"]):
            raise TeamTaskError("candidate requirement or policy revision is stale")
        return {name: candidate[name] for name in ("head_sha", "integration_base_sha",
                                                  "requirements_revision", "policy_revision")}

    @classmethod
    def _voters(cls, data):
        binding = cls._binding(data)
        return sorted(login for login, vote in data["approvals"].items()
                      if login in data["policy"]["leader_ids"] and vote.get("approved") is True
                      and vote.get("binding") == binding)

    def approve(self, *, actor: str, expected_revision: int, head_sha: str,
                integration_base_sha: str, requirements_revision: str,
                policy_revision: int, approved: bool = True) -> dict[str, Any]:
        if type(approved) is not bool:
            raise TeamTaskError("approved must be a boolean; false explicitly revokes")
        binding = {"head_sha": _sha(head_sha), "integration_base_sha": _sha(integration_base_sha),
                   "requirements_revision": requirements_revision, "policy_revision": policy_revision}
        def operation(data, login):
            if binding != self._binding(data) or type(policy_revision) is not int:
                raise TeamTaskError("approval is for a stale candidate or requirement/policy revision")
            data["approvals"][login] = {"approved": approved, "binding": binding}
            data["status"] = ("approved" if len(self._voters(data)) >= data["policy"]["approval_quorum"]
                              else "ready_for_review")
        return self._mutate(actor, expected_revision, operation, leader=True)

    def merge_check(self, *, actor: str, expected_revision: int,
                    ci_evidence: list[dict[str, Any]]) -> dict[str, Any]:
        """Record exact-candidate evidence; never merge, launch CI or run commands."""
        def operation(data, login):
            binding = self._binding(data)
            checks = {}
            for evidence in ci_evidence:
                if set(evidence) != {"name", "conclusion", "url", "binding"}:
                    raise TeamTaskError("CI evidence requires name, conclusion, url and exact binding")
                url = urlparse(evidence["url"])
                if (evidence["binding"] != binding or url.scheme != "https"
                        or url.netloc != "github.com" or url.query or url.fragment
                        or not re.fullmatch(rf"/{re.escape(self.repo)}/actions/runs/[0-9]+(?:/job/[0-9]+)?", url.path)):
                    raise TeamTaskError("CI evidence must pin this candidate and a repository Actions run")
                if evidence["name"] in checks or evidence["conclusion"] not in {"success", "failure", "cancelled", "pending"}:
                    raise TeamTaskError("duplicate CI name or unsupported conclusion")
                checks[evidence["name"]] = evidence["conclusion"]
            data["ci_evidence"] = copy.deepcopy(ci_evidence)
            complete = all(item["status"] == "complete" for item in data["work_items"].values())
            passed = complete and all(checks.get(name) == "success" for name in data["policy"]["required_checks"])
            enough = len(self._voters(data)) >= data["policy"]["approval_quorum"]
            if not passed:
                data["status"] = "integration_failed"
            elif enough:
                data["status"] = "ready_to_merge"
            else:
                data["status"] = "ready_for_review"
        return self._mutate(actor, expected_revision, operation)

    def record_merge(self, *, actor: str, expected_revision: int, merge_commit_sha: str,
                     merge_url: str) -> dict[str, Any]:
        """Record a leader's externally performed merge; this does not perform a merge."""
        sha = _sha(merge_commit_sha)
        if merge_url != f"https://github.com/{self.repo}/commit/{sha}":
            raise TeamTaskError("merge evidence must link the exact repository commit")
        def operation(data, login):
            if data["status"] != "ready_to_merge":
                raise TeamTaskError("merge may only be recorded after exact-candidate checks and quorum")
            data.update(status="merged", merge_evidence={"commit_sha": sha, "url": merge_url,
                                                        "recorded_by": login, "binding": self._binding(data)})
        return self._mutate(actor, expected_revision, operation, leader=True)

    def event(self, *, event_id: str, direction: str, kind: str,
              revision: int) -> dict[str, Any]:
        """Deduplicated durable hints, consumed explicitly; no commands or model wakeups."""
        if (not isinstance(event_id, str) or not _ID.fullmatch(event_id)
                or direction not in {"inbox", "outbox"}
                or kind not in {"task_updated", "review_requested", "approval_updated", "sync_pending"}
                or type(revision) is not int or revision < 1):
            raise TeamTaskError("invalid event metadata")
        with _lock(self.directory / "events.lock"):
            state = json.loads(self.events_path.read_text(encoding="utf-8")) if self.events_path.exists() else {"inbox": {}, "outbox": {}}
            if event_id in state[direction]:
                old = state[direction][event_id]
                if old["kind"] != kind or old["revision"] != revision:
                    raise RevisionConflict("event_id already belongs to different event metadata")
                return {"event_id": event_id, "duplicate": True}
            state[direction][event_id] = {"kind": kind, "revision": revision, "status": "pending"}
            _atomic(self.events_path, state)
        return {"event_id": event_id, "duplicate": False, "status": "pending"}

    def _transport_state(self):
        path = self.directory / "transport.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def sync(self, *, actor: str, branch: str, authorized: bool = False,
             api=None) -> dict[str, Any]:
        """Publish through the last observed remote blob, preserving offline work."""
        transport = GitHubTaskCAS(self.repo, self.task_id, branch, api=api)
        with _lock(self.directory / "sync.lock"):
            state = self._transport_state()
            if state and state["branch"] != branch:
                raise TeamTaskError("remote branch differs from the local discovery mapping")
            if not state:
                remote, error, status = transport.read()
                if status == 0:
                    _atomic(self.directory / "sync-status.json", {"pending_sync": True,
                            "needs_online": True, "error": error})
                    return {"pending_sync": True, "needs_online": True, "error": error}
                if status != 404:
                    return {"pending_sync": True, "needs_refresh": True, "status": status,
                            "error": "read and reconcile the existing remote task before publishing"}
                state = {"branch": branch, "remote_sha": None, "remote_revision": 0}
                _atomic(self.directory / "transport.json", state)
            data = self.inspect()
            if data.get("needs_setup"):
                return data
            if data["revision"] < state["remote_revision"]:
                raise RevisionConflict("local revision predates the last observed remote revision")
            if data["revision"] == state["remote_revision"]:
                return {"pending_sync": False, "published_revision": data["revision"],
                        "authority": "local_assertions_unverified"}
            result = transport.compare_and_swap(actor=actor, content=data,
                                                expected_sha=state["remote_sha"], authorized=authorized)
            if result["status"] not in {200, 201}:
                _atomic(self.directory / "sync-status.json", {"pending_sync": True,
                        "needs_online": result["status"] == 0, "status": result["status"],
                        "error": result["error"], "needs_reconciliation": result["needs_reconciliation"]})
                return dict(result, pending_sync=True, needs_online=result["status"] == 0)
            remote_sha = result["data"].get("content", {}).get("sha")
            _sha(remote_sha)
            state.update(remote_sha=remote_sha, remote_revision=data["revision"])
            _atomic(self.directory / "transport.json", state)
            self._ack_outbox(data["revision"])
            _atomic(self.directory / "sync-status.json", {"pending_sync": False,
                    "published_revision": data["revision"], "remote_sha": remote_sha})
            return {"pending_sync": False, "published_revision": data["revision"],
                    "remote_sha": remote_sha, "authority": "local_assertions_unverified"}

    def _ack_outbox(self, revision):
        with _lock(self.directory / "events.lock"):
            if not self.events_path.exists():
                return
            events = json.loads(self.events_path.read_text(encoding="utf-8"))
            for event in events["outbox"].values():
                if event["revision"] <= revision:
                    event["status"] = "published"
            _atomic(self.events_path, events)

    def refresh(self, *, branch: str, api=None) -> dict[str, Any]:
        """Discover by canonical repo/task ID; never overwrite pending local changes."""
        transport = GitHubTaskCAS(self.repo, self.task_id, branch, api=api)
        remote, error, status = transport.read()
        if status != 200:
            return {"pending_sync": True, "needs_online": status == 0,
                    "needs_setup": status == 404, "status": status, "error": error}
        try:
            content = json.loads(base64.b64decode(remote["content"], validate=False).decode("utf-8"))
            remote_sha = _sha(remote["sha"])
        except (KeyError, TypeError, ValueError, UnicodeDecodeError) as exc:
            raise TeamTaskError("invalid remote task contents") from exc
        _validate_remote(content, self.repo, self.task_id)
        with _lock(self.directory / "sync.lock"):
            with _lock(self.directory / "ledger.lock"):
                state = self._transport_state()
                if state and state["branch"] != branch:
                    raise TeamTaskError("remote branch differs from the local discovery mapping")
                local = self.inspect()
                if not local.get("needs_setup"):
                    if local["policy"] != content["policy"] or local["members"] != content["members"]:
                        raise TeamTaskError("remote policy/member change requires a new reviewed task")
                    if any(local[key] != content[key] for key in ("requirements_revision", "base_source_commit")):
                        raise TeamTaskError("remote requirement/base contract change requires a new reviewed task")
                    if local != content and local["revision"] != state.get("remote_revision"):
                        raise RevisionConflict("pending local changes; reconcile explicitly before refresh")
                    if content["revision"] < local["revision"]:
                        raise RevisionConflict("remote revision moved backwards")
                    if content["revision"] == local["revision"] and content != local:
                        raise RevisionConflict("same revision has different task content")
                _atomic(self.shared_path, content)
                _atomic(self.directory / "transport.json", {"branch": branch,
                        "remote_sha": remote_sha, "remote_revision": content["revision"]})
            self.event(event_id=f"remote-{remote_sha}", direction="inbox",
                       kind="task_updated", revision=content["revision"])
            self._ack_outbox(content["revision"])
        return {"pending_sync": False, "received_revision": content["revision"],
                "authority": "local_assertions_unverified", "result": content}

    def sync_status(self):
        """Local delivery status; published means GitHub accepted it, not peer receipt."""
        data = self.inspect()
        state = self._transport_state()
        path = self.directory / "sync-status.json"
        status = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        pending = not data.get("needs_setup") and data["revision"] != state.get("remote_revision", 0)
        return dict(status, pending_sync=pending, remote_revision=state.get("remote_revision", 0),
                    local_revision=data.get("revision"), authority="local_assertions_unverified")


def _validate_remote(data, repo, task_id):
    """Reject extra shared fields, especially accidental local settings/credentials."""
    fields = {"schema_version", "repo", "task_id", "revision", "requirements_revision",
              "base_source_commit", "members", "policy", "status", "work_items",
              "candidate", "approvals", "ci_evidence", "merge_evidence"}
    if (not isinstance(data, dict) or set(data) != fields or data["schema_version"] != SCHEMA_VERSION
            or data["repo"] != repo or data["task_id"] != task_id
            or type(data["revision"]) is not int or data["revision"] < 1
            or data["status"] not in TASK_STATUSES):
        raise TeamTaskError("invalid remote task schema/identity")
    _sha(data["base_source_commit"])
    policy = data["policy"]
    if (not isinstance(policy, dict) or set(policy) != {"revision", "leader_ids", "approval_quorum", "required_checks"}
            or type(policy["revision"]) is not int or policy["revision"] < 1
            or not isinstance(policy["leader_ids"], list) or not policy["leader_ids"]
            or len(set(policy["leader_ids"])) != len(policy["leader_ids"])
            or type(policy["approval_quorum"]) is not int
            or not 1 <= policy["approval_quorum"] <= len(policy["leader_ids"])
            or not isinstance(policy["required_checks"], list) or not policy["required_checks"]):
        raise TeamTaskError("invalid remote leader/quorum policy")
    for login, member in data["members"].items():
        if (_login(login) != login or set(member) != {"github_login", "roles"}
                or member["github_login"] != login or not isinstance(member["roles"], list)
                or not set(member["roles"]) <= {"leader", "reviewer", "contributor"}):
            raise TeamTaskError("invalid remote member")
    if set(policy["leader_ids"]) != {login for login, m in data["members"].items() if "leader" in m["roles"]}:
        raise TeamTaskError("remote leaders do not match designated member roles")
    for identifier, item in data["work_items"].items():
        if (not _ID.fullmatch(identifier) or set(item) != {"id", "responsibility", "depends_on", "scope_paths",
                "branch", "owner", "revision", "status", "artifacts"} or item["id"] != identifier
                or item["status"] not in WORK_STATUSES or type(item["revision"]) is not int
                or (item["owner"] is not None and item["owner"] not in data["members"])):
            raise TeamTaskError("invalid remote work item")
        for path in item["scope_paths"]:
            _relative(path)
        _branch(item["branch"])
        _artifacts(item["artifacts"], repo)
        if any(dependency not in data["work_items"] for dependency in item["depends_on"]):
            raise TeamTaskError("unknown remote dependency")
    if data["candidate"] is not None:
        candidate = data["candidate"]
        if set(candidate) != {"head_sha", "integration_base_sha", "branch", "requirements_revision", "policy_revision", "artifacts"}:
            raise TeamTaskError("invalid remote candidate")
        _sha(candidate["head_sha"])
        _sha(candidate["integration_base_sha"])
        _branch(candidate["branch"])
        _artifacts(candidate["artifacts"], repo)
        if (candidate["requirements_revision"] != data["requirements_revision"]
                or type(candidate["policy_revision"]) is not int
                or candidate["policy_revision"] != policy["revision"]):
            raise TeamTaskError("remote candidate requirement or policy revision is stale")
    binding_fields = {"head_sha", "integration_base_sha", "requirements_revision", "policy_revision"}
    def validate_binding(binding):
        if not isinstance(binding, dict) or set(binding) != binding_fields:
            raise TeamTaskError("invalid remote approval/CI binding")
        _sha(binding["head_sha"])
        _sha(binding["integration_base_sha"])
        if type(binding["policy_revision"]) is not int or not isinstance(binding["requirements_revision"], str):
            raise TeamTaskError("invalid remote binding revisions")
    for login, vote in data["approvals"].items():
        if (login not in policy["leader_ids"] or set(vote) != {"approved", "binding"}
                or type(vote["approved"]) is not bool):
            raise TeamTaskError("invalid remote approval record")
        validate_binding(vote["binding"])
    for evidence in data["ci_evidence"]:
        if set(evidence) != {"name", "conclusion", "url", "binding"}:
            raise TeamTaskError("invalid remote CI evidence")
        validate_binding(evidence["binding"])
        url = urlparse(evidence["url"])
        if (url.scheme != "https" or url.netloc != "github.com" or url.query or url.fragment
                or not re.fullmatch(rf"/{re.escape(repo)}/actions/runs/[0-9]+(?:/job/[0-9]+)?", url.path)):
            raise TeamTaskError("invalid remote CI URL")
    if data["merge_evidence"] is not None:
        evidence = data["merge_evidence"]
        if set(evidence) != {"commit_sha", "url", "recorded_by", "binding"}:
            raise TeamTaskError("invalid remote merge record")
        validate_binding(evidence["binding"])
        _sha(evidence["commit_sha"])
        if (evidence["recorded_by"] not in policy["leader_ids"]
                or evidence["url"] != f"https://github.com/{repo}/commit/{evidence['commit_sha']}"):
            raise TeamTaskError("invalid remote merge evidence")


def github_review_quorum(*, policy: dict[str, Any], binding: dict[str, Any],
                         pull_request: dict[str, Any], reviews: list[dict[str, Any]]) -> dict[str, Any]:
    """Map GitHub responses, using a separately fetched commit-pinned policy.

    The caller must fetch ALL review pages, the current PR and protected policy via
    GitHubTaskCAS.review_authority. Shared task approvals are deliberately ignored.
    """
    if (pull_request.get("head", {}).get("sha") != binding["head_sha"]
            or pull_request.get("base", {}).get("sha") != binding["integration_base_sha"]):
        return {"approved": False, "reason": "candidate_or_base_changed", "approvers": []}
    leaders = set(policy["leader_ids"])
    latest = {}
    for review in sorted(reviews, key=lambda record: record["id"]):
        login = review.get("user", {}).get("login", "").lower()
        if login not in leaders:
            continue
        # COMMENTED does not dismiss a submitted approval. Dismissed/rejected reviews do.
        if review.get("state") in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
            latest[login] = review
    voters = []
    for login, review in latest.items():
        if review.get("state") != "APPROVED" or review.get("commit_id") != binding["head_sha"]:
            continue
        # GitHub's commit_id does not bind a review to a moving integration base.
        marker = "kaggle-team-approval:"
        lines = (review.get("body") or "").splitlines()
        attestations = [line[len(marker):] for line in lines if line.startswith(marker)]
        try:
            exact = len(attestations) == 1 and json.loads(attestations[0]) == binding
        except (ValueError, TypeError):
            exact = False
        if exact:
            voters.append(login)
    voters.sort()
    return {"approved": len(voters) >= policy["approval_quorum"], "approvers": voters,
            "quorum": policy["approval_quorum"], "authority": "github_reviews"}


class GitHubTaskCAS:
    """Opt-in transport draft. Callers supply explicit branch and prior blob SHA.

    This does not activate remote team synchronization or turn editable JSON into an
    authenticated approval service. It never fetches a new SHA and overwrites it.
    """
    def __init__(self, repo: str, task_id: str, branch: str, api=None):
        self.repo = canonical_repo(repo)
        if not _ID.fullmatch(task_id):
            raise TeamTaskError("invalid task_id")
        self.path = f".kaggle-agent/team-tasks/{task_id}/task.json"
        self.branch = _branch(branch)
        if api is None:
            import github_sync
            api = github_sync.api
        self.api = api

    def read(self):
        return self.api("GET", f"/repos/{self.repo}/contents/{self.path}?ref={quote(self.branch, safe='')}")

    def review_authority(self, *, pull_number: int, policy_commit_sha: str,
                         binding: dict[str, Any]) -> dict[str, Any]:
        """Read native reviewers against an independently reviewed pinned policy.

        The user must obtain the policy commit from their protected policy branch,
        not the candidate. Repository branch protection remains the merge boundary.
        """
        _sha(policy_commit_sha)
        if type(pull_number) is not int or pull_number < 1:
            raise TeamTaskError("positive pull request number required")
        record, error, status = self.api("GET", f"/repos/{self.repo}/contents/{self.path}?ref={policy_commit_sha}")
        if status != 200:
            return {"approved": False, "needs_online": status == 0, "status": status, "error": error}
        try:
            protected = json.loads(base64.b64decode(record["content"]).decode("utf-8"))
        except (KeyError, ValueError, UnicodeDecodeError) as exc:
            raise TeamTaskError("invalid protected task policy") from exc
        _validate_remote(protected, self.repo, self.path.split("/")[-2])
        if (protected["policy"]["revision"] != binding["policy_revision"]
                or protected["requirements_revision"] != binding["requirements_revision"]):
            return {"approved": False, "reason": "protected_policy_or_requirement_changed"}
        request, error, status = self.api("GET", f"/repos/{self.repo}/pulls/{pull_number}")
        if status != 200:
            return {"approved": False, "needs_online": status == 0, "status": status, "error": error}
        if (request.get("base", {}).get("repo", {}).get("full_name", "").lower() != self.repo
                or request.get("state") != "open"):
            return {"approved": False, "reason": "pull_request_is_not_open_in_this_repository"}
        reviews = []
        for page in range(1, 101):
            batch, error, status = self.api("GET", f"/repos/{self.repo}/pulls/{pull_number}/reviews?per_page=100&page={page}")
            if status != 200 or not isinstance(batch, list):
                return {"approved": False, "needs_online": status == 0, "status": status, "error": error}
            reviews.extend(batch)
            if len(batch) < 100:
                break
        else:
            return {"approved": False, "reason": "review_page_limit_requires_manual_review"}
        result = github_review_quorum(policy=protected["policy"], binding=binding,
                                      pull_request=request, reviews=reviews)
        # Reviews may change during pagination; recheck the candidate after reading them.
        current, error, status = self.api("GET", f"/repos/{self.repo}/pulls/{pull_number}")
        if (status != 200 or current.get("head", {}).get("sha") != binding["head_sha"]
                or current.get("base", {}).get("sha") != binding["integration_base_sha"]):
            return {"approved": False, "reason": "candidate_changed_during_review_read", "status": status}
        return dict(result, policy_commit_sha=policy_commit_sha, merge_authorized=False,
                    remaining=["exact_candidate_ci", "native_branch_rules", "explicit_leader_merge"])

    def compare_and_swap(self, *, actor: str, content: dict[str, Any],
                         expected_sha: str | None, authorized: bool = False):
        if authorized is not True:
            raise TeamTaskError("remote write requires explicit repository write authorization")
        login = _login(actor)
        identity, error, status = self.api("GET", "/user")
        if error or status != 200 or not isinstance(identity, dict) or identity.get("login", "").lower() != login:
            raise TeamTaskError("authenticated GitHub identity must match actor")
        if expected_sha is not None:
            _sha(expected_sha)
        if (content.get("repo") != self.repo or content.get("task_id") != self.path.split("/")[-2]
                or content.get("schema_version") != SCHEMA_VERSION):
            raise TeamTaskError("remote content identity mismatch")
        _validate_remote(content, self.repo, self.path.split("/")[-2])
        encoded = base64.b64encode((json.dumps(content, sort_keys=True, indent=2) + "\n").encode()).decode()
        body = {"message": f"Update team task {content['task_id']}", "branch": self.branch, "content": encoded}
        if expected_sha is not None:
            body["sha"] = expected_sha
        data, error, status = self.api("PUT", f"/repos/{self.repo}/contents/{self.path}", body=body)
        return {"data": data, "error": error, "status": status,
                "conflict": status in {409, 422}, "retry": False,
                "needs_reconciliation": status in {409, 422}, "sync_pending": status == 0}


def dispatch(action: str, payload: dict[str, Any]) -> dict[str, Any]:
    """CLI/MCP adapter: action plus JSON object. No defaults for leader/quorum setup."""
    args = dict(payload)
    try:
        store = TeamTasks(args.pop("repo"), args.pop("task_id"), args.pop("store_root", None))
        methods = {"init": store.init, "join": store.join, "inspect": store.inspect,
                   "claim": store.claim, "update": store.update, "propose": store.propose,
                   "approve": store.approve, "merge-check": store.merge_check,
                   "record-merge": store.record_merge, "event": store.event}
        methods.update({"sync": store.sync, "refresh": store.refresh, "sync-status": store.sync_status})
        if action not in methods:
            raise TeamTaskError("unknown team task action")
        if action == "init":
            missing = [key for key in ("actor", "members", "leaders", "quorum", "requirements_revision",
                                      "base_source_commit", "required_checks", "work_items") if key not in args]
            if missing:
                return {"ok": False, "needs_setup": True, "required": missing}
        result = methods[action](**args)
        return {"ok": True, "needs_setup": result.get("needs_setup", False),
                "authority": "local_assertions_unverified", "sync": store.sync_status(), "result": result}
    except (TeamTaskError, TypeError, KeyError) as exc:
        return {"ok": False, "needs_setup": False, "conflict": isinstance(exc, RevisionConflict),
                "error": str(exc)}

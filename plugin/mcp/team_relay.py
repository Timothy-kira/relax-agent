"""Team continuity checkpoints, reusing the existing tree and legacy records."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

import experiment_tree
import handoff
from team_tasks import TeamTaskError, _atomic, _lock

FIELDS = {"title", "url", "task", "metric", "deadline", "next", "hypothesis", "workspace",
          "account", "kernels", "quota_at_write", "constraints", "blockers", "source_version", "environment"}


def _paths(competition):
    if not isinstance(competition, str) or not experiment_tree._slug(competition):
        raise TeamTaskError("a saved task/competition key is required")
    directory = Path(experiment_tree.tree_path_resolved(competition)).parent / "team-continuity"
    return directory, directory / "checkpoint.json"


def _load(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def checkpoint(competition, *, meta=None):
    meta = dict(meta or {})
    if set(meta) - FIELDS:
        raise TeamTaskError("unknown continuity metadata field")
    directory, path = _paths(competition)
    directory.mkdir(parents=True, exist_ok=True)
    with _lock(directory / "checkpoint.lock"):
        old = _load(path) or {}
        merged = dict(old.get("meta", {}))
        merged.update(meta)
        tree = experiment_tree.load(competition)
        inner = experiment_tree._current(tree)
        # The authoritative tree is read, never rewritten by a continuity update.
        digest = hashlib.sha256(json.dumps(tree, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        result = {"schema_version": 1, "competition": competition, "meta": merged,
                  "tree_revision": tree.get("revision", 0), "tree_sha256": digest,
                  "base": inner.get("base"), "kept": [n["id"] for n in handoff.kept_chain(tree)],
                  "refuted": [n["id"] for n in handoff.refuted(tree)],
                  "document": handoff.render(competition, merged, tree),
                  "legacy_document": old.get("legacy_document", handoff.read(competition)),
                  "model_calls": 0, "cloud_allocations": 0}
        _atomic(path, result)
        return result


def status(competition=None):
    if competition is None:
        root = Path(handoff.handoff_root())
        checkpoints = []
        if root.exists():
            for directory in sorted(root.iterdir()):
                if not directory.is_dir() or directory.is_symlink():
                    continue
                value = _load(directory / "team-continuity/checkpoint.json")
                if value:
                    checkpoints.append({"competition": value["competition"], "tree_revision": value["tree_revision"]})
        return {"checkpoints": checkpoints, "legacy_tasks": handoff.list_all(), "model_calls": 0}
    directory, path = _paths(competition)
    current = _load(path)
    return {"competition": competition, "checkpoint_exists": current is not None,
            "legacy_exists": handoff.exists(competition), "checkpoint": str(path),
            "tree_revision": current.get("tree_revision") if current else None, "model_calls": 0}


def resume(competition):
    # Rebuild the small derived view from current source state; no provider reads.
    return checkpoint(competition)


def sync(competition, *, repo=None, branch=None, reviewed_sha256=None, authorized=False):
    if authorized is not True:
        raise TeamTaskError("remote continuity sync requires explicit write authorization")
    result = checkpoint(competition)
    export = {key: value for key, value in result.items() if key not in {"document", "legacy_document", "meta"}}
    export["meta"] = {key: value for key, value in result["meta"].items() if key not in {"workspace", "account"}}
    raw = (json.dumps(export, sort_keys=True, indent=2) + "\n").encode()
    text = raw.decode()
    if re.search(r"[A-Za-z]:[\\/]|(?<![:\w/])/(?!/)[^\s\"']+|file://|gh[pousr]_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{20,}", text):
        raise TeamTaskError("shared continuity contains a private path or credential pattern")
    digest = hashlib.sha256(raw).hexdigest()
    if reviewed_sha256 != digest:
        return {"needs_content_review": True, "export_sha256": digest, "export": export,
                "remote_writes": 0}
    directory, unused = _paths(competition)
    target = directory / ("shared-" + digest + ".json")
    if not target.exists():
        target.write_bytes(raw)
    from github_artifact_store import GitHubArchive, configured_archives
    if repo is None:
        mapping = configured_archives()
        if mapping["needs_setup"]:
            return {"needs_setup": True, "archive_profiles": mapping["profiles"], "remote_writes": 0}
        repo = mapping["selected"]["repo"]
        branch = branch or mapping["selected"]["branch"]
    archive = GitHubArchive(repo, branch or "main")
    stored = archive.archive_file(target, kind="metadata", revision="checkpoint-" + digest[:24] + "@1",
                               source_version=result["tree_sha256"],
                               authorized=True, content_reviewed=True)
    if stored.get("ok") is not True:
        return stored
    ref = stored["reference"]
    _atomic(directory / "remote-reference.json", ref)
    return {"reference": ref, "export_sha256": digest, "model_calls": 0}


def dispatch(action, payload, *, authorized=False):
    args = dict(payload)
    competition = args.pop("competition", None)
    if action == "handoff-status":
        if args:
            raise TeamTaskError("continuity status accepts only competition")
        return status(competition)
    if action in {"handoff-read", "resume"}:
        if args:
            raise TeamTaskError("continuity resume accepts only competition")
        return resume(competition)
    if action == "handoff-write":
        return checkpoint(competition, meta=args)
    if action == "handoff-sync":
        return sync(competition, authorized=authorized, **args)
    raise TeamTaskError("unknown team continuity action")

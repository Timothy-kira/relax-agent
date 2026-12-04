"""Resolve explicitly registered sibling experiments from their reviewed verdicts."""

from __future__ import annotations

import argparse
import json
import sys

import experiment_tree as rsi


TOOL_NAME = "kaggle_parallel_batch"
TOOL_SCHEMA = {
    "name": TOOL_NAME,
    "description": "Open, read or choose within an RSI sibling batch. Settlement resolves a sole keep automatically.",
    "inputSchema": {
        "type": "object",
        "required": ["action", "competition"],
        "additionalProperties": False,
        "properties": {
            "action": {"type": "string", "enum": ["open", "read", "choose"]},
            "competition": {"type": "string"},
            "batch_id": {"type": "string"},
            "members": {"type": "string", "description": "Comma-separated sibling declaration IDs."},
            "read_revision": {"type": "integer", "minimum": 0},
            "winner": {"type": "string", "description": "Kept result node ID, for a batch with multiple keeps."},
            "reason": {"type": "string", "description": "Why this kept result should be expanded."},
        },
    },
}


def _base(inner: dict) -> str:
    return (inner.get("base") or {}).get("id", "")


def _select(inner: dict, batch: dict, winner: str, reason: str) -> dict:
    node = inner["nodes"][winner]
    inner["base"] = {"id": winner, "label": str(node.get("change") or winner)[:120], "parent": node["parent"]}
    return {**batch, "state": "selected", "winner": winner, "nextBase": winner, "reason": reason}


def on_result(inner: dict, declaration: str, result_id: str, revision: int) -> dict | None:
    """Apply a settlement to a candidate tree, before that tree is validated or written."""
    batches = inner.get("parallelBatches", {})
    match = next(((key, row) for key, row in batches.items()
                  if row["state"] == "pending" and declaration in row["members"]), None)
    if match is None:
        return None
    key, previous = match
    node = inner["nodes"][result_id]
    results = {**previous["results"], declaration: {"node": result_id, "verdict": node.get("verdict")}}
    batch = {**previous, "results": results}
    if len(results) == len(batch["members"]):
        batch["resolvedRevision"] = revision
        keeps = [row["node"] for row in results.values() if row["verdict"] == "keep"]
        if _base(inner) != batch["parent"]:
            batch.update(state="superseded", nextBase=_base(inner))
        elif not keeps:
            all_reverted = all(row["verdict"] == "revert" for row in results.values())
            batch.update(state="rolled_back" if all_reverted else "inconclusive", nextBase=batch["parent"])
        elif len(keeps) > 1:
            batch.update(state="needs_choice", nextBase=batch["parent"])
        elif not inner["nodes"][keeps[0]].get("artifacts"):
            batch.update(state="blocked", nextBase=batch["parent"], reason="Kept result has no reusable artifacts.")
        else:
            batch = _select(inner, batch, keeps[0], "Only audited keep in the batch.")
    inner["parallelBatches"] = {**batches, key: batch}
    return batch


def selection_context(inner: dict) -> tuple[set[str], str | None]:
    """Exclude unselected siblings and identify the next base from the latest completed batch."""
    batches = tuple(inner.get("parallelBatches", {}).values())
    excluded = {
        node
        for batch in batches
        for node in (*batch["members"], *(row["node"] for row in batch["results"].values()))
        if node != batch.get("winner")
    }
    resolved = [batch for batch in batches if batch.get("resolvedRevision") is not None
                and batch["state"] != "superseded"]
    latest = max(resolved, key=lambda batch: batch["resolvedRevision"], default={})
    return excluded, _base(inner) if latest and latest.get("nextBase") == _base(inner) else None


def dispatch(args: dict) -> dict:
    action, competition = args["action"], args["competition"]
    if not rsi._slug(competition):
        raise ValueError("An RSI competition key is required")
    key = args.get("batch_id") or ""
    if action == "read":
        tree = rsi.load(competition)
        inner = rsi._current(tree)
        batches = inner.get("parallelBatches", {})
        if key and key not in batches:
            raise ValueError(f"Unknown parallel batch {key!r}")
        return {"base": _base(inner), "readRevision": tree["revision"],
                **({"batch": batches[key]} if key else {"batches": list(batches.values())})}
    if not rsi.NODE_ID_RE.fullmatch(key):
        raise ValueError("A valid batch ID is required")
    with rsi.tree_lock(competition):
        tree = rsi.load(competition)
        if args.get("read_revision") != tree["revision"]:
            raise ValueError("Read the tree again and supply its current readRevision")
        inner = rsi._current(tree)
        batches = inner.setdefault("parallelBatches", {})
        nodes = inner["nodes"]
        revision = tree["revision"] + 1
        if action == "open":
            members = [member.strip() for member in (args.get("members") or "").split(",")]
            if not 2 <= len(members) <= 32 or len(members) != len(set(members)):
                raise ValueError("Register 2–32 distinct sibling declarations")
            if key in batches or any(set(members).intersection(row["members"]) for row in batches.values()):
                raise ValueError("Batch IDs and member declarations may only be registered once")
            parent = _base(inner)
            if not parent or any(not rsi.is_planned(nodes.get(member))
                                 or nodes[member].get("parent") != parent for member in members):
                raise ValueError("All members must be planned children of the current base")
            if any(node.get("parent") in members for node in nodes.values()):
                raise ValueError("Freeze the members before recording their results")
            checklists = {(nodes[member].get("recipe") or {}).get("taskChecklist") for member in members}
            if len(checklists) > 1:
                raise ValueError("All members must use the same requirements revision")
            batch = {"id": key, "parent": parent, "members": members, "results": {},
                     "openedRevision": revision, "state": "pending"}
        elif action == "choose":
            batch = batches.get(key) or {}
            winner = args.get("winner")
            reason = (args.get("reason") or "").strip()
            if batch.get("state") != "needs_choice" or batch["parent"] != _base(inner):
                raise ValueError("This batch has no unresolved choice on the current base")
            if not reason or not any(row == {"node": winner, "verdict": "keep"}
                                     for row in batch["results"].values()) or not nodes[winner].get("artifacts"):
                raise ValueError("Choose an audited keep with reusable artifacts and a comparison reason")
            batch = _select(inner, {**batch, "resolvedRevision": revision}, winner, reason)
        else:
            raise ValueError("Unknown parallel batch action")
        batches[key] = batch
        problems = rsi.validate(tree)
        if problems:
            raise ValueError("Invalid RSI tree: " + "; ".join(problems))
        tree.update(revision=revision, updatedAt=rsi._now())
        rsi.save(competition, tree)
        return {"batch": batch, "base": _base(inner), "readRevision": revision}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="kaggle-cli parallel-batch")
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("open", "read", "choose"):
        command = commands.add_parser(action)
        command.add_argument("competition")
        command.add_argument("batch_id", **({"nargs": "?"} if action == "read" else {}))
        if action != "read":
            command.add_argument("--read-revision", required=True, type=int)
        if action == "open":
            command.add_argument("--members", required=True)
        if action == "choose":
            command.add_argument("--winner", required=True)
            command.add_argument("--reason", required=True)
    try:
        print(json.dumps(dispatch(vars(parser.parse_args(argv))), ensure_ascii=False, indent=2))
    except (ValueError, OSError, TimeoutError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0

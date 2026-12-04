"""Versioned task requirements and constraints beside an RSI experiment tree."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
from threading import RLock

import experiment_tree


TOOL_NAME = "kaggle_task_checklist"
TOOL_SCHEMA = {
    "name": TOOL_NAME,
    "description": (
        "Save, list or read local task requirements, constraints and their sources. "
        "Read a frozen revision before planning or review without refetching the source."
    ),
    "inputSchema": {
        "type": "object",
        "required": ["action", "competition"],
        "additionalProperties": False,
        "properties": {
            "action": {"type": "string", "enum": ["save", "read", "list"]},
            "competition": {"type": "string", "description": "RSI tree key"},
            "task_id": {"type": "string"},
            "revision": {"type": "integer", "minimum": 1},
            "declaration": {"type": "string", "description": "Read the revision pinned to this RSI node."},
            "expected_revision": {"type": "integer", "minimum": 0, "description": "Use 0 for first save."},
            "checklist": {"type": "object", "description": (
                "Title, sources [{id, locator, revision?, label?}], and items "
                "[{id, requirement, source, kind?, role?, applies_to?}]. "
                "Kind is required or guidance; role is requirement(default) or constraint. "
                "Stages:planning,implementation,validation,review,delivery. Constraints "
                "require explicit stages and a versioned source. Text never grants execution permission."
            )},
        },
    },
}
_ID = r"[a-z0-9][a-z0-9_-]{0,63}"
_LOCK = RLock()
STAGES = ("planning", "implementation", "validation", "review", "delivery")


def _id(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(_ID, value):
        raise ValueError("Task, source and item IDs must be lowercase slugs of 1–64 characters")
    return value


def _text(value: object, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\x00" in value:
        raise ValueError(f"{field} must be nonempty text of at most {limit} characters")
    return value.strip()


def _root(competition: str) -> Path:
    if not experiment_tree._slug(competition):
        raise ValueError("An RSI competition key is required")
    directory, forks = experiment_tree.resolve_competition(competition)
    if forks:
        raise ValueError("The RSI key has multiple trees. Resolve the fork before using task checklists.")
    return Path(directory) / "task-checklists"


def _normalize(checklist: object) -> dict:
    if not isinstance(checklist, dict) or set(checklist) != {"title", "sources", "items"}:
        raise ValueError("A checklist must contain title, sources and items")
    sources, items = checklist["sources"], checklist["items"]
    if not isinstance(sources, list) or not 1 <= len(sources) <= 30:
        raise ValueError("A checklist must have 1–30 sources")
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        raise ValueError("A checklist must have 1–100 items")
    source_rows, item_rows = {}, {}
    for source in sources:
        if not isinstance(source, dict) or set(source) - {"id", "locator", "revision", "label"}:
            raise ValueError("A source must provide id and locator, with optional revision and label")
        source_id = _id(source.get("id"))
        if source_id in source_rows:
            raise ValueError(f"Duplicate source ID: {source_id}")
        source_rows[source_id] = {"id": source_id, "locator": _text(source.get("locator"), "locator", 2048)}
        for key in ("revision", "label"):
            if key in source:
                source_rows[source_id][key] = _text(source[key], key, 256)
    for item in items:
        if not isinstance(item, dict) or set(item) - {"id", "requirement", "source", "kind", "role", "applies_to"}:
            raise ValueError("An item requires id,requirement,source; optional kind,role,applies_to")
        item_id, source_id = _id(item.get("id")), _id(item.get("source"))
        kind = item.get("kind", "required")
        role = item.get("role", "requirement")
        if (item_id in item_rows or source_id not in source_rows or kind not in ("required", "guidance")
                or role not in ("requirement", "constraint")):
            raise ValueError(f"Invalid or duplicate checklist item: {item_id}")
        item_rows[item_id] = {
            "id": item_id, "requirement": _text(item.get("requirement"), "requirement", 4000),
            "source": source_id, "kind": kind,
        }
        if "role" in item:
            item_rows[item_id]["role"] = role
        if "applies_to" in item:
            stages = item["applies_to"]
            if (not isinstance(stages, list) or not 1 <= len(stages) <= len(STAGES)
                    or any(stage not in STAGES for stage in stages) or len(set(stages)) != len(stages)):
                raise ValueError("applies_to must list distinct supported task stages")
            item_rows[item_id]["applies_to"] = [stage for stage in STAGES if stage in stages]
        if role == "constraint" and ("applies_to" not in item
                                      or "revision" not in source_rows[source_id]):
            raise ValueError("A constraint requires explicit applies_to stages and its source revision")
    return {"title": _text(checklist["title"], "title", 200), "sources": list(source_rows.values()),
            "items": list(item_rows.values())}


def _revisions(directory: Path) -> list[int]:
    return sorted(int(path.stem) for path in directory.glob("*.json")
                  if re.fullmatch(r"[1-9][0-9]{0,8}", path.stem))


def _read(directory: Path, revision: int) -> dict:
    path = directory / f"{revision}.json"
    if not path.is_file():
        raise ValueError(f"No saved checklist revision {directory.name}@{revision}")
    return json.loads(path.read_text(encoding="utf-8"))


def read(competition: str, task_id: str, revision: int | None = None) -> dict:
    directory = _root(competition) / _id(task_id)
    if revision is None:
        versions = _revisions(directory)
        if not versions:
            raise ValueError(f"No checklist saved for {task_id}")
        revision = versions[-1]
    if type(revision) is not int or revision < 1:
        raise ValueError("A revision must be a positive integer")
    return _read(directory, revision)


def read_reference(competition: str, reference: str) -> dict:
    match = re.fullmatch(fr"({_ID})@([1-9][0-9]{{0,8}})", reference)
    if not match:
        raise ValueError("A frozen checklist reference must have the form task-id@revision")
    return read(competition, match[1], int(match[2]))


def save(competition: str, task_id: str, expected_revision: int, checklist: dict) -> dict:
    if type(expected_revision) is not int or expected_revision < 0:
        raise ValueError("Set expected_revision to 0 for a new checklist or the last revision read")
    task_id, body = _id(task_id), _normalize(checklist)
    from tree_integrity import scope_error

    _root(competition)
    with _LOCK, experiment_tree.tree_lock(competition):
        tree = experiment_tree.load(competition)
        error = scope_error(tree, {"recipe": {"taskChecklist": f"{task_id}@1"}})
        if error:
            raise ValueError(error)
        directory = _root(competition) / task_id
        versions = _revisions(directory)
        current = versions[-1] if versions else 0
        if current != expected_revision:
            raise ValueError(f"Stale checklist revision: expected {expected_revision}, latest is {current}")
        if current:
            previous = _read(directory, current)
            if all(previous[key] == value for key, value in body.items()):
                return previous
        revision = current + 1
        record = {"taskId": task_id, "revision": revision, "reference": f"{task_id}@{revision}",
                  "savedAt": datetime.now(timezone.utc).isoformat(), **body}
        directory.mkdir(parents=True, exist_ok=True)
        stream = NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, suffix=".tmp", delete=False)
        temporary = Path(stream.name)
        try:
            with stream:
                json.dump(record, stream, ensure_ascii=False, indent=2, allow_nan=False)
                stream.write("\n")
            temporary.replace(directory / f"{revision}.json")
        finally:
            temporary.unlink(missing_ok=True)
        return record


def dispatch(args: dict) -> dict:
    competition = _text(args.get("competition"), "competition", 256)
    action, task_id = args.get("action"), args.get("task_id")
    if action == "save":
        return save(competition, task_id, args.get("expected_revision"), args.get("checklist"))
    if action == "list":
        entries = []
        for directory in sorted(_root(competition).glob("*")):
            versions = _revisions(directory)
            if versions and re.fullmatch(_ID, directory.name):
                record = _read(directory, versions[-1])
                entries.append({key: record[key] for key in ("taskId", "reference", "title", "savedAt")})
        return {"checklists": entries}
    if action == "read":
        declaration = args.get("declaration")
        if declaration is None:
            return read(competition, task_id, args.get("revision"))
        if task_id is not None or args.get("revision") is not None:
            raise ValueError("Read by declaration or by task ID and revision")
        nodes = experiment_tree._current(experiment_tree.load(competition)).get("nodes") or {}
        reference = ((nodes.get(declaration) or {}).get("recipe") or {}).get("taskChecklist")
        if not reference:
            raise ValueError("The RSI node has no pinned task checklist. Read an explicit task ID and revision.")
        return read_reference(competition, reference)
    raise ValueError("Choose save, read or list")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="kaggle-cli task-checklist",
        description="Local frozen task requirements and constraints; text does not authorize execution.",
        epilog="Items support role=requirement|constraint and applies_to stages:" + ",".join(STAGES))
    commands = parser.add_subparsers(dest="action", required=True)
    create = commands.add_parser("save", help="Save a new immutable requirements/constraints revision")
    create.add_argument("competition")
    create.add_argument("task_id")
    create.add_argument("file", type=Path,
                        help="JSON requirements/constraints with versioned sources and applies_to stages")
    create.add_argument("--expected-revision", required=True, type=int)
    fetch = commands.add_parser("read", help="Read the same frozen revision used by planning and review")
    fetch.add_argument("competition")
    fetch.add_argument("task_id", nargs="?")
    fetch.add_argument("--revision", type=int)
    fetch.add_argument("--declaration")
    commands.add_parser("list").add_argument("competition")
    args = vars(parser.parse_args(argv))
    try:
        if "file" in args:
            args["checklist"] = json.loads(args.pop("file").read_text(encoding="utf-8-sig"))
        print(json.dumps(dispatch(args), indent=2))
    except (OSError, ValueError, TimeoutError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0

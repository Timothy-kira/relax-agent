"""CLI entry point for explicit team task setup and collaboration."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import team_tasks
from team_watch import TeamWatch
from team_events import TeamEvents
import team_relay

ACTIONS = ("init", "join", "inspect", "claim", "update", "propose", "approve", "merge-check",
           "record-merge", "event", "sync", "refresh", "sync-status", "watch-prepare",
           "watch-start", "watch-status", "watch-stop", "events-emit", "events-read", "events-pending", "events-webhook",
           "handoff-status", "handoff-write", "handoff-read", "handoff-sync", "resume")


def _events(action: str, payload: dict) -> dict:
    options = dict(payload)
    events = TeamEvents(options.pop("repo"), options.pop("task_id"), options.pop("store_root", None))
    operation = {"events-emit": events.emit, "events-read": events.read,
                 "events-pending": events.pending, "events-webhook": events.webhook_file}[action]
    result = operation(**options)
    return {"ok": result.get("ok", True) if isinstance(result, dict) else True, "result": result}


def _watch(action: str, payload: dict, authorized: bool) -> dict:
    options = dict(payload)
    repo = options.pop("repo")
    task_id = options.pop("task_id")
    watcher = TeamWatch(repo, task_id, options.pop("store_root", None))
    if action == "watch-prepare":
        # A shared setup file cannot grant its own persistent write permission.
        requested = options.pop("authorize_remote_write", False)
        if requested and not authorized:
            return {"ok": False, "needs_authorization": True,
                    "error": "Write-enabled watch requires --authorize-remote-write"}
        result = watcher.prepare(**options, authorize_remote_write=authorized)
    elif action == "watch-start":
        result = watcher.start(**options)
    elif action == "watch-status":
        if options:
            raise ValueError("watch-status accepts only task identity and store_root")
        result = watcher.status()
    else:
        if options:
            raise ValueError("watch-stop accepts only task identity and store_root")
        result = watcher.stop()
    return {"ok": True, "result": result}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="relax-agent team")
    parser.add_argument("action", choices=ACTIONS)
    parser.add_argument("--repo")
    parser.add_argument("--task-id")
    parser.add_argument("--json", help="JSON object or @path to a local UTF-8 setup file")
    parser.add_argument("--authorize-remote-write", action="store_true",
                        help="Explicitly permit this sync invocation to update the selected repository")
    args = parser.parse_args(argv)
    try:
        payload = {}
        if args.json:
            if args.json.startswith("@"):
                with Path(args.json[1:]).open("rb") as stream:
                    raw = stream.read(1024 * 1024 + 1)
            else:
                raw = args.json.encode("utf-8")
            if len(raw) > 1024 * 1024:
                raise ValueError("Team setup exceeds the bounded configuration size")
            payload = json.loads(raw.decode("utf-8-sig"))
            if not isinstance(payload, dict):
                raise ValueError("Team setup must be a JSON object")
        for key, value in (("repo", args.repo), ("task_id", args.task_id)):
            if value is not None:
                if key in payload and payload[key] != value:
                    raise ValueError("CLI task identity conflicts with its setup file")
                payload[key] = value
        if args.action == "sync":
            # A shared file cannot grant write permission to its own instructions.
            if not args.authorize_remote_write:
                print(json.dumps({"ok": False, "needs_authorization": True,
                                  "error": "Remote sync requires --authorize-remote-write"}))
                return 2
            payload["authorized"] = True
        elif args.authorize_remote_write and args.action not in {"watch-prepare", "handoff-sync"}:
            raise ValueError("Remote-write authorization applies only to sync or watch-prepare")
        if args.action.startswith("handoff-") or args.action == "resume":
            continuity = team_relay.dispatch(args.action, payload, authorized=args.authorize_remote_write)
            result = {"ok": continuity.get("ok", True), "result": continuity}
        elif args.action.startswith("events-"):
            result = _events(args.action, payload)
        else:
            result = (_watch(args.action, payload, args.authorize_remote_write)
                      if args.action.startswith("watch-") else team_tasks.dispatch(args.action, payload))
    except (OSError, ValueError, TypeError, KeyError, team_tasks.TeamTaskError) as error:
        result = {"ok": False, "error": type(error).__name__ + ": " + str(error)}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())

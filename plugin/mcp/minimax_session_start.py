"""Expose the MiniMax Code SessionStart identity to the model that owns the turn."""
import json
from pathlib import Path
import re
import sys


def session_context(event):
    if not isinstance(event, dict) or event.get("hook_event_name") != "SessionStart":
        return {}
    session_id = event.get("session_id")
    workspace = event.get("cwd")
    if not isinstance(session_id, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,199}", session_id):
        return {}
    if not isinstance(workspace, str) or not Path(workspace).is_absolute():
        return {}
    binding = {"delivery_host": "minimax", "thread_id": session_id, "workspace": workspace}
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext":
            "Relax Agent watch target for this MiniMax Code session: " + json.dumps(binding, ensure_ascii=True)}}


if __name__ == "__main__":
    try:
        event = json.loads(sys.stdin.buffer.read(262145))
    except (ValueError, UnicodeError):
        event = None
    print(json.dumps(session_context(event), ensure_ascii=True))

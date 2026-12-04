"""Expose the actual Antigravity hook conversation ID without starting a watch."""
import json
import sys
import uuid


def main() -> None:
    try:
        conversation = json.loads(sys.stdin.buffer.read(262145))["conversationId"]
        if str(uuid.UUID(conversation)) != conversation:
            return
    except (ValueError, KeyError, TypeError, AttributeError):
        return
    print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage":
        f"Relax Agent Antigravity conversation ID: {conversation}. "
        "Use this ID for run ownership. Start same-conversation wake only for an explicitly "
        "authorized watch in Antigravity App; a CLI or IDE session has no App Sidecar route."
    }}]}))


if __name__ == "__main__":
    main()

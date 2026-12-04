"""Process options for plugin-owned background commands."""
import os
from pathlib import Path
import subprocess
import sys


def hidden_window() -> dict:
    """Prevent Windows from allocating a console for this specific child process."""
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def background_session() -> dict:
    """Start a durable helper independently of its caller's terminal."""
    return hidden_window() if os.name == "nt" else {"start_new_session": True}


def forwarded_stdio() -> dict:
    """Carry redirected handles through a console-free Windows child."""
    if os.name != "nt":
        return {}
    return {**hidden_window(), "stdin": sys.stdin if sys.stdin is not None else subprocess.DEVNULL,
            "stdout": sys.stdout if sys.stdout is not None else subprocess.DEVNULL,
            "stderr": sys.stderr if sys.stderr is not None else subprocess.DEVNULL}


def cli_interpreter() -> str:
    """Use the same environment's console Python for CLI entry points launched from pythonw."""
    path = Path(sys.executable)
    if os.name == "nt" and path.name.casefold() == "pythonw.exe":
        sibling = path.with_name("python.exe")
        if sibling.is_file():
            return str(sibling)
    return sys.executable

"""Maintain an authenticated, version-bound Kaggle CLI log subscription."""

from contextlib import ExitStack
import os
from pathlib import Path
import re
import sys

import credentials


MAX_ATTEMPTS = 3
MAX_LOG_BYTES = 8 * 1024 * 1024


def command_for(ref: str, account: str) -> tuple[list[str], dict[str, str]]:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(?:v)?[1-9][0-9]*", ref):
        raise ValueError("A live subscription requires an exact owner/slug/version")
    if not account:
        raise ValueError("A live subscription requires an explicit Kaggle account")
    token, _ = credentials.token_for(account)
    return [sys.executable, "-u", "-m", "kaggle", "kernels", "logs", ref, "--follow"], {
        **os.environ,
        "KAGGLE_API_TOKEN": token,
        "PYTHONIOENCODING": "utf-8",
    }


class LogFollow:
    """Keep the longest verified prefix across the CLI's replay on reconnect."""

    def __init__(self, ref: str, account: str, directory: Path, start_owned):
        self.command, self.env = command_for(ref, account)
        self.directory = directory
        self.start_owned = start_owned
        self.attempts = 0
        self.segment = max(
            (int(match[1]) for path in directory.glob("live-log-*")
             if (match := re.fullmatch(r"live-log-(\d+)\.(?:txt|stderr|gate)", path.name))),
            default=0,
        )
        self.stack = ExitStack()
        self.process = None
        self.path = None
        self.snapshot = b""

    def _start(self) -> None:
        self.stack.close()
        self.attempts += 1
        self.segment += 1
        stem = f"live-log-{self.segment}"
        self.path = self.directory / f"{stem}.txt"
        with self.path.open("xb") as output, (self.directory / f"{stem}.stderr").open("xb") as error:
            owner = self.start_owned(self.command, self.directory / f"{stem}.gate",
                                     stdout=output, stderr=error, env=self.env)
            self.process = self.stack.enter_context(owner).process

    def read(self) -> tuple[str, bool]:
        if self.path is not None:
            with self.path.open("rb") as source:
                data = source.read(MAX_LOG_BYTES + 1)
            if len(data) > MAX_LOG_BYTES:
                raise ValueError("Live Kaggle log exceeds the observer size limit")
            data = data[:data.rfind(b"\n") + 1]
            if data.startswith(self.snapshot):
                self.snapshot = data
        active = self.process is not None and self.process.poll() is None
        if not active and self.attempts < MAX_ATTEMPTS:
            self._start()
            active = True
        return self.snapshot.decode("utf-8", errors="ignore"), active

    def renew(self) -> None:
        """Return the reconnect budget a submission spends while the platform holds it queued.

        The stream endpoint answers 500 for a submission that has not started, so every attempt
        dies within about a minute and the lifetime budget is gone long before the run prints
        its first line. The observer renews the budget at the moment the run starts.
        """
        self.attempts = 0

    def close(self) -> None:
        self.stack.close()

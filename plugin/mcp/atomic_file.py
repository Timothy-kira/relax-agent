"""Atomic metadata replacement for files concurrently read by other processes."""
import os
from pathlib import Path
import time


def replace_atomic(source: str | Path, destination: str | Path) -> None:
    """Retry Windows sharing violations without exposing a partial document."""
    for delay in (0.05, 0.1, 0.2, 0.4, 0.8):
        try:
            os.replace(source, destination)
            return
        except PermissionError as error:
            if getattr(error, 'winerror', None) not in (5, 32, 33):
                raise
            time.sleep(delay)
    os.replace(source, destination)

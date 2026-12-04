"""Hold the official MCP subprocess until its Windows job owns the process tree."""
import subprocess
import sys
import time
from pathlib import Path

from background_process import forwarded_stdio

gate = Path(sys.argv[1])
deadline = time.monotonic() + 20
while not gate.is_file():
    if time.monotonic() >= deadline:
        raise TimeoutError("Official MCP process owner did not release its gate")
    time.sleep(0.02)
raise SystemExit(subprocess.run(sys.argv[2:], **forwarded_stdio()).returncode)

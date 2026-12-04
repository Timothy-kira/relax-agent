#!/usr/bin/env sh
set -eu
exec "${PYTHON:-python3}" -B "$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)/mcp/relax_agent.py" "$@"

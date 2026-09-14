#!/usr/bin/env bash
# Same public command/flags as before. Uses system Python, NOT the uv cache.
# Shutdown is independent of cache discovery, including an already-clean cache.
set -euo pipefail
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$HERE/workflowy_wsl_maintenance.py" "$@"

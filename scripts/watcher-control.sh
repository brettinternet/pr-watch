#!/usr/bin/env bash
set -euo pipefail

exec python3 "$(dirname "$0")/watcher_control.py" "$@"

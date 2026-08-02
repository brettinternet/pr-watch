#!/usr/bin/env bash
set -euo pipefail

python=$(mise which python)
exec "$python" -B "$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)/watch_prs.py" "$@"

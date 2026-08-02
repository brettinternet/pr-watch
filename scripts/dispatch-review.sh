#!/usr/bin/env bash
set -euo pipefail

python=$(mise which python)
exec "$python" "$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)/dispatch_review.py" "$@"

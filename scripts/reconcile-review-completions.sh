#!/usr/bin/env bash
set -euo pipefail

python=$(mise which python)
uv=$(mise exec uv -- command -v uv)
exec "$uv" run --no-config --no-env-file --no-python-downloads \
  --python "$python" python \
  "$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)/reconcile_review_completions.py" "$@"

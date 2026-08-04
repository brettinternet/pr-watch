#!/usr/bin/env bash
set -euo pipefail

exec python3 "$(dirname "$0")/watch_review_requests.py" "$@"

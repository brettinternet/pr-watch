#!/usr/bin/env bash
set -euo pipefail

exec python3 "$(dirname "$0")/request_review_approval.py" "$@"

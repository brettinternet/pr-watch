#!/usr/bin/env bash
set -euo pipefail

script_dir=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
cao_root=$(CDPATH= cd -- "$script_dir/.." && pwd)
export CAO_HOME_DIR=${CAO_HOME_DIR:-$cao_root/.cao}
export CAO_API_PORT=${CAO_SERVER_PORT:-${CAO_API_PORT:-9889}}

exec python3 "$script_dir/reap_sessions.py" "$@"

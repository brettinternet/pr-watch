#!/usr/bin/env bash
set -euo pipefail

if [[ $# -eq 0 ]]; then
  echo "usage: with-env.sh COMMAND [ARGS...]" >&2
  exit 2
fi

env_file="$(dirname "${BASH_SOURCE[0]}")/../.env"
if [[ -f "$env_file" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$env_file"
  set +a
fi

exec "$@"

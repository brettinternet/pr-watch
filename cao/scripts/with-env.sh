#!/usr/bin/env bash
set -euo pipefail

if [[ $# -eq 0 ]]; then
  echo "usage: with-env.sh COMMAND [ARGS...]" >&2
  exit 2
fi

# The root Taskfile loads its own PR_WATCH_* environment before invoking an
# included CAO task. Clear that inherited configuration so an absent CAO
# scope remains fail-closed.
while IFS='=' read -r name _; do
  case "$name" in
    PR_WATCH_*) unset "$name" ;;
  esac
done < <(env)

env_file="$(dirname "${BASH_SOURCE[0]}")/../.env"
if [[ -f "$env_file" ]]; then
  while IFS= read -r line || [[ -n "$line" ]]; do
    if [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*)[[:space:]]*=(.*)$ ]]; then
      key="${BASH_REMATCH[2]}"
      value="${BASH_REMATCH[3]}"
      value="${value#"${value%%[![:space:]]*}"}"
      value="${value%"${value##*[![:space:]]}"}"
      case "$value" in
        \"*\") value="${value:1:${#value}-2}" ;;
        \'*\') value="${value:1:${#value}-2}" ;;
      esac
      export "$key=$value"
    fi
  done < "$env_file"
fi

exec "$@"

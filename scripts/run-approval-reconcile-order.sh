#!/usr/bin/env bash
set -euo pipefail

# Publish approvals whose reviewer session was retired before the human replied.
# This runs from the controller rather than a reviewer session precisely because
# no reviewer session survives to consume the reply.

city_root=${GC_CITY_PATH:-${GC_CITY:-}}
if [[ -z $city_root ]]; then
  printf '%s\n' 'Gas City did not provide GC_CITY_PATH (or GC_CITY).' >&2
  exit 2
fi
if ! cd -- "$city_root"; then
  printf 'Unable to enter Gas City city root: %s\n' "$city_root" >&2
  exit 2
fi
city_root=$PWD

# Publication scope comes from persistent configuration, not launch state.
unset PR_WATCH_REPOSITORY PR_WATCH_ORGANIZATION PR_WATCH_USER
if [[ -f .env ]]; then
  set -a
  # This file is the trusted, city-local persistent watcher configuration.
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi

export GC_CITY="$city_root"
export GC_CITY_PATH="$city_root"

# Deliberately not lease-gated: a lapsed dispatch lease must never strand a
# draft a human already approved. Publication safeguards still apply per gate.
exec "$city_root/scripts/reconcile-review-approvals.sh" "$@"

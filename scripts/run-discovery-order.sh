#!/usr/bin/env bash
set -euo pipefail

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

# Recurring scope is persistent configuration, not controller launch state.
unset PR_WATCH_REPOSITORY PR_WATCH_ORGANIZATION PR_WATCH_USER
if [[ -f .env ]]; then
  set -a
  # This file is the trusted, city-local persistent watcher configuration.
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi

# Existing watcher scripts resolve defaults and state from GC_CITY.
export GC_CITY="$city_root"
export GC_CITY_PATH="$city_root"

scope_count=0
for scope_var in PR_WATCH_REPOSITORY PR_WATCH_ORGANIZATION PR_WATCH_USER; do
  if [[ -n ${!scope_var:-} ]]; then
    ((scope_count += 1))
  fi
done
if ((scope_count == 0)); then
  printf '%s\n' 'No PR Watch scope is configured in .env; discovery order is idle.'
  exit 0
fi
if ((scope_count > 1)); then
  printf '%s\n' 'Configure exactly one of PR_WATCH_REPOSITORY, PR_WATCH_ORGANIZATION, or PR_WATCH_USER in .env.' >&2
  exit 2
fi

case ${1:-} in
  review-requests)
    exec "$city_root/scripts/watch-review-requests.sh"
    ;;
  owned-prs)
    exec "$city_root/scripts/watch-owned-prs.sh"
    ;;
  *)
    printf 'Usage: %s {review-requests|owned-prs}\n' "$0" >&2
    exit 2
    ;;
esac

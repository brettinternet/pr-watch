#!/usr/bin/env bash
set -euo pipefail

usage() {
  printf 'Usage: watch-loop.sh (review|babysit) --minutes N [watcher options...]\n' >&2
}

mode=${1:-}
if [[ -z $mode ]]; then
  usage
  exit 2
fi
shift
case $mode in
  review) watcher_name=watch-review-requests.sh ;;
  babysit) watcher_name=watch-owned-prs.sh ;;
  *) printf 'Unsupported watch mode: %s\n' "$mode" >&2; usage; exit 2 ;;
esac

minutes=
watcher_args=()
while (($#)); do
  case $1 in
    --) shift ;;
    --all-repositories)
      printf '%s\n' 'Bounded watch mode does not allow --all-repositories.' >&2
      exit 2
      ;;
    --minutes)
      if (($# < 2)); then printf 'missing value for --minutes\n' >&2; exit 2; fi
      minutes=$2
      shift 2
      ;;
    --minutes=*) minutes=${1#*=}; shift ;;
    *) watcher_args+=("$1"); shift ;;
  esac
done
if [[ ! $minutes =~ ^[1-9][0-9]*$ ]]; then
  printf '%s\n' '--minutes must be a positive integer.'
  exit 2
fi
poll_seconds=${PR_WATCH_POLL_SECONDS:-300}
if [[ ! $poll_seconds =~ ^[0-9]+$ ]]; then
  printf 'PR_WATCH_POLL_SECONDS must be a non-negative integer.\n' >&2
  exit 2
fi

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
deadline=$(( $(date +%s) + minutes * 60 ))
while :; do
  now=$(date +%s)
  (( now >= deadline )) && break

  set +e
  "$script_dir/$watcher_name" "${watcher_args[@]}"
  watcher_status=$?
  set -e
  if (( watcher_status == 75 )); then
    printf '%s watcher hit the hourly dispatch limit; continuing watch.\n' "$mode" >&2
  elif (( watcher_status != 0 )); then
    printf '%s watcher failed with exit %d; continuing watch.\n' "$mode" "$watcher_status" >&2
  fi

  set +e
  "$script_dir/reap-sessions.sh"
  reap_status=$?
  set -e
  if (( reap_status != 0 )); then
    printf 'Session reap failed with exit %d; continuing watch.\n' "$reap_status" >&2
  fi

  now=$(date +%s)
  (( now >= deadline )) && break
  sleep_for=$poll_seconds
  remaining=$(( deadline - now ))
  (( sleep_for > remaining )) && sleep_for=$remaining
  sleep "$sleep_for"
done

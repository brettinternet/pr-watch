#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/watch-prs.sh (--repo OWNER/REPO | --org ORG | --user USER) [options]

Finds open pull requests matching the configured review-requested filter,
dispatches each head revision and review policy once to Gas City, and records
local dispatch state.

Scope (exactly one required):
  --repo OWNER/REPO         One repository (PR_WATCH_REPOSITORY)
  --org ORG                 Repositories owned by an organization (PR_WATCH_ORGANIZATION)
  --user USER               Repositories owned by a user (PR_WATCH_USER)

Options:
  --review-requested USER   Filter by requested reviewer (PR_WATCH_REVIEW_REQUESTED; default: @me)
  --no-review-requested     Do not filter by requested reviewer
  --search-query QUERY      Additional GitHub search query (PR_WATCH_SEARCH_QUERY)
  --instructions TEXT       Additional review instructions (PR_WATCH_INSTRUCTIONS)
  --instructions-file PATH  Read additional review instructions from a file (PR_WATCH_INSTRUCTIONS_FILE)
  --hook PATH               Executable notification hook (PR_WATCH_HOOK)
  --provider NAME           claude, codex, or omp (PR_WATCH_PROVIDER; default: codex)
  --target AGENT            Override the selected provider's reviewer agent (PR_WATCH_TARGET)
  --state-dir PATH          Local dispatch state (PR_WATCH_STATE_DIR; default: .pr-watch)
  --timeout SECONDS         Wait before each new review dispatch, 0–2147483647 (PR_WATCH_REVIEW_TIMEOUT; default: 0)
  --timeout-minutes MINUTES Wait before each new review dispatch in minutes (PR_WATCH_REVIEW_TIMEOUT_MINUTES)
  --jitter SECONDS          Add a random 0–SECONDS delay, 0–32767 (PR_WATCH_REVIEW_JITTER; default: 0)
  --jitter-minutes MINUTES  Add a random 0–MINUTES delay (PR_WATCH_REVIEW_JITTER_MINUTES)
  --limit NUMBER            Maximum PRs per poll (PR_WATCH_LIMIT; default: 30)
  --watch                   Poll repeatedly (PR_WATCH_WATCH=1)
  --interval SECONDS        Poll interval when watching (PR_WATCH_INTERVAL; default: 300)
  --interval-minutes MINUTES Poll interval when watching in minutes (PR_WATCH_INTERVAL_MINUTES)
  -h, --help                Show this help

Use `task state:clear` to allow all currently matching PRs to be dispatched again.
EOF
}

repository=${PR_WATCH_REPOSITORY:-}
organization=${PR_WATCH_ORGANIZATION:-}
user=${PR_WATCH_USER:-}
review_requested=${PR_WATCH_REVIEW_REQUESTED-@me}
search_query=${PR_WATCH_SEARCH_QUERY-}
instructions=${PR_WATCH_INSTRUCTIONS:-}
instructions_file=${PR_WATCH_INSTRUCTIONS_FILE:-}
hook=${PR_WATCH_HOOK:-}
provider=${PR_WATCH_PROVIDER:-codex}
target=${PR_WATCH_TARGET:-}
state_dir=${PR_WATCH_STATE_DIR:-${GC_CITY:-$PWD}/.pr-watch}
review_timeout_seconds=${PR_WATCH_REVIEW_TIMEOUT:-}
review_timeout_minutes=${PR_WATCH_REVIEW_TIMEOUT_MINUTES:-}
review_jitter_seconds=${PR_WATCH_REVIEW_JITTER:-}
review_jitter_minutes=${PR_WATCH_REVIEW_JITTER_MINUTES:-}
limit=${PR_WATCH_LIMIT:-30}
watch=${PR_WATCH_WATCH:-0}
interval_seconds=${PR_WATCH_INTERVAL:-}
interval_minutes=${PR_WATCH_INTERVAL_MINUTES:-}

while (($#)); do
  case $1 in
    --repo) repository=${2:?missing value for --repo}; organization=; user=; shift 2 ;;
    --org) organization=${2:?missing value for --org}; repository=; user=; shift 2 ;;
    --user) user=${2:?missing value for --user}; repository=; organization=; shift 2 ;;
    --review-requested) review_requested=${2:?missing value for --review-requested}; shift 2 ;;
    --no-review-requested) review_requested=; shift ;;
    --search-query) search_query=${2:?missing value for --search-query}; shift 2 ;;
    --instructions) instructions=${2:?missing value for --instructions}; instructions_file=; shift 2 ;;
    --instructions-file) instructions_file=${2:?missing value for --instructions-file}; instructions=; shift 2 ;;
    --hook) hook=${2:?missing value for --hook}; shift 2 ;;
    --provider) provider=${2:?missing value for --provider}; shift 2 ;;
    --target) target=${2:?missing value for --target}; shift 2 ;;
    --state-dir) state_dir=${2:?missing value for --state-dir}; shift 2 ;;
    --timeout) review_timeout_seconds=${2:?missing value for --timeout}; review_timeout_minutes=; shift 2 ;;
    --timeout-minutes) review_timeout_minutes=${2:?missing value for --timeout-minutes}; review_timeout_seconds=; shift 2 ;;
    --jitter) review_jitter_seconds=${2:?missing value for --jitter}; review_jitter_minutes=; shift 2 ;;
    --jitter-minutes) review_jitter_minutes=${2:?missing value for --jitter-minutes}; review_jitter_seconds=; shift 2 ;;
    --limit) limit=${2:?missing value for --limit}; shift 2 ;;
    --watch) watch=1; shift ;;
    --interval) interval_seconds=${2:?missing value for --interval}; interval_minutes=; shift 2 ;;
    --interval-minutes) interval_minutes=${2:?missing value for --interval-minutes}; interval_seconds=; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'Unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -n $instructions && -n $instructions_file ]]; then
  printf '%s\n' '--instructions and --instructions-file cannot be used together.' >&2
  exit 2
fi
if [[ -n $instructions_file ]]; then
  if [[ ! -f $instructions_file || ! -r $instructions_file ]]; then
    printf 'Instructions file is not readable: %s\n' "$instructions_file" >&2
    exit 2
  fi
  instructions=$(<"$instructions_file")
elif [[ -z $instructions ]]; then
  instructions='Review for correctness, security, regressions, and missing tests.'
fi

scope_count=0
[[ -n $repository ]] && ((scope_count += 1))
[[ -n $organization ]] && ((scope_count += 1))
[[ -n $user ]] && ((scope_count += 1))
if ((scope_count != 1)); then
  printf 'Specify exactly one scope: --repo, --org, or --user.\n' >&2
  exit 2
fi

case $provider in
  claude|codex|omp) ;;
  *) printf 'Unsupported provider: %s (expected claude, codex, or omp).\n' "$provider" >&2; exit 2 ;;
esac

if [[ -z $target ]]; then
  target="reviewer-$provider"
fi

if [[ ! $limit =~ ^[1-9][0-9]*$ ]]; then
  printf '%s\n' '--limit must be a positive integer.' >&2
  exit 2
fi

normalize_integer() {
  local value=$1
  while [[ ${#value} -gt 1 && ${value:0:1} == 0 ]]; do
    value=${value#0}
  done
  printf '%s\n' "$value"
}

minutes_to_seconds() {
  local value=$1 max_minutes=$2 label=$3
  if [[ ! $value =~ ^[0-9]+$ ]]; then
    printf '%s must be a non-negative integer.\n' "$label" >&2
    exit 2
  fi
  value=$(normalize_integer "$value")
  if [[ ${#value} -gt ${#max_minutes} ]] ||
    [[ ${#value} -eq ${#max_minutes} && $value > $max_minutes ]]; then
    printf '%s must not exceed %s minutes.\n' "$label" "$max_minutes" >&2
    exit 2
  fi
  printf '%s\n' "$((10#$value * 60))"
}

if [[ -n $review_timeout_minutes ]]; then
  review_timeout=$(minutes_to_seconds "$review_timeout_minutes" 35791394 '--timeout-minutes')
elif [[ -n $review_timeout_seconds ]]; then
  if [[ ! $review_timeout_seconds =~ ^[0-9]+$ ]]; then
    printf '%s\n' '--timeout must be a non-negative integer.' >&2
    exit 2
  fi
  review_timeout=$(normalize_integer "$review_timeout_seconds")
else
  review_timeout=0
fi
if [[ ${#review_timeout} -gt 10 ]] ||
  [[ ${#review_timeout} -eq 10 && $review_timeout > 2147483647 ]]; then
  printf '%s\n' '--timeout must not exceed 2147483647 seconds.' >&2
  exit 2
fi
review_timeout=$((10#$review_timeout))

if [[ -n $review_jitter_minutes ]]; then
  review_jitter=$(minutes_to_seconds "$review_jitter_minutes" 546 '--jitter-minutes')
elif [[ -n $review_jitter_seconds ]]; then
  if [[ ! $review_jitter_seconds =~ ^[0-9]+$ ]]; then
    printf '%s\n' '--jitter must be a non-negative integer.' >&2
    exit 2
  fi
  review_jitter=$(normalize_integer "$review_jitter_seconds")
else
  review_jitter=0
fi
if [[ ${#review_jitter} -gt 5 ]] ||
  [[ ${#review_jitter} -eq 5 && $review_jitter > 32767 ]]; then
  printf '%s\n' '--jitter must not exceed 32767 seconds.' >&2
  exit 2
fi
review_jitter=$((10#$review_jitter))

if [[ -n $interval_minutes ]]; then
  interval=$(minutes_to_seconds "$interval_minutes" 35791394 '--interval-minutes')
elif [[ -n $interval_seconds ]]; then
  if [[ ! $interval_seconds =~ ^[1-9][0-9]*$ ]]; then
    printf '%s\n' '--interval must be a positive integer.' >&2
    exit 2
  fi
  interval=$(normalize_integer "$interval_seconds")
else
  interval=300
fi
if [[ ! $interval =~ ^[1-9][0-9]*$ ]]; then
  printf '%s\n' '--interval must be a positive integer.' >&2
  exit 2
fi
if [[ -n $hook && ! -x $hook ]]; then
  printf 'Notification hook is not executable: %s\n' "$hook" >&2
  exit 2
fi

mkdir -p "$state_dir"
watch_lock="$state_dir/watch.lock"
watch_lock_owner=

release_watch_lock() {
  if [[ -n $watch_lock_owner && -L $watch_lock && $(readlink "$watch_lock" 2>/dev/null || true) == "$watch_lock_owner" ]]; then
    unlink "$watch_lock" 2>/dev/null || true
  fi
}

acquire_watch_lock() {
  local owner
  if ln -s "$$" "$watch_lock" 2>/dev/null; then
    watch_lock_owner=$$
    trap release_watch_lock EXIT
    return
  fi

  owner=$(readlink "$watch_lock" 2>/dev/null || true)
  if [[ $owner =~ ^[1-9][0-9]*$ ]] && kill -0 "$owner" 2>/dev/null; then
    printf 'Another PR watcher is already using %s (PID %s).\n' "$state_dir" "$owner" >&2
    exit 1
  fi

  unlink "$watch_lock" 2>/dev/null || true
  if ! ln -s "$$" "$watch_lock" 2>/dev/null; then
    printf 'Another PR watcher acquired %s while removing a stale lock.\n' "$state_dir" >&2
    exit 1
  fi
  watch_lock_owner=$$
  trap release_watch_lock EXIT
}

acquire_watch_lock
state_file="$state_dir/dispatched-prs"
touch "$state_file"
heartbeat_file="$state_dir/heartbeat.json"
events_file="$state_dir/events.jsonl"

policy_hash=$(printf '%s\0%s\0%s' "$instructions" "$provider" "$target" | shasum -a 256 | cut -d ' ' -f 1)

dispatch_key() {
  printf '%s\t%s\t%s\n' "$1" "$2" "$policy_hash"
}

already_dispatched() {
  grep -Fqx -- "$(dispatch_key "$1" "$2")" "$state_file" ||
    jq -e --arg pr "$1" --arg head "$2" --arg policy "$policy_hash" \
      'select(.pr_url == $pr and .head_oid == $head and .policy_hash == $policy)' \
      "$state_dir/dispatches.jsonl" >/dev/null 2>&1
}

write_heartbeat() {
  local status=$1 error=${2:-} tmp
  tmp=$(mktemp "$state_dir/.heartbeat.XXXXXX")
  jq -cn --arg timestamp "$(date -u +%Y-%m-%dT%H:%M:%SZ)" --arg status "$status" \
    --arg repo "$repository" --arg org "$organization" --arg user "$user" --arg error "$error" \
    '{timestamp:$timestamp,status:$status,scope:{repo:$repo,org:$org,user:$user},error:($error // "")}' >"$tmp"
  mv "$tmp" "$heartbeat_file"
}

record_event() {
  local event=$1 pr_url=$2 head_oid=${3:-} error=${4:-}
  local event_record
  event_record=$(jq -cn --arg timestamp "$(date -u +%Y-%m-%dT%H:%M:%SZ)" --arg event "$event" \
    --arg pr_url "$pr_url" --arg head_oid "$head_oid" --arg error "$error" --arg policy_hash "$policy_hash" \
    '{timestamp:$timestamp,event:$event,pr_url:$pr_url,head_oid:$head_oid,policy_hash:$policy_hash,error:($error // "")}')
  printf '%s\n' "$event_record" >>"$events_file"
  gc event emit "review.$event" --subject "$pr_url" --payload "$event_record" >/dev/null 2>&1 || true
}


random_jitter() {
  local range=$((review_jitter + 1))
  local limit=$((32768 / range * range))
  local sample
  while :; do
    sample=$RANDOM
    if ((sample < limit)); then
      printf '%s\n' "$((sample % range))"
      return
    fi
  done
}
waited_for_dispatch=0
wait_before_dispatch() {
  local delay=$review_timeout
  if ((review_jitter > 0)); then
    delay=$((delay + $(random_jitter)))
  fi
  if ((delay > 0)); then
    printf 'Waiting %s seconds before dispatching a PR review.\n' "$delay" >&2
    sleep "$delay"
  fi
  waited_for_dispatch=$delay
}

dispatch_once() {
  local -a search_args=(search prs --state open --json url --jq '.[].url' --limit "$limit")
  if [[ -n $review_requested ]]; then
    search_args+=(--review-requested "$review_requested")
  fi
  if [[ -n $repository ]]; then
    search_args+=(--repo "$repository")
  elif [[ -n $organization ]]; then
    search_args+=(--owner "$organization")
  else
    search_args+=(--owner "$user")
  fi
  if [[ -n $search_query ]]; then
    search_args+=(-- "$search_query")
  fi

  local pr_url head_ref_oid pr_urls refreshed_pr_urls
  local -a dispatch_args
  if ! pr_urls=$(gh "${search_args[@]}" 2>"$state_dir/.search-error"); then
    local local_error
    local_error=$(cat "$state_dir/.search-error" 2>/dev/null || true)
    write_heartbeat failure "$local_error"
    record_event failed "" "" "$local_error"
    trash "$state_dir/.search-error" 2>/dev/null || true
    return 1
  fi
  trash "$state_dir/.search-error" 2>/dev/null || true
  while IFS= read -r pr_url; do
    [[ -z $pr_url ]] && continue
    if ! head_ref_oid=$(gh pr view "$pr_url" --json headRefOid --jq .headRefOid 2>"$state_dir/.view-error"); then
      local local_error
      local_error=$(cat "$state_dir/.view-error" 2>/dev/null || true)
      trash "$state_dir/.view-error" 2>/dev/null || true
      write_heartbeat failure "$local_error"
      record_event failed "$pr_url" "" "$local_error"
      return 1
    fi
    trash "$state_dir/.view-error" 2>/dev/null || true
    if already_dispatched "$pr_url" "$head_ref_oid"; then
      continue
    fi
    wait_before_dispatch

    if ((waited_for_dispatch > 0)); then
      if ! refreshed_pr_urls=$(gh "${search_args[@]}" 2>"$state_dir/.search-error"); then
        local local_error
        local_error=$(cat "$state_dir/.search-error" 2>/dev/null || true)
        trash "$state_dir/.search-error" 2>/dev/null || true
        write_heartbeat failure "$local_error"
        record_event failed "$pr_url" "$head_ref_oid" "$local_error"
        return 1
      fi
      trash "$state_dir/.search-error" 2>/dev/null || true
      if ! grep -Fqx -- "$pr_url" <<<"$refreshed_pr_urls"; then
        record_event skipped "$pr_url" "$head_ref_oid" "Review is no longer requested"
        continue
      fi
      if ! head_ref_oid=$(gh pr view "$pr_url" --json headRefOid --jq .headRefOid 2>"$state_dir/.view-error"); then
        local local_error
        local_error=$(cat "$state_dir/.view-error" 2>/dev/null || true)
        trash "$state_dir/.view-error" 2>/dev/null || true
        write_heartbeat failure "$local_error"
        record_event failed "$pr_url" "" "$local_error"
        return 1
      fi
      trash "$state_dir/.view-error" 2>/dev/null || true
      if already_dispatched "$pr_url" "$head_ref_oid"; then
        continue
      fi
    fi

    record_event discovered "$pr_url" "$head_ref_oid"
    dispatch_args=(
      --pr "$pr_url"
      --instructions "$instructions"
      --provider "$provider"
      --target "$target"
      --state-dir "$state_dir"
      --head-oid "$head_ref_oid"
    )
    if [[ -n $hook ]]; then
      dispatch_args+=(--hook "$hook")
    fi
    if ! "${GC_CITY:-$PWD}/scripts/dispatch-review.sh" "${dispatch_args[@]}"; then
      write_heartbeat failure "Review dispatch failed for $pr_url"
      return 1
    fi

    dispatch_key "$pr_url" "$head_ref_oid" >> "$state_file"
  done <<< "$pr_urls"
  write_heartbeat success
}

if [[ $watch != 1 ]]; then
  dispatch_once
  exit 0
fi

while :; do
  if ! dispatch_once; then
    printf 'PR watch poll failed; retrying in %s seconds.\n' "$interval" >&2
  fi
  sleep "$interval"
done

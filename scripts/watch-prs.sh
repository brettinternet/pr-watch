#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/watch-prs.sh (--repo OWNER/REPO | --org ORG | --user USER) [options]

Finds open pull requests where the authenticated GitHub user is requested as a
reviewer, dispatches each head revision and review policy once to Gas City, and
records local dispatch state.

Scope (exactly one required):
  --repo OWNER/REPO         One repository (PR_WATCH_REPOSITORY)
  --org ORG                 Repositories owned by an organization (PR_WATCH_ORGANIZATION)
  --user USER               Repositories owned by a user (PR_WATCH_USER)

Options:
  --instructions TEXT       Additional review instructions (PR_WATCH_INSTRUCTIONS)
  --hook PATH               Executable notification hook (PR_WATCH_HOOK)
  --provider NAME           claude, codex, or omp (PR_WATCH_PROVIDER; default: codex)
  --target AGENT            Override the selected provider's reviewer agent (PR_WATCH_TARGET)
  --state-dir PATH          Local dispatch state (PR_WATCH_STATE_DIR; default: .pr-watch)
  --timeout SECONDS         Wait before each new review dispatch, 0–2147483647 (PR_WATCH_REVIEW_TIMEOUT; default: 0)
  --jitter SECONDS          Add a random 0–SECONDS delay, 0–32767 (PR_WATCH_REVIEW_JITTER; default: 0)
  --limit NUMBER            Maximum PRs per poll (PR_WATCH_LIMIT; default: 30)
  --watch                   Poll repeatedly (PR_WATCH_WATCH=1)
  --interval SECONDS        Poll interval when watching (PR_WATCH_INTERVAL; default: 300)
  -h, --help                Show this help

Use `task state:clear` to allow all currently matching PRs to be dispatched again.
EOF
}

repository=${PR_WATCH_REPOSITORY:-}
organization=${PR_WATCH_ORGANIZATION:-}
user=${PR_WATCH_USER:-}
instructions=${PR_WATCH_INSTRUCTIONS:-Review for correctness, security, regressions, and missing tests.}
hook=${PR_WATCH_HOOK:-}
provider=${PR_WATCH_PROVIDER:-codex}
target=${PR_WATCH_TARGET:-}
state_dir=${PR_WATCH_STATE_DIR:-$PWD/.pr-watch}
review_timeout=${PR_WATCH_REVIEW_TIMEOUT:-0}
review_jitter=${PR_WATCH_REVIEW_JITTER:-0}
limit=${PR_WATCH_LIMIT:-30}
watch=${PR_WATCH_WATCH:-0}
interval=${PR_WATCH_INTERVAL:-300}

while (($#)); do
  case $1 in
    --repo) repository=${2:?missing value for --repo}; organization=; user=; shift 2 ;;
    --org) organization=${2:?missing value for --org}; repository=; user=; shift 2 ;;
    --user) user=${2:?missing value for --user}; repository=; organization=; shift 2 ;;
    --instructions) instructions=${2:?missing value for --instructions}; shift 2 ;;
    --hook) hook=${2:?missing value for --hook}; shift 2 ;;
    --provider) provider=${2:?missing value for --provider}; shift 2 ;;
    --target) target=${2:?missing value for --target}; shift 2 ;;
    --state-dir) state_dir=${2:?missing value for --state-dir}; shift 2 ;;
    --timeout) review_timeout=${2:?missing value for --timeout}; shift 2 ;;
    --jitter) review_jitter=${2:?missing value for --jitter}; shift 2 ;;
    --limit) limit=${2:?missing value for --limit}; shift 2 ;;
    --watch) watch=1; shift ;;
    --interval) interval=${2:?missing value for --interval}; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'Unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
done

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

if [[ ! $limit =~ ^[1-9][0-9]*$ || ! $interval =~ ^[1-9][0-9]*$ ]]; then
  printf '%s\n' '--limit and --interval must be positive integers.' >&2
  exit 2
fi

if [[ ! $review_timeout =~ ^[0-9]+$ || ! $review_jitter =~ ^[0-9]+$ ]]; then
  printf '%s\n' '--timeout and --jitter must be non-negative integers.' >&2
  exit 2
fi

normalize_seconds() {
  local value=$1
  while [[ ${#value} -gt 1 && ${value:0:1} == 0 ]]; do
    value=${value#0}
  done
  printf '%s\n' "$value"
}

review_timeout=$(normalize_seconds "$review_timeout")
review_jitter=$(normalize_seconds "$review_jitter")
if [[ ${#review_timeout} -gt 10 ]] ||
  [[ ${#review_timeout} -eq 10 && $review_timeout > 2147483647 ]]; then
  printf '%s\n' '--timeout must not exceed 2147483647 seconds.' >&2
  exit 2
fi
if [[ ${#review_jitter} -gt 5 ]] ||
  [[ ${#review_jitter} -eq 5 && $review_jitter > 32767 ]]; then
  printf '%s\n' '--jitter must not exceed 32767 seconds.' >&2
  exit 2
fi
review_timeout=$((10#$review_timeout))
review_jitter=$((10#$review_jitter))
if [[ -n $hook && ! -x $hook ]]; then
  printf 'Notification hook is not executable: %s\n' "$hook" >&2
  exit 2
fi

mkdir -p "$state_dir"
state_file="$state_dir/dispatched-prs"
touch "$state_file"

policy_hash=$(printf '%s\0%s\0%s' "$instructions" "$provider" "$target" | shasum -a 256 | cut -d ' ' -f 1)

dispatch_key() {
  printf '%s\t%s\t%s\n' "$1" "$2" "$policy_hash"
}

already_dispatched() {
  grep -Fqx -- "$(dispatch_key "$1" "$2")" "$state_file"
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
wait_before_dispatch() {
  local delay=$review_timeout
  if ((review_jitter > 0)); then
    delay=$((delay + $(random_jitter)))
  fi
  if ((delay > 0)); then
    printf 'Waiting %s seconds before dispatching a PR review.\n' "$delay" >&2
    sleep "$delay"
  fi
}

dispatch_once() {
  local -a search_args=(search prs --state open --review-requested @me --json url --jq '.[].url' --limit "$limit")
  if [[ -n $repository ]]; then
    search_args+=(--repo "$repository")
  elif [[ -n $organization ]]; then
    search_args+=(--owner "$organization")
  else
    search_args+=(--owner "$user")
  fi

  local pr_url head_ref_oid pr_urls
  local -a dispatch_args
  pr_urls=$(gh "${search_args[@]}")
  while IFS= read -r pr_url; do
    [[ -z $pr_url ]] && continue
    head_ref_oid=$(gh pr view "$pr_url" --json headRefOid --jq .headRefOid)
    if already_dispatched "$pr_url" "$head_ref_oid"; then
      continue
    fi

    dispatch_args=(
      --pr "$pr_url"
      --instructions "$instructions"
      --provider "$provider"
      --target "$target"
    )
    if [[ -n $hook ]]; then
      dispatch_args+=(--hook "$hook")
    fi
    wait_before_dispatch
    "${GC_CITY:-$PWD}/scripts/dispatch-review.sh" "${dispatch_args[@]}"

    dispatch_key "$pr_url" "$head_ref_oid" >> "$state_file"
  done <<< "$pr_urls"
}

dispatch_once
while [[ $watch == 1 ]]; do
  sleep "$interval"
  dispatch_once
done

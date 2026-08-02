#!/usr/bin/env bash
set -euo pipefail

usage() { cat <<'EOF'
Usage: scripts/status.sh (--repo OWNER/REPO | --org ORG | --user USER) [--review-requested USER | --no-review-requested] [--search-query QUERY] [--state-dir PATH] [--stale-after SECONDS] [--json]
Show review-requested PR pipeline and merge-readiness status.
EOF
}

repository=${PR_WATCH_REPOSITORY:-}; organization=${PR_WATCH_ORGANIZATION:-}; user=${PR_WATCH_USER:-}
review_requested=${PR_WATCH_REVIEW_REQUESTED-@me}
search_query=${PR_WATCH_SEARCH_QUERY-}
state_dir=${PR_WATCH_STATE_DIR:-${GC_CITY:-$PWD}/.pr-watch}; json_output=0; stale_after=${PR_WATCH_HEARTBEAT_STALE_AFTER:-900}
while (($#)); do
  case $1 in
    --repo) repository=${2:?missing value for --repo}; organization=; user=; shift 2 ;;
    --org) organization=${2:?missing value for --org}; repository=; user=; shift 2 ;;
    --user) user=${2:?missing value for --user}; repository=; organization=; shift 2 ;;
    --review-requested) review_requested=${2:?missing value for --review-requested}; shift 2 ;;
    --no-review-requested) review_requested=; shift ;;
    --search-query) search_query=${2:?missing value for --search-query}; shift 2 ;;
    --state-dir) state_dir=${2:?missing value for --state-dir}; shift 2 ;;
    --stale-after) stale_after=${2:?missing value for --stale-after}; shift 2 ;;
    --json) json_output=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'Unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
done
scope_count=0; [[ -n $repository ]] && ((scope_count += 1)); [[ -n $organization ]] && ((scope_count += 1)); [[ -n $user ]] && ((scope_count += 1))
if ((scope_count != 1)); then printf 'Specify exactly one scope: --repo, --org, or --user.\n' >&2; exit 2; fi
if [[ ! $stale_after =~ ^[0-9]+$ ]]; then printf '%s\n' '--stale-after must be a non-negative integer.' >&2; exit 2; fi

mkdir -p "$state_dir"
search_args=(search prs --state open --json url --jq '.[].url' --limit "${PR_WATCH_LIMIT:-30}")
if [[ -n $review_requested ]]; then search_args+=(--review-requested "$review_requested"); fi
if [[ -n $repository ]]; then search_args+=(--repo "$repository"); elif [[ -n $organization ]]; then search_args+=(--owner "$organization"); else search_args+=(--owner "$user"); fi
if [[ -n $search_query ]]; then search_args+=(-- "$search_query"); fi
search_error=''; if ! pr_urls=$(gh "${search_args[@]}" 2>"$state_dir/.status-search-error"); then search_error=$(cat "$state_dir/.status-search-error" 2>/dev/null || true); pr_urls=''; fi
trash "$state_dir/.status-search-error" 2>/dev/null || true
requested_pr_urls=$pr_urls

heartbeat='null'; heartbeat_status=missing; heartbeat_stale=true
if [[ -f $state_dir/heartbeat.json ]]; then
  if heartbeat=$(jq -ce . "$state_dir/heartbeat.json" 2>/dev/null); then
    heartbeat_status=$(printf '%s' "$heartbeat" | jq -r '.status // "unknown"')
    heartbeat_timestamp=$(printf '%s' "$heartbeat" | jq -r '.timestamp // ""')
    heartbeat_epoch=$(date -j -f '%Y-%m-%dT%H:%M:%SZ' "$heartbeat_timestamp" '+%s' 2>/dev/null || date -d "$heartbeat_timestamp" '+%s' 2>/dev/null || printf '0'); now_epoch=$(date '+%s')
    if [[ $heartbeat_epoch =~ ^[0-9]+$ ]] && (( now_epoch >= heartbeat_epoch && now_epoch - heartbeat_epoch <= stale_after )); then heartbeat_stale=false; fi
  else
    heartbeat=null; heartbeat_status=invalid
  fi
fi
dispatches='[]'; [[ -f $state_dir/dispatches.jsonl ]] && dispatches=$(jq -s '.' "$state_dir/dispatches.jsonl" 2>/dev/null || printf '[]')
if [[ -f $state_dir/dispatched-prs ]]; then
  legacy=$(jq -Rsc 'split("\n") | map(select(length > 0) | (split("\t") | {pr_url:.[0],head_oid:.[1],policy_hash:(.[2] // ""),legacy:true}))' "$state_dir/dispatched-prs")
  dispatches=$(jq -cn --argjson a "$dispatches" --argjson b "$legacy" '$a + $b')
fi
events='[]'; [[ -f $state_dir/events.jsonl ]] && events=$(jq -s '.' "$state_dir/events.jsonl" 2>/dev/null || printf '[]')
local_pr_urls=$(jq -nr --argjson dispatches "$dispatches" --argjson events "$events" '[$dispatches[].pr_url, $events[].pr_url] | unique[] | select(length > 0)')
pr_urls=$(printf '%s\n%s\n' "$requested_pr_urls" "$local_pr_urls" | awk 'NF && !seen[$0]++')

github_ok=true; github_error=''; viewer_login=''
if [[ -n $search_error ]]; then github_ok=false; github_error=$search_error; fi
if ! viewer_login=$(gh api user --jq .login 2>"$state_dir/.github-user-error"); then
  github_ok=false
  github_error=$(cat "$state_dir/.github-user-error" 2>/dev/null || true)
elif [[ -z $viewer_login ]]; then
  github_ok=false
  github_error='GitHub returned an empty authenticated-user login'
fi
trash "$state_dir/.github-user-error" 2>/dev/null || true

gc_status=null; gc_ok=true; gc_error=''; gc_output=$(mktemp); trap 'trash "$gc_output" 2>/dev/null || true' EXIT
if ! gc status --json >"$gc_output" 2>"$state_dir/.gc-status-error"; then
  gc_ok=false; gc_error=$(cat "$state_dir/.gc-status-error" 2>/dev/null || true)
elif ! gc_status=$(jq -ce . "$gc_output" 2>/dev/null); then
  gc_ok=false; gc_error='Gas City returned invalid status JSON'; gc_status=null
fi
trash "$state_dir/.gc-status-error" 2>/dev/null || true
gc_sessions=null; gc_sessions_ok=true; gc_sessions_error=''; gc_sessions_output=$(mktemp)
if ! gc session list --json >"$gc_sessions_output" 2>"$state_dir/.gc-session-error"; then
  gc_sessions_ok=false; gc_sessions_error=$(cat "$state_dir/.gc-session-error" 2>/dev/null || true)
elif ! gc_sessions=$(jq -ce . "$gc_sessions_output" 2>/dev/null); then
  gc_sessions_ok=false; gc_sessions_error='Gas City returned invalid session JSON'; gc_sessions=null
fi
trash "$state_dir/.gc-session-error" 2>/dev/null || true; trash "$gc_sessions_output" 2>/dev/null || true

prs='[]'
while IFS= read -r pr_url; do
  [[ -z $pr_url ]] && continue
  detail_error=''; if ! details=$(gh pr view "$pr_url" --json url,headRefOid,isDraft,mergeStateStatus,mergeable,reviewDecision,statusCheckRollup,reviews 2>"$state_dir/.detail-error"); then detail_error=$(cat "$state_dir/.detail-error" 2>/dev/null || true); details='{}'; github_ok=false; fi
  trash "$state_dir/.detail-error" 2>/dev/null || true
  if ! jq -e . >/dev/null 2>&1 <<<"$details"; then detail_error='GitHub returned invalid PR detail JSON'; details='{}'; github_ok=false; fi
  head_oid=$(jq -r '.headRefOid // ""' <<<"$details")
  review_requested=null
  if [[ -z $search_error ]]; then
    review_requested=false
    if grep -Fqx -- "$pr_url" <<<"$requested_pr_urls"; then review_requested=true; fi
  fi
  dispatch=$(jq -cn --arg pr "$pr_url" --arg head "$head_oid" --argjson all "$dispatches" '$all | map(select(.pr_url == $pr and .head_oid == $head)) | sort_by(.timestamp) | .[-1] // null')
  failed=$(jq -cn --arg pr "$pr_url" --arg head "$head_oid" --argjson all "$events" '$all | map(select(.event == "failed" and .pr_url == $pr and (.head_oid == $head or .head_oid == ""))) | sort_by(.timestamp) | .[-1] // null')
  reviewed=$(jq -r --arg login "$viewer_login" --arg head "$head_oid" 'any(.reviews[]?; (.author.login // "") == $login and ((.commit.oid // .commitOid // "") == $head))' <<<"$details")
  if [[ $detail_error ]] || [[ -z $viewer_login ]]; then reviewed=$(jq -nr --arg pr "$pr_url" --arg head "$head_oid" --argjson all "$events" '$all | any(.[]; .event == "reviewed" and .pr_url == $pr and (.head_oid == $head or .head_oid == ""))'); fi
  review_state=available
  [[ $review_requested == false ]] && review_state=no_longer_requested
  [[ $failed != null ]] && review_state=failed
  [[ $dispatch != null ]] && review_state=dispatched
  [[ $reviewed == true ]] && review_state=reviewed
  readiness_state=ready; readiness_reason=ready
  if [[ $detail_error ]]; then readiness_state=unknown; readiness_reason=probe_failed
  elif [[ $(jq -r '.isDraft // false' <<<"$details") == true ]]; then readiness_state=blocked; readiness_reason=draft
  elif [[ $(jq -r '.mergeable // ""' <<<"$details") == CONFLICTING || $(jq -r '.mergeStateStatus // ""' <<<"$details") == DIRTY ]]; then readiness_state=blocked; readiness_reason=conflicts
  elif [[ $(jq -r '.mergeStateStatus // ""' <<<"$details") == BEHIND ]]; then readiness_state=blocked; readiness_reason=behind
  elif [[ $(jq -r '.mergeStateStatus // ""' <<<"$details") == BLOCKED ]]; then readiness_state=blocked; readiness_reason=merge_blocked
  elif [[ $(jq -r '.mergeStateStatus // ""' <<<"$details") == UNSTABLE ]]; then readiness_state=blocked; readiness_reason=checks_failed
  elif [[ $(jq -r '.mergeStateStatus // ""' <<<"$details") == UNKNOWN || $(jq -r '.mergeable // ""' <<<"$details") == UNKNOWN ]]; then readiness_state=unknown; readiness_reason=mergeability_unknown
  elif jq -e '[.statusCheckRollup[]? | select((.conclusion // .state // "") | IN("FAILURE","ERROR","CANCELLED"))] | length > 0' <<<"$details" >/dev/null 2>&1; then readiness_state=blocked; readiness_reason=checks_failed
  elif jq -e '[.statusCheckRollup[]? | select((.status // .state // "") | IN("QUEUED","IN_PROGRESS","PENDING"))] | length > 0' <<<"$details" >/dev/null 2>&1; then readiness_state=pending; readiness_reason=checks_pending; fi
  prs=$(jq -cn --argjson arr "$prs" --argjson detail "$details" --arg pr_url "$pr_url" --argjson review_requested "$review_requested" --argjson dispatch "$dispatch" --arg review_state "$review_state" --arg readiness_state "$readiness_state" --arg readiness_reason "$readiness_reason" --arg detail_error "$detail_error" '$arr + [$detail + {url:$pr_url,review_requested:$review_requested,review_state:$review_state,readiness:{state:$readiness_state,reason:$readiness_reason},dispatch:$dispatch,probe:{ok:($detail_error == ""),error:$detail_error}}]')
done <<<"$pr_urls"

scope=$(jq -cn --arg repo "$repository" --arg org "$organization" --arg user "$user" '{repo:$repo,org:$org,user:$user}')
result=$(jq -cn --argjson scope "$scope" --argjson prs "$prs" --argjson heartbeat "$heartbeat" --arg heartbeat_status "$heartbeat_status" --argjson heartbeat_stale "$heartbeat_stale" --arg search_error "$search_error" --argjson github_ok "$github_ok" --arg viewer_login "$viewer_login" --arg github_error "$github_error" --argjson gc_status "$gc_status" --argjson gc_ok "$gc_ok" --arg gc_error "$gc_error" --argjson gc_sessions "$gc_sessions" --argjson gc_sessions_ok "$gc_sessions_ok" --arg gc_sessions_error "$gc_sessions_error" '{generated_at:(now|todateiso8601),scope:$scope,pull_requests:$prs,github:{ok:$github_ok,viewer:$viewer_login,error:($github_error // "")},watcher:{heartbeat:$heartbeat,status:$heartbeat_status,stale:$heartbeat_stale,search_error:($search_error // "")},gas_city:{ok:$gc_ok,status:$gc_status,error:($gc_error // ""),sessions:{ok:$gc_sessions_ok,data:$gc_sessions,error:($gc_sessions_error // "")}}}')
if ((json_output)); then printf '%s\n' "$result"; else jq -r '.pull_requests[] | "\(.url)\t\(.review_state)\t\(.readiness.state):\(.readiness.reason)"' <<<"$result"; jq -r '"watcher\t" + .watcher.status + (if .watcher.stale then " (stale)" else "" end) + "\tgas-city=" + (if .gas_city.ok then "ok" else "degraded" end)' <<<"$result"; fi

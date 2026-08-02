#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/dispatch-review.sh --pr URL [options]

Dispatches the Gas City `pr-review` formula to a reviewer agent.

Options:
  --pr URL                 Pull-request URL (required; PR_WATCH_PR_URL)
  --instructions TEXT      Additional review instructions (PR_WATCH_INSTRUCTIONS)
  --instructions-file PATH Read additional review instructions from a file (PR_WATCH_INSTRUCTIONS_FILE)
  --hook PATH              Executable notification hook (PR_WATCH_HOOK)
  --provider NAME          claude, codex, or omp (PR_WATCH_PROVIDER; default: codex)
  --target AGENT           Override the selected provider's reviewer agent (PR_WATCH_TARGET)
  --state-dir PATH         Local event state (PR_WATCH_STATE_DIR; default: .pr-watch)
  --head-oid OID           Head revision for durable dispatch evidence
  -h, --help               Show this help

When --hook is omitted, setting both PUSHOVER_TOKEN and PUSHOVER_USER_KEY uses
the bundled Pushover hook for the completed-review notification.
EOF
}

pr_url=${PR_WATCH_PR_URL:-}
instructions=${PR_WATCH_INSTRUCTIONS:-}
instructions_file=${PR_WATCH_INSTRUCTIONS_FILE:-}
hook=${PR_WATCH_HOOK:-}
provider=${PR_WATCH_PROVIDER:-codex}
target=${PR_WATCH_TARGET:-}
state_dir=${PR_WATCH_STATE_DIR:-${GC_CITY:-$PWD}/.pr-watch}
head_oid=${PR_WATCH_HEAD_OID:-}

while (($#)); do
  case $1 in
    --pr) pr_url=${2:?missing value for --pr}; shift 2 ;;
    --instructions) instructions=${2:?missing value for --instructions}; instructions_file=; shift 2 ;;
    --instructions-file) instructions_file=${2:?missing value for --instructions-file}; instructions=; shift 2 ;;
    --hook) hook=${2:?missing value for --hook}; shift 2 ;;
    --provider) provider=${2:?missing value for --provider}; shift 2 ;;
    --target) target=${2:?missing value for --target}; shift 2 ;;
    --state-dir) state_dir=${2:?missing value for --state-dir}; shift 2 ;;
    --head-oid) head_oid=${2:?missing value for --head-oid}; shift 2 ;;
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

if [[ -z $pr_url ]]; then
  printf 'A pull-request URL is required (--pr or PR_WATCH_PR_URL).\n' >&2
  exit 2
fi

case $provider in
  claude|codex|omp) ;;
  *) printf 'Unsupported provider: %s (expected claude, codex, or omp).\n' "$provider" >&2; exit 2 ;;
esac
if [[ -z $target ]]; then
  target="reviewer-$provider"
fi

if [[ -z $hook && (-n ${PUSHOVER_TOKEN:-} || -n ${PUSHOVER_USER_KEY:-}) ]]; then
  if [[ -z ${PUSHOVER_TOKEN:-} || -z ${PUSHOVER_USER_KEY:-} ]]; then
    printf 'Set both PUSHOVER_TOKEN and PUSHOVER_USER_KEY to enable Pushover notifications.\n' >&2
    exit 2
  fi
  hook="${GC_CITY:-$PWD}/scripts/pushover-hook.sh"
fi

if [[ -n $hook && ! -x $hook ]]; then
  printf 'Notification hook is not executable: %s\n' "$hook" >&2
  exit 2
fi

if [[ -n $hook && $hook != /* ]]; then
  hook="$(cd "$(dirname "$hook")" && pwd)/$(basename "$hook")"
fi

mkdir -p "$state_dir"
policy_hash=$(printf '%s\0%s\0%s' "$instructions" "$provider" "$target" | shasum -a 256 | cut -d ' ' -f 1)
timestamp=$(date -u +%Y-%m-%dT%H:%M:%SZ)
if [[ -z $head_oid ]] && command -v gh >/dev/null 2>&1; then
  head_oid=$(gh pr view "$pr_url" --json headRefOid --jq .headRefOid 2>/dev/null || true)
fi

gc_result=$(mktemp)
trap 'trash "$gc_result" 2>/dev/null || true' EXIT
if ! gc sling --json "$target" pr-review --formula \
  --var "pr_url=$pr_url" \
  --var "review_instructions=$instructions" \
  --var "provider=$provider" \
  --var "notification_hook=$hook" >"$gc_result"; then
  failed_record=$(jq -cn --arg timestamp "$timestamp" --arg event failed --arg pr_url "$pr_url" --arg head_oid "$head_oid" --arg policy_hash "$policy_hash" '{timestamp:$timestamp,event:$event,pr_url:$pr_url,head_oid:$head_oid,policy_hash:$policy_hash}')
  printf '%s\n' "$failed_record" >> "$state_dir/events.jsonl"
  gc event emit review.failed --subject "$pr_url" --payload "$failed_record" >/dev/null 2>&1 || true
  printf 'Gas City dispatch failed for %s.\n' "$pr_url" >&2
  exit 1
fi

if ! jq -e '.ok == true and .success == true and any([.bead_id, .molecule_id, .workflow_id][]; type == "string" and length > 0)' "$gc_result" >/dev/null 2>&1; then
  failed_record=$(jq -cn --arg timestamp "$timestamp" --arg event failed --arg pr_url "$pr_url" --arg head_oid "$head_oid" --arg policy_hash "$policy_hash" --arg error "Gas City returned an invalid dispatch result" '{timestamp:$timestamp,event:$event,pr_url:$pr_url,head_oid:$head_oid,policy_hash:$policy_hash,error:$error}')
  printf '%s\n' "$failed_record" >> "$state_dir/events.jsonl"
  gc event emit review.failed --subject "$pr_url" --payload "$failed_record" >/dev/null 2>&1 || true
  printf 'Gas City returned an invalid dispatch result for %s.\n' "$pr_url" >&2
  exit 1
fi

gc_json=$(cat "$gc_result")
bead_id=$(printf '%s' "$gc_json" | jq -r '(.bead_id // .beadId // .bead.id // .result.bead_id // .result.beadId // "")' 2>/dev/null || true)
molecule_id=$(printf '%s' "$gc_json" | jq -r '(.molecule_id // .moleculeId // .molecule.id // .result.molecule_id // .result.moleculeId // "")' 2>/dev/null || true)
workflow_id=$(printf '%s' "$gc_json" | jq -r '(.workflow_id // .workflowId // .workflow.id // .result.workflow_id // .result.workflowId // "")' 2>/dev/null || true)
dashboard_url=$(printf '%s' "$gc_json" | jq -r '(.dashboard_url // .dashboardUrl // .url // .result.dashboard_url // .result.dashboardUrl // "")' 2>/dev/null || true)
gc_payload=$(jq -c . "$gc_result")
record=$(jq -cn --arg timestamp "$timestamp" --arg event dispatched --arg pr_url "$pr_url" \
  --arg head_oid "$head_oid" --arg policy_hash "$policy_hash" --arg bead_id "$bead_id" \
  --arg molecule_id "$molecule_id" --arg workflow_id "$workflow_id" --arg dashboard_url "$dashboard_url" \
  --argjson gc_result "$gc_payload" \
  '{timestamp:$timestamp,event:$event,pr_url:$pr_url,head_oid:$head_oid,policy_hash:$policy_hash,bead_id:$bead_id,molecule_id:$molecule_id,workflow_id:$workflow_id,dashboard_url:$dashboard_url,gc_result:$gc_result}')
printf '%s\n' "$record" >> "$state_dir/dispatches.jsonl"
printf '%s\n' "$record" >> "$state_dir/events.jsonl"
gc event emit review.dispatched --subject "$pr_url" --payload "$record" >/dev/null 2>&1 || true

if ! PR_WATCH_HOOK=$hook PR_WATCH_STATE_DIR=$state_dir "${GC_CITY:-$PWD}/scripts/notify.sh" \
  --event dispatched \
  --pr "$pr_url"; then
  printf 'Notification hook failed after dispatch; dispatch evidence was recorded.\n' >&2
fi

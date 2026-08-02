#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/notify.sh --event EVENT --pr URL [--hook PATH]

Runs an optional executable hook with PR_WATCH_EVENT and PR_WATCH_PR_URL set.
The hook receives no shell-interpreted arguments.

Options:
  --event EVENT      Lifecycle event (required)
  --pr URL           Pull-request URL (required)
  --hook PATH        Executable notification hook
  --state-dir PATH   Local event state (PR_WATCH_STATE_DIR; default: .pr-watch)
  --head-oid OID     Head revision for the lifecycle event
EOF
}

event=${PR_WATCH_EVENT:-}
pr_url=${PR_WATCH_PR_URL:-}
hook=${PR_WATCH_HOOK:-}
state_dir=${PR_WATCH_STATE_DIR:-${GC_CITY:-$PWD}/.pr-watch}
head_oid=${PR_WATCH_HEAD_OID:-}

while (($#)); do
  case $1 in
    --event) event=${2:?missing value for --event}; shift 2 ;;
    --pr) pr_url=${2:?missing value for --pr}; shift 2 ;;
    --hook) hook=${2:?missing value for --hook}; shift 2 ;;
    --state-dir) state_dir=${2:?missing value for --state-dir}; shift 2 ;;
    --head-oid) head_oid=${2:?missing value for --head-oid}; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'Unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -z $event || -z $pr_url ]]; then
  printf 'Both --event and --pr are required.\n' >&2
  exit 2
fi
case $event in
  dispatched|reviewed|babysit-ready|babysit-blocked) ;;
  *)
    printf 'Unsupported lifecycle event: %s\n' "$event" >&2
    exit 2
    ;;
esac

mkdir -p "$state_dir"
if [[ $event == reviewed || $event == babysit-ready || $event == babysit-blocked ]]; then
  if [[ -z $head_oid ]] && command -v gh >/dev/null 2>&1; then
    head_oid=$(gh pr view "$pr_url" --json headRefOid --jq .headRefOid 2>/dev/null || true)
  fi
  timestamp=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  event_record=$(jq -cn --arg timestamp "$timestamp" --arg event "$event" --arg pr_url "$pr_url" \
    --arg head_oid "$head_oid" '{timestamp:$timestamp,event:$event,pr_url:$pr_url,head_oid:$head_oid}')
  printf '%s\n' "$event_record" >> "$state_dir/events.jsonl"
fi
if [[ $event == reviewed ]] && command -v gc >/dev/null 2>&1; then
  gc event emit "review.$event" --subject "$pr_url" --payload "$event_record" >/dev/null 2>&1 || true
elif [[ $event == babysit-ready || $event == babysit-blocked ]] && command -v gc >/dev/null 2>&1; then
  gc event emit "babysit.${event#babysit-}" --subject "$pr_url" --payload "$event_record" >/dev/null 2>&1 || true
fi

if [[ -z $hook ]]; then
  exit 0
fi

if [[ ! -x $hook ]]; then
  printf 'Notification hook is not executable: %s\n' "$hook" >&2
  exit 2
fi

export PR_WATCH_EVENT=$event
export PR_WATCH_PR_URL=$pr_url
"$hook"

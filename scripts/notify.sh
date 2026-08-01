#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/notify.sh --event EVENT --pr URL [--hook PATH]

Runs an optional executable hook with PR_WATCH_EVENT and PR_WATCH_PR_URL set.
The hook receives no shell-interpreted arguments.
EOF
}

event=${PR_WATCH_EVENT:-}
pr_url=${PR_WATCH_PR_URL:-}
hook=${PR_WATCH_HOOK:-}

while (($#)); do
  case $1 in
    --event) event=${2:?missing value for --event}; shift 2 ;;
    --pr) pr_url=${2:?missing value for --pr}; shift 2 ;;
    --hook) hook=${2:?missing value for --hook}; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'Unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -z $event || -z $pr_url ]]; then
  printf 'Both --event and --pr are required.\n' >&2
  exit 2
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

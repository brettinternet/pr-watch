#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/dispatch-review.sh --pr URL [options]

Dispatches the Gas City `pr-review` formula to a reviewer agent.

Options:
  --pr URL                 Pull-request URL (required; PR_WATCH_PR_URL)
  --instructions TEXT      Additional review instructions (PR_WATCH_INSTRUCTIONS)
  --hook PATH              Executable notification hook (PR_WATCH_HOOK)
  --target AGENT           Gas City agent target (PR_WATCH_TARGET; default: reviewer)
  -h, --help               Show this help
EOF
}

pr_url=${PR_WATCH_PR_URL:-}
instructions=${PR_WATCH_INSTRUCTIONS:-Review for correctness, security, regressions, and missing tests.}
hook=${PR_WATCH_HOOK:-}
target=${PR_WATCH_TARGET:-reviewer}

while (($#)); do
  case $1 in
    --pr) pr_url=${2:?missing value for --pr}; shift 2 ;;
    --instructions) instructions=${2:?missing value for --instructions}; shift 2 ;;
    --hook) hook=${2:?missing value for --hook}; shift 2 ;;
    --target) target=${2:?missing value for --target}; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'Unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -z $pr_url ]]; then
  printf 'A pull-request URL is required (--pr or PR_WATCH_PR_URL).\n' >&2
  exit 2
fi

if [[ -n $hook && ! -x $hook ]]; then
  printf 'Notification hook is not executable: %s\n' "$hook" >&2
  exit 2
fi

if [[ -n $hook && $hook != /* ]]; then
  hook="$(cd "$(dirname "$hook")" && pwd)/$(basename "$hook")"
fi

gc sling "$target" pr-review --formula \
  --var "pr_url=$pr_url" \
  --var "review_instructions=$instructions" \
  --var "notification_hook=$hook"

"${GC_CITY:-$PWD}/scripts/notify.sh" \
  --event dispatched \
  --pr "$pr_url" \
  --hook "$hook"

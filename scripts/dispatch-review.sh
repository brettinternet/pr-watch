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
  --provider NAME          claude, codex, or omp (PR_WATCH_PROVIDER; default: codex)
  --target AGENT           Override the selected provider's reviewer agent (PR_WATCH_TARGET)
  -h, --help               Show this help

When --hook is omitted, setting both PUSHOVER_TOKEN and PUSHOVER_USER_KEY uses
the bundled Pushover hook for the completed-review notification.
EOF
}

pr_url=${PR_WATCH_PR_URL:-}
instructions=${PR_WATCH_INSTRUCTIONS:-Review for correctness, security, regressions, and missing tests.}
hook=${PR_WATCH_HOOK:-}
provider=${PR_WATCH_PROVIDER:-codex}
target=${PR_WATCH_TARGET:-}

while (($#)); do
  case $1 in
    --pr) pr_url=${2:?missing value for --pr}; shift 2 ;;
    --instructions) instructions=${2:?missing value for --instructions}; shift 2 ;;
    --hook) hook=${2:?missing value for --hook}; shift 2 ;;
    --provider) provider=${2:?missing value for --provider}; shift 2 ;;
    --target) target=${2:?missing value for --target}; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'Unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
done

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

gc sling "$target" pr-review --formula \
  --var "pr_url=$pr_url" \
  --var "review_instructions=$instructions" \
  --var "provider=$provider" \
  --var "notification_hook=$hook"

PR_WATCH_HOOK=$hook "${GC_CITY:-$PWD}/scripts/notify.sh" \
  --event dispatched \
  --pr "$pr_url"

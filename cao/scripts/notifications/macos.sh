#!/usr/bin/env bash
set -euo pipefail

: "${PR_WATCH_EVENT:?PR_WATCH_EVENT is required}"
: "${PR_WATCH_PR_URL:?PR_WATCH_PR_URL is required}"

message="$PR_WATCH_EVENT: $PR_WATCH_PR_URL"
if [[ -n ${PR_WATCH_SESSION_NAME:-} ]]; then
  message+=$'\n'"Session: $PR_WATCH_SESSION_NAME"
fi
if [[ -n ${PR_WATCH_DASHBOARD_URL:-} ]]; then
  message+=$'\n'"Open dashboard: $PR_WATCH_DASHBOARD_URL"
fi
osascript - "PR Watch" "$message" <<'APPLESCRIPT'
on run argv
  display notification item 2 of argv with title item 1 of argv
end run
APPLESCRIPT

#!/usr/bin/env bash
set -euo pipefail

: "${PUSHOVER_TOKEN:?Set PUSHOVER_TOKEN before invoking this notification method}"
: "${PUSHOVER_USER_KEY:?Set PUSHOVER_USER_KEY before invoking this notification method}"
: "${PR_WATCH_EVENT:?PR_WATCH_EVENT is required}"
: "${PR_WATCH_PR_URL:?PR_WATCH_PR_URL is required}"

message="$PR_WATCH_EVENT: $PR_WATCH_PR_URL"
if [[ -n ${PR_WATCH_SESSION_NAME:-} ]]; then
  message+=$'\n'"Session: $PR_WATCH_SESSION_NAME"
fi
if [[ -n ${PR_WATCH_DASHBOARD_URL:-} ]]; then
  message+=$'\n'"Open dashboard: $PR_WATCH_DASHBOARD_URL"
fi
curl --fail --silent --show-error \
  --data-urlencode "token=$PUSHOVER_TOKEN" \
  --data-urlencode "user=$PUSHOVER_USER_KEY" \
  --data-urlencode "title=PR Watch" \
  --data-urlencode "message=$message" \
  https://api.pushover.net/1/messages.json >/dev/null

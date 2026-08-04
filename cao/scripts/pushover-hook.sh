#!/usr/bin/env bash
set -euo pipefail

: "${PUSHOVER_TOKEN:?Set PUSHOVER_TOKEN before invoking this hook}"
: "${PUSHOVER_USER_KEY:?Set PUSHOVER_USER_KEY before invoking this hook}"
: "${PR_WATCH_EVENT:?PR_WATCH_EVENT is required}"
: "${PR_WATCH_PR_URL:?PR_WATCH_PR_URL is required}"

if [[ $PR_WATCH_EVENT != reviewed ]]; then
  exit 0
fi

curl --fail --silent --show-error \
  --config - \
  https://api.pushover.net/1/messages.json >/dev/null <<EOF
form-string = "token=$PUSHOVER_TOKEN"
form-string = "user=$PUSHOVER_USER_KEY"
form-string = "title=PR Watch"
form-string = "message=$PR_WATCH_EVENT: $PR_WATCH_PR_URL"
EOF

#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/notify.sh --event EVENT --pr URL [options]

Dispatches one lifecycle notification through zero or more configured methods.
Methods are comma-separated: hook, pushover, macos.

Options:
  --event EVENT          Lifecycle event (required)
  --pr URL               Pull-request URL (required)
  --methods METHODS      Comma-separated notification methods
  --hook PATH            Executable custom hook for the hook method
  --state-dir PATH       Local event state (default: cao/.pr-watch)
  --pin-checkout PATH    Protect this checkout directory from reaper eviction
  --head-oid OID         Head revision for the lifecycle event
  --dashboard-url URL    Local CAO dashboard link for the session
  --session-name NAME    CAO session name that needs attention
  --require-method       Exit 3 when no notification method is configured
EOF
}

script_dir=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
cao_root=$(CDPATH= cd -- "$script_dir/.." && pwd)
event=${PR_WATCH_EVENT:-}
pr_url=${PR_WATCH_PR_URL:-}
methods=${PR_WATCH_NOTIFICATION_METHODS:-}
hook=${PR_WATCH_HOOK:-}
state_dir=$cao_root/.pr-watch
pin_checkout=
head_oid=${PR_WATCH_HEAD_OID:-}
dashboard_url=${PR_WATCH_DASHBOARD_URL:-}
session_name=${PR_WATCH_SESSION_NAME:-}
require_method=false

while (($#)); do
  case $1 in
    --event) event=${2:?missing value for --event}; shift 2 ;;
    --pr) pr_url=${2:?missing value for --pr}; shift 2 ;;
    --methods) methods=${2:?missing value for --methods}; shift 2 ;;
    --hook) hook=${2:?missing value for --hook}; shift 2 ;;
    --state-dir) state_dir=${2:?missing value for --state-dir}; shift 2 ;;
    --pin-checkout) pin_checkout=${2:?missing value for --pin-checkout}; shift 2 ;;
    --head-oid) head_oid=${2:?missing value for --head-oid}; shift 2 ;;
    --dashboard-url) dashboard_url=${2:?missing value for --dashboard-url}; shift 2 ;;
    --session-name) session_name=${2:?missing value for --session-name}; shift 2 ;;
    --require-method) require_method=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'Unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -z $event || -z $pr_url ]]; then
  printf 'Both --event and --pr are required.\n' >&2
  exit 2
fi
case $event in
  dispatched|approval-requested|reviewed|babysit-ready|babysit-blocked|permission-required|delivery-failed) ;;
  *) printf 'Unsupported lifecycle event: %s\n' "$event" >&2; exit 2 ;;
esac

if [[ -n $pin_checkout && -d $pin_checkout ]]; then
  : > "$pin_checkout/.pr-watch-pinned"
fi

if [[ -z $methods ]]; then
  if [[ -n $hook ]]; then
    methods=hook
  elif [[ -n ${PUSHOVER_TOKEN:-} && -n ${PUSHOVER_USER_KEY:-} ]]; then
    methods=pushover
  fi
fi

if [[ -z $methods ]]; then
  if [[ $require_method == true ]]; then
    exit 3
  fi
  exit 0
fi

if [[ $event == reviewed || $event == babysit-ready || $event == babysit-blocked ]]; then
  if [[ -z $head_oid ]] && command -v gh >/dev/null 2>&1; then
    head_oid=$(gh pr view "$pr_url" --json headRefOid --jq .headRefOid 2>/dev/null || true)
  fi
  if ! python3 - "$state_dir/events.jsonl" "$event" "$pr_url" "$head_oid" <<'PY'
import fcntl
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
event, pr_url, head_oid = sys.argv[2:]
lock_path = path.with_suffix(path.suffix + ".lock")
path.parent.mkdir(parents=True, exist_ok=True)
with lock_path.open("a+", encoding="utf-8") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if (
                isinstance(record, dict)
                and record.get("event") == event
                and record.get("pr_url") == pr_url
                and record.get("head_oid") == head_oid
                and record.get("notification") == "succeeded"
            ):
                raise SystemExit(3)
PY
  then
    status=$?
    if (( status == 3 )); then
      exit 0
    fi
    exit "$status"
  fi
fi

export PR_WATCH_EVENT=$event
export PR_WATCH_PR_URL=$pr_url
export PR_WATCH_HEAD_OID=$head_oid
export PR_WATCH_DASHBOARD_URL=$dashboard_url
export PR_WATCH_SESSION_NAME=$session_name

failures=0
successes=0
IFS=',' read -r -a targets <<< "$methods"
for method in "${targets[@]}"; do
  method=${method//[[:space:]]/}
  case $method in
    hook)
      if [[ -z $hook || ! -x $hook ]]; then
        printf 'Notification hook is not executable: %s\n' "$hook" >&2
        failures=$((failures + 1))
      elif "$hook"; then
        successes=$((successes + 1))
      else
        failures=$((failures + 1))
      fi
      ;;
    pushover)
      if "$script_dir/notifications/pushover.sh"; then
        successes=$((successes + 1))
      else
        failures=$((failures + 1))
      fi
      ;;
    macos)
      if "$script_dir/notifications/macos.sh"; then
        successes=$((successes + 1))
      else
        failures=$((failures + 1))
      fi
      ;;
    *)
      printf 'Unsupported notification method: %s\n' "$method" >&2
      failures=$((failures + 1))
      ;;
  esac
done

if (( successes == 0 )); then
  exit "${failures:-1}"
fi

if [[ $event == reviewed || $event == babysit-ready || $event == babysit-blocked ]]; then
  python3 - "$state_dir/events.jsonl" "$event" "$pr_url" "$head_oid" <<'PY'
import fcntl
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

path = Path(sys.argv[1])
event, pr_url, head_oid = sys.argv[2:]
lock_path = path.with_suffix(path.suffix + ".lock")
path.parent.mkdir(parents=True, exist_ok=True)
with lock_path.open("a+", encoding="utf-8") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    record = {
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "event": event,
        "pr_url": pr_url,
        "head_oid": head_oid,
        "notification": "succeeded",
    }
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, separators=(",", ":")) + "\n")
PY
fi
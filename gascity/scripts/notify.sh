#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: gascity/scripts/notify.sh --event EVENT --pr URL [--hook PATH]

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
  event_record=$(python3 - "$state_dir/events.jsonl" "$event" "$pr_url" "$head_oid" <<'PY'
import fcntl
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

path = Path(sys.argv[1])
event, pr_url, head_oid = sys.argv[2:]
lock_path = path.with_suffix(path.suffix + ".lock")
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
                print("existing")
                raise SystemExit
    print(json.dumps({
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "event": event,
        "pr_url": pr_url,
        "head_oid": head_oid,
        "notification": "succeeded",
    }, separators=(",", ":")))
PY
)
  if [[ $event_record == existing ]]; then
    exit 0
  fi
  if [[ -n $hook ]]; then
    if [[ ! -x $hook ]]; then
      printf 'Notification hook is not executable: %s\n' "$hook" >&2
      exit 2
    fi
    export PR_WATCH_EVENT=$event
    export PR_WATCH_PR_URL=$pr_url
    "$hook"
  fi
  append_result=$(python3 - "$state_dir/events.jsonl" "$event_record" <<'PY'
import fcntl
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
record = json.loads(sys.argv[2])
lock_path = path.with_suffix(path.suffix + ".lock")
with lock_path.open("a+", encoding="utf-8") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                existing = json.loads(line)
            except json.JSONDecodeError:
                continue
            if (
                isinstance(existing, dict)
                and existing.get("event") == record["event"]
                and existing.get("pr_url") == record["pr_url"]
                and existing.get("head_oid") == record["head_oid"]
                and existing.get("notification") == "succeeded"
            ):
                print("existing")
                raise SystemExit
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, separators=(",", ":")) + "\n")
    print("appended")
PY
)
  if [[ $append_result == existing ]]; then
    exit 0
  fi
  if [[ $event == reviewed ]] && command -v gc >/dev/null 2>&1; then
    gc event emit "review.$event" --subject "$pr_url" --payload "$event_record" >/dev/null 2>&1 || true
  elif [[ $event == babysit-ready || $event == babysit-blocked ]] && command -v gc >/dev/null 2>&1; then
    gc event emit "babysit.${event#babysit-}" --subject "$pr_url" --payload "$event_record" >/dev/null 2>&1 || true
  fi
  exit 0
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

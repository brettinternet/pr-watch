#!/usr/bin/env bash
set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd)
cd "$root"
export GC_CITY="$root"
export GC_CITY_PATH="$root"

# Revoke authorization first so discovery and the publish helper fail closed
# even if process shutdown takes time.
./scripts/watcher-control.sh emergency set
./scripts/watcher-control.sh revoke all

gc suspend --json >/dev/null
gc stop --force --json >/dev/null

status_file=$(mktemp)
sessions_file=$(mktemp)
trap 'trash "$status_file" "$sessions_file" >/dev/null 2>&1 || true' EXIT
gc status --json >"$status_file"
gc session list --json >"$sessions_file"

python3 - "$status_file" "$sessions_file" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as stream:
    status = json.load(stream)
with open(sys.argv[2], encoding="utf-8") as stream:
    sessions = json.load(stream)

problems = []
if status.get("ok") is not True:
    problems.append("status probe failed")
if status.get("suspended") is not True:
    problems.append("city is not suspended")
if status.get("running") is not False:
    problems.append("city is still running")
if status.get("controller", {}).get("running") is not False:
    problems.append("controller is still running")
if status.get("summary", {}).get("running_agents") != 0:
    problems.append("agents are still running")
if sessions.get("ok") is not True:
    problems.append("session probe failed")
if sessions.get("summary", {}).get("active") != 0:
    problems.append("sessions are still active")
if problems:
    print("Emergency stop verification failed: " + "; ".join(problems), file=sys.stderr)
    raise SystemExit(1)
PY

for state_dir in .pr-watch/review-requests .pr-watch/owned-prs; do
  lock="$state_dir/watch.lock"
  if [[ -L $lock ]]; then
    owner=$(readlink "$lock")
    if [[ $owner =~ ^[1-9][0-9]*$ ]] && kill -0 "$owner" 2>/dev/null; then
      printf 'Emergency stop verification failed: live watcher lock %s (PID %s).\n' "$lock" "$owner" >&2
      exit 1
    fi
  fi
done

printf '%s\n' 'Emergency stop verified: city suspended, controller stopped, zero active agents or sessions.'

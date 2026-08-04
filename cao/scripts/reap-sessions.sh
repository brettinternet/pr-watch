#!/usr/bin/env bash
set -euo pipefail

script_dir=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
cao_root=$(CDPATH= cd -- "$script_dir/.." && pwd)
export CAO_HOME_DIR=${CAO_HOME_DIR:-$cao_root/.cao}
export CAO_API_PORT=${CAO_SERVER_PORT:-${CAO_API_PORT:-9889}}

sessions_json=$(cao session list --json)
python3 - "$sessions_json" <<'PY'
from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import Any

try:
    payload: Any = json.loads(sys.argv[1])
except (IndexError, json.JSONDecodeError) as error:
    print(f"Unable to parse CAO session list JSON: {error}", file=sys.stderr)
    raise SystemExit(1)

if isinstance(payload, list):
    sessions = payload
elif isinstance(payload, dict) and isinstance(payload.get("sessions"), list):
    sessions = payload["sessions"]
else:
    print("Unexpected CAO session list JSON shape; expected a session list.", file=sys.stderr)
    raise SystemExit(1)

profiles = {"pr-watch-reviewer", "pr-watch-babysitter"}
reaped = 0
for session in sessions:
    if not isinstance(session, dict):
        continue
    # CAO 2.4.1 emits rows as {session, conductor, terminal_count}; the
    # conductor carries agent_profile and status.
    conductor = session.get("conductor")
    if not isinstance(conductor, dict):
        conductor = {}
    name = session.get("session") or session.get("name") or session.get("session_name")
    profile = conductor.get("agent_profile") or session.get("profile") or session.get("agent_profile")
    status = conductor.get("status") or session.get("status")
    if profile not in profiles or str(status).upper() != "COMPLETED":
        continue
    if not isinstance(name, str) or not name:
        print("Completed CAO session has no name; leaving it untouched.", file=sys.stderr)
        continue
    result = subprocess.run(
        ["cao", "shutdown", "--session", name],
        env=os.environ.copy(),
        check=False,
        text=True,
    )
    if result.returncode:
        print(f"Failed to shut down completed CAO session {name}.", file=sys.stderr)
        raise SystemExit(result.returncode)
    print(f"Reaped completed CAO session: {name}")
    reaped += 1

if not reaped:
    print("No completed PR Watch CAO sessions.")
PY

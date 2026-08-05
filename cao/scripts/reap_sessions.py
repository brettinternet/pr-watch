#!/usr/bin/env python3
"""Reap finished, failed, blocked, stalled, and orphaned PR Watch CAO sessions.

The CLI's ``cao session list --json`` omits every timestamp, so it can only ever
observe ``COMPLETED``. This polls CAO's HTTP API instead, which exposes the live
terminal status plus ``last_active``, and adds the one signal CAO does not keep:
whether the agent's output buffer is still changing.

CAO derives status from provider-specific pattern matching over a rolling PTY
buffer, not process liveness. So a quiet ``PROCESSING`` terminal is genuinely
ambiguous -- thinking or hung. Hashing the output buffer across polls resolves
it: a hash that has not moved past the stall threshold is not working.

Terminal disposition:

==========================  ===========================================
``COMPLETED``               finished cleanly; shut the session down
``ERROR``                   provider reported failure; record and reap
``WAITING_USER_ANSWER``     blocked on a prompt; report, never reap
``PROCESSING``/``IDLE``     reap only once the output hash goes stale
orphaned                    DB record with no live tmux session
==========================  ===========================================

Stall evidence lives beside the watcher's other durable state so a stalled
terminal survives across polls; the reaper itself is stateless between runs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterator, Mapping
from urllib import error, parse, request

from cao_env import cao_root, control_dir
from session_failures import load as load_failure
from session_failures import prune as prune_failures
from session_failures import remove as remove_failure

PROFILES = frozenset({"pr-watch-reviewer", "pr-watch-babysitter"})
DEFAULT_STALL_SECONDS = 1800
REAPABLE = frozenset({"completed", "error"})
TIMEOUT = 10.0


def api_base() -> str:
    port = os.environ.get("CAO_SERVER_PORT") or os.environ.get("CAO_API_PORT") or "9889"
    return f"http://localhost:{port}"


def api_get(path: str) -> Any:
    url = f"{api_base()}{path}"
    try:
        with request.urlopen(url, timeout=TIMEOUT) as response:
            return json.loads(response.read().decode("utf-8"))
    except error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise
    except (error.URLError, TimeoutError) as exc:
        raise RuntimeError(f"CAO server unreachable at {api_base()}: {exc}") from exc


def api_delete(path: str) -> bool:
    url = f"{api_base()}{path}"
    req = request.Request(url, method="DELETE")
    try:
        with request.urlopen(req, timeout=TIMEOUT) as response:
            return 200 <= response.status < 300
    except error.HTTPError:
        return False
    except (error.URLError, TimeoutError):
        return False


def live_tmux_sessions() -> set[str]:
    """Return tmux session names, or an empty set when tmux is unavailable.

    An empty set is indistinguishable from "tmux is not running", so orphan
    detection is skipped rather than reaping every session on a tmux failure.
    """
    try:
        result = subprocess.run(
            ["tmux", "list-sessions", "-F", "#{session_name}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            check=False,
        )
    except OSError:
        return set()
    if result.returncode:
        return set()
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


def stall_path() -> Path:
    return control_dir() / "session-activity.json"


def load_stalls() -> dict[str, dict[str, Any]]:
    try:
        payload = json.loads(stall_path().read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}
    return payload if isinstance(payload, dict) else {}


def save_stalls(state: Mapping[str, dict[str, Any]]) -> None:
    path = stall_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    temporary.replace(path)


def output_digest(terminal_id: str) -> str | None:
    query = parse.urlencode({"mode": "full"})
    payload = api_get(f"/terminals/{terminal_id}/output?{query}")
    if not isinstance(payload, dict):
        return None
    output = payload.get("output")
    if not isinstance(output, str):
        return None
    return hashlib.sha256(output.encode("utf-8", "replace")).hexdigest()


def pr_watch_terminals() -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield ``(session_name, terminal)`` for PR Watch terminals only."""
    sessions = api_get("/sessions")
    if not isinstance(sessions, list):
        raise RuntimeError("Unexpected /sessions payload; expected a list")
    for session in sessions:
        if not isinstance(session, dict):
            continue
        name = session.get("name") or session.get("id")
        if not isinstance(name, str) or not name:
            continue
        listed = api_get(f"/sessions/{parse.quote(name, safe='')}/terminals")
        if not isinstance(listed, list):
            continue
        for entry in listed:
            if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
                continue
            terminal = api_get(f"/terminals/{entry['id']}")
            if not isinstance(terminal, dict):
                continue
            if terminal.get("agent_profile") in PROFILES:
                yield name, terminal


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--stall-seconds",
        type=int,
        default=int(os.environ.get("PR_WATCH_HEARTBEAT_STALE_AFTER") or DEFAULT_STALL_SECONDS),
        help="Unchanged-output age before a session counts as stalled.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Report only; reap nothing.")
    parsed = parser.parse_args(argv)
    if parsed.stall_seconds <= 0:
        print("--stall-seconds must be positive.", file=sys.stderr)
        return 2

    try:
        observed = list(pr_watch_terminals())
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    tmux_sessions = live_tmux_sessions()
    stalls = load_stalls()
    now = time.time()
    seen: set[str] = set()
    reaped = blocked = stalled = orphaned = 0

    for session_name, terminal in observed:
        terminal_id = str(terminal["id"])
        seen.add(terminal_id)
        failure = load_failure(terminal_id)
        status = "error" if failure else str(terminal.get("status") or "unknown").lower()
        suffix = f": {failure['detail']}" if failure else ""
        label = f"{session_name}/{terminal_id} ({status}{suffix})"

        if tmux_sessions and session_name not in tmux_sessions:
            orphaned += 1
            print(f"orphaned: {label} has no tmux session")
            if not parsed.dry_run and api_delete(f"/sessions/{parse.quote(session_name, safe='')}"):
                stalls.pop(terminal_id, None)
                remove_failure(terminal_id)
            continue

        if status == "waiting_user_answer":
            blocked += 1
            print(f"blocked: {label} awaits a human answer; not reaping")
            stalls.pop(terminal_id, None)
            continue

        if status in REAPABLE:
            print(f"reaping: {label}")
            if not parsed.dry_run:
                if api_delete(f"/sessions/{parse.quote(session_name, safe='')}"):
                    reaped += 1
                    stalls.pop(terminal_id, None)
                    remove_failure(terminal_id)
                else:
                    print(f"failed to shut down {label}", file=sys.stderr)
            else:
                reaped += 1
            continue

        digest = output_digest(terminal_id)
        if digest is None:
            stalls.pop(terminal_id, None)
            continue
        record = stalls.get(terminal_id)
        if not isinstance(record, dict) or record.get("digest") != digest:
            stalls[terminal_id] = {"digest": digest, "since": now}
            continue
        since = record.get("since")
        if not isinstance(since, (int, float)):
            stalls[terminal_id] = {"digest": digest, "since": now}
            continue
        idle_for = now - float(since)
        if idle_for < parsed.stall_seconds:
            continue
        stalled += 1
        print(f"stalled: {label} unchanged for {int(idle_for)}s; reaping")
        if not parsed.dry_run:
            if api_delete(f"/sessions/{parse.quote(session_name, safe='')}"):
                stalls.pop(terminal_id, None)
            else:
                print(f"failed to shut down stalled {label}", file=sys.stderr)

    for terminal_id in set(stalls) - seen:
        stalls.pop(terminal_id, None)
    if not parsed.dry_run:
        prune_failures(seen)
    if not parsed.dry_run:
        save_stalls(stalls)

    if not observed:
        print("No PR Watch CAO terminals.")
    else:
        print(
            f"Examined {len(observed)} terminal(s): "
            f"{reaped} reaped, {stalled} stalled, {blocked} blocked, {orphaned} orphaned."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

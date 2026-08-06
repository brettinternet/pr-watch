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
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterator, Mapping
from urllib import error, parse, request

from cao_env import cao_root, control_dir, default_state_dir, work_directory_name
import git_mirror
from session_failures import load as load_failure
from session_failures import prune as prune_failures
from session_failures import remove as remove_failure
from review_safety import SafetyError, canonicalize_pr_url

PROFILES = frozenset({"pr-watch-reviewer", "pr-watch-babysitter"})
DEFAULT_STALL_SECONDS = 1800
REAPABLE = frozenset({"completed", "error"})
TIMEOUT = 10.0
EVICTION_GRACE_SECONDS = 86400


def api_base() -> str:
    port = os.environ.get("CAO_SERVER_PORT") or os.environ.get("CAO_API_PORT") or "9889"
    return f"http://localhost:{port}"


def pending_approval_sessions() -> set[str]:
    path = control_dir() / "review-authorizations.json"
    try:
        authorizations = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return set()
    if not isinstance(authorizations, dict):
        return set()
    return {
        str(record["session_name"])
        for record in authorizations.values()
        if isinstance(record, dict)
        and not record.get("consumed")
        and record.get("post_mode") == "approval"
        and record.get("review_digest")
        and isinstance(record.get("session_name"), str)
        and record["session_name"]
    }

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
    """Return tmux session names only when CAO uses the tmux backend.

    Herdr does not create tmux sessions. Returning an empty set follows the
    existing fail-safe behavior for an unavailable tmux server and prevents a
    Herdr-backed reviewer from being misclassified as orphaned.
    """
    if os.environ.get("PR_WATCH_TERMINAL_BACKEND", "herdr") != "tmux":
        return set()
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


def permission_alert_path() -> Path:
    return control_dir() / "permission-alerts.json"


def load_permission_alerts() -> dict[str, dict[str, Any]]:
    try:
        payload = json.loads(permission_alert_path().read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}
    return payload if isinstance(payload, dict) else {}


def save_permission_alerts(state: Mapping[str, dict[str, Any]]) -> None:
    path = permission_alert_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    temporary.replace(path)


def notify_permission_request_once(terminal_id: str, session_name: str, record: Mapping[str, Any]) -> str:
    """Send at most one notification for a blocked terminal transition."""
    path = permission_alert_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            alerts = load_permission_alerts()
            if terminal_id in alerts:
                return "already"
            notification = notify_permission_request(record)
            if notification:
                alerts[terminal_id] = {"session_name": session_name}
                save_permission_alerts(alerts)
                return "notified"
            return "unconfigured" if notification is None else "failed"
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def clear_permission_alert(terminal_id: str) -> None:
    path = permission_alert_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            alerts = load_permission_alerts()
            if terminal_id in alerts:
                alerts.pop(terminal_id)
                save_permission_alerts(alerts)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def prune_permission_alerts(active_terminal_ids: set[str]) -> None:
    path = permission_alert_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            alerts = load_permission_alerts()
            pruned = {terminal_id: record for terminal_id, record in alerts.items() if terminal_id in active_terminal_ids}
            if pruned != alerts:
                save_permission_alerts(pruned)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def dispatch_record(session_name: str) -> dict[str, Any] | None:
    """Return the newest durable dispatch record for a CAO session."""
    paths = [control_dir() / "session-dispatches.jsonl"]
    paths.extend(default_state_dir(kind) / "dispatches.jsonl" for kind in ("review-requests", "owned-prs"))
    for path in paths:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (FileNotFoundError, OSError):
            continue
        for line in reversed(lines):
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict) and record.get("session_name") == session_name:
                return record
    return None

def missing_review_delivery(
    session_name: str, terminal: Mapping[str, Any]
) -> tuple[dict[str, Any], Path] | None:
    """Return a reviewer dispatch whose checkout did not produce REVIEW.json."""
    if terminal.get("agent_profile") != "pr-watch-reviewer":
        return None
    record = dispatch_record(session_name)
    if not isinstance(record, dict):
        return None
    pr_url = record.get("pr_url")
    head_oid = record.get("head_oid")
    policy_hash = record.get("policy_hash")
    state_dir = record.get("state_dir")
    if (
        not isinstance(pr_url, str)
        or not pr_url
        or not isinstance(head_oid, str)
        or not head_oid
        or not isinstance(policy_hash, str)
        or not policy_hash
        or not isinstance(state_dir, str)
        or not state_dir
    ):
        return None
    if record.get("session_name") != session_name:
        return None
    try:
        canonical_pr_url = canonicalize_pr_url(pr_url)
    except SafetyError:
        return None
    review_file = git_mirror.checkouts_root() / work_directory_name(canonical_pr_url, head_oid) / "REVIEW.json"
    if review_file.is_file():
        return None
    return record, review_file


def append_delivery_failure(record: Mapping[str, Any], error_message: str) -> bool:
    """Append one delivery-failed event unless this lifecycle already failed."""
    state_dir = record.get("state_dir")
    pr_url = record.get("pr_url")
    head_oid = record.get("head_oid")
    policy_hash = record.get("policy_hash")
    session_name = record.get("session_name")
    if (
        not isinstance(state_dir, str)
        or not state_dir
        or not isinstance(pr_url, str)
        or not pr_url
        or not isinstance(head_oid, str)
        or not head_oid
        or not isinstance(policy_hash, str)
        or not policy_hash
        or not isinstance(session_name, str)
        or not session_name
        or not isinstance(error_message, str)
        or not error_message
    ):
        return False
    path = Path(state_dir).expanduser() / "events.jsonl"
    lock_path = path.with_suffix(path.suffix + ".lock")
    event_record = {
        "event": "delivery-failed",
        "pr_url": pr_url,
        "head_oid": head_oid,
        "policy_hash": policy_hash,
        "session_name": session_name,
        "error": error_message,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                latest_event: str | None = None
                if path.exists():
                    for line in path.read_text(encoding="utf-8").splitlines():
                        try:
                            existing = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(existing, dict):
                            continue
                        if (
                            existing.get("pr_url") != pr_url
                            or existing.get("head_oid") != head_oid
                            or existing.get("policy_hash") != policy_hash
                            or existing.get("session_name") != session_name
                        ):
                            continue
                        event = existing.get("event")
                        if isinstance(event, str) and event in {"delivery-failed", "dispatched"}:
                            latest_event = event
                if latest_event == "delivery-failed":
                    return False
                with path.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(event_record, separators=(",", ":")))
                    stream.write("\n")
                return True
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
    except (OSError, UnicodeError) as exc:
        print(f"failed to record delivery failure for {session_name}: {exc}", file=sys.stderr)
        return False


def notify_delivery_failure(record: Mapping[str, Any]) -> bool | None:
    """Notify configured targets that a reviewer session delivered no review."""
    pr_url = record.get("pr_url")
    head_oid = record.get("head_oid")
    state_dir = record.get("state_dir")
    if not all(isinstance(value, str) and value for value in (pr_url, head_oid, state_dir)):
        return False
    command = [
        str(cao_root() / "scripts" / "notify.sh"),
        "--event",
        "delivery-failed",
        "--pr",
        pr_url,
        "--head-oid",
        head_oid,
        "--state-dir",
        state_dir,
        "--require-method",
    ]
    methods = record.get("notification_methods")
    if isinstance(methods, str) and methods:
        command.extend(["--methods", methods])
    hook = record.get("notification_hook")
    if isinstance(hook, str) and hook:
        command.extend(["--hook", hook])
    dashboard_url = record.get("dashboard_url")
    if isinstance(dashboard_url, str) and dashboard_url:
        command.extend(["--dashboard-url", dashboard_url])
    session_name = record.get("session_name")
    if isinstance(session_name, str) and session_name:
        command.extend(["--session-name", session_name])
    try:
        result = subprocess.run(command, check=False)
    except OSError:
        return False
    if result.returncode == 3:
        return None
    return result.returncode == 0



def live_checkout_names(observed: list[tuple[str, dict[str, Any]]]) -> set[str]:
    """Map live CAO sessions to their per-dispatch checkout basenames."""
    live: set[str] = set()
    for session_name, _terminal in observed:
        for prefix in ("cao-review-", "cao-babysit-", "review-", "babysit-"):
            if session_name.startswith(prefix):
                live.add(session_name.removeprefix(prefix))
                break
        record = dispatch_record(session_name)
        if not isinstance(record, dict):
            continue
        pr_url = record.get("pr_url")
        if not isinstance(pr_url, str):
            continue
        try:
            canonical = canonicalize_pr_url(pr_url)
        except SafetyError:
            continue
        live.add(work_directory_name(canonical, str(record.get("head_oid", ""))))
    return live


def live_pr_urls() -> set[str]:
    """Return canonical PR URLs that still have a live PR Watch terminal."""
    live: set[str] = set()
    for session_name, _terminal in pr_watch_terminals():
        record = dispatch_record(session_name)
        pr_url = record.get("pr_url") if isinstance(record, dict) else None
        if not isinstance(pr_url, str):
            continue
        try:
            live.add(canonicalize_pr_url(pr_url))
        except SafetyError:
            continue
    return live


def evict_checkouts(live: set[str], *, grace_seconds: int, dry_run: bool) -> int:
    """Evict idle, unclaimed reviewer worktrees without touching shared mirrors."""
    try:
        checkouts = tuple(git_mirror.checkouts_root().iterdir())
    except OSError:
        return 0
    now = time.time()
    evicted = 0
    for checkout in checkouts:
        if not checkout.is_dir() or checkout.name in live:
            continue
        if (checkout / git_mirror.PIN_MARKER_NAME).exists():
            continue
        try:
            idle_for = now - checkout.stat().st_mtime
        except OSError:
            continue
        if idle_for <= grace_seconds:
            continue
        if dry_run:
            print(f"would evict: {checkout.name} (idle {int(idle_for)}s)")
            evicted += 1
            continue
        shutil.rmtree(checkout, ignore_errors=True)
        if checkout.exists():
            continue
        print(f"evicted: {checkout.name} (idle {int(idle_for)}s)")
        evicted += 1
    if evicted and not dry_run:
        git_mirror.prune_all_mirrors()
    return evicted


def notify_permission_request(record: Mapping[str, Any]) -> bool | None:
    """Notify configured targets that a session needs an interactive answer."""
    pr_url = record.get("pr_url")
    if not isinstance(pr_url, str) or not pr_url:
        return False
    command = [
        str(cao_root() / "scripts" / "notify.sh"),
        "--event",
        "permission-required",
        "--pr",
        pr_url,
        "--head-oid",
        str(record.get("head_oid", "")),
        "--state-dir",
        str(record.get("state_dir") or default_state_dir("review-requests")),
        "--require-method",
    ]
    methods = record.get("notification_methods")
    if isinstance(methods, str) and methods:
        command.extend(["--methods", methods])
    hook = record.get("notification_hook")
    if isinstance(hook, str) and hook:
        command.extend(["--hook", hook])
    dashboard_url = record.get("dashboard_url")
    if isinstance(dashboard_url, str) and dashboard_url:
        command.extend(["--dashboard-url", dashboard_url])
    session_name = record.get("session_name")
    if isinstance(session_name, str) and session_name:
        command.extend(["--session-name", session_name])
    try:
        result = subprocess.run(command, check=False)
    except OSError:
        return False
    if result.returncode == 3:
        return None
    return result.returncode == 0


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
        default=int(os.environ.get("PR_WATCH_SESSION_STALL_SECONDS") or DEFAULT_STALL_SECONDS),
        help="Unchanged-output age before a session counts as stalled.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Report only; reap nothing.")
    parser.add_argument(
        "--evict-grace-seconds",
        type=int,
        default=int(os.environ.get("PR_WATCH_WORK_GRACE_SECONDS") or EVICTION_GRACE_SECONDS),
        help="Age before an unused reviewer checkout is evicted.",
    )
    parsed = parser.parse_args(argv)
    if parsed.stall_seconds <= 0:
        print("--stall-seconds must be positive.", file=sys.stderr)
        return 2
    if parsed.evict_grace_seconds <= 0:
        print("--evict-grace-seconds must be positive.", file=sys.stderr)
        return 2

    try:
        observed = list(pr_watch_terminals())
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    tmux_sessions = live_tmux_sessions()
    pending_sessions = pending_approval_sessions()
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
        if status != "waiting_user_answer" and not parsed.dry_run:
            clear_permission_alert(terminal_id)


        if tmux_sessions and session_name not in tmux_sessions:
            orphaned += 1
            print(f"orphaned: {label} has no tmux session")
            if not parsed.dry_run and api_delete(f"/sessions/{parse.quote(session_name, safe='')}"):
                stalls.pop(terminal_id, None)
                remove_failure(terminal_id)
            continue
        if session_name in pending_sessions and status != "error":
            blocked += 1
            print(f"pending approval: {label}; preserving interactive session")
            stalls.pop(terminal_id, None)
            continue


        if status == "waiting_user_answer":
            blocked += 1
            print(f"blocked: {label} awaits a human answer; not reaping")
            if not parsed.dry_run:
                record = dispatch_record(session_name)
                if record is not None:
                    outcome = notify_permission_request_once(terminal_id, session_name, record)
                    if outcome == "notified":
                        print(f"notified: {label} requires permission")
                    elif outcome == "failed":
                        print(f"failed to notify: {label} requires permission", file=sys.stderr)
            stalls.pop(terminal_id, None)
            continue

        if status in REAPABLE:
            delivery = None
            if status == "completed" and not parsed.dry_run:
                delivery = missing_review_delivery(session_name, terminal)
            print(f"reaping: {label}")
            if not parsed.dry_run:
                if api_delete(f"/sessions/{parse.quote(session_name, safe='')}"):
                    reaped += 1
                    stalls.pop(terminal_id, None)
                    remove_failure(terminal_id)
                    if delivery is not None:
                        record, review_file = delivery
                        error_message = (
                            "Completed reviewer session did not produce the expected "
                            f"checkout-level REVIEW.json at {review_file}"
                        )
                        if append_delivery_failure(record, error_message):
                            notification = notify_delivery_failure(record)
                            if notification is False:
                                print(f"failed to notify delivery failure: {label}", file=sys.stderr)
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
        save_stalls(stalls)
        prune_permission_alerts(seen)
    evicted = evict_checkouts(live_checkout_names(observed), grace_seconds=parsed.evict_grace_seconds, dry_run=parsed.dry_run)

    if not observed:
        print(f"No PR Watch CAO terminals; {evicted} evicted.")
    else:
        print(
            f"Examined {len(observed)} terminal(s): "
            f"{reaped} reaped, {stalled} stalled, {blocked} blocked, {orphaned} orphaned, {evicted} evicted."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

#!/usr/bin/env python3
"""Close review workflow steps after a safely published GitHub review.

Reviewer agents perform the fast-path notification and bead closure. This city
order is the durable recovery path when that agent exits after publication.
It never publishes a review and closes only the generated ``review`` step.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping

from review_safety import canonicalize_pr_url, control_dir, emergency_active


USAGE = "Usage: gascity/scripts/reconcile-review-completions.sh"
REVIEW_STEP_REF = "pr-review.review"
REVIEW_STATES = {"APPROVED", "COMMENTED"}


def state_dir(env: Mapping[str, str] | None = None) -> Path:
    values = os.environ if env is None else env
    return Path(values.get("PR_WATCH_STATE_DIR") or Path(values.get("GC_CITY") or os.getcwd()) / ".pr-watch/review-requests")


def json_lines(path: Path) -> list[dict[str, Any]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    records: list[dict[str, Any]] = []
    for line in lines:
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            records.append(value)
    return records


def dispatches(directory: Path) -> list[dict[str, Any]]:
    return [record for record in json_lines(directory / "dispatches.jsonl") if record.get("event") == "dispatched"]


def reviewed_event_exists(directory: Path, pr_url: str, head_oid: str) -> bool:
    return any(
        record.get("event") == "reviewed"
        and record.get("pr_url") == pr_url
        and record.get("head_oid") == head_oid
        and record.get("notification") == "succeeded"
        for record in json_lines(directory / "events.jsonl")
    )


def matching_authorization(record: Mapping[str, Any], env: Mapping[str, str]) -> bool:
    digest = record.get("authorization_digest")
    pr_url = record.get("pr_url")
    head_oid = record.get("head_oid")
    reviewer = record.get("direct_reviewer")
    if not isinstance(digest, str) or not digest:
        return False
    if not isinstance(pr_url, str) or not pr_url:
        return False
    if not isinstance(head_oid, str) or not head_oid:
        return False
    if not isinstance(reviewer, str) or not reviewer:
        return False
    try:
        authorizations = json.loads((control_dir(env) / "review-authorizations.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(authorizations, dict):
        return False
    for token, authorization in authorizations.items():
        if not isinstance(token, str) or not isinstance(authorization, dict):
            continue
        if hashlib.sha256(token.encode()).hexdigest() != digest:
            continue
        return (
            authorization.get("consumed") is True
            and not authorization.get("terminal_reason")
            and authorization.get("pr_url") == pr_url
            and authorization.get("head_oid") == head_oid
            and str(authorization.get("direct_reviewer", "")).lower() == reviewer.lower()
        )
    return False


def published_review_exists(record: Mapping[str, Any]) -> bool:
    pr_url = record.get("pr_url")
    head_oid = record.get("head_oid")
    reviewer = record.get("direct_reviewer")
    if not isinstance(pr_url, str) or not pr_url:
        return False
    if not isinstance(head_oid, str) or not head_oid:
        return False
    if not isinstance(reviewer, str) or not reviewer:
        return False
    result = subprocess.run(
        ["gh", "pr", "view", pr_url, "--json", "reviews"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode:
        return False
    try:
        view = json.loads(result.stdout)
    except json.JSONDecodeError:
        return False
    reviews = view.get("reviews") if isinstance(view, dict) else None
    if not isinstance(reviews, list):
        return False
    for review in reviews:
        if not isinstance(review, dict):
            continue
        author = review.get("author")
        commit = review.get("commit")
        state = review.get("state")
        login = author.get("login") if isinstance(author, dict) else None
        oid = commit.get("oid") if isinstance(commit, dict) else None
        if (
            isinstance(login, str)
            and isinstance(oid, str)
            and isinstance(state, str)
            and login.lower() == reviewer.lower()
            and oid == head_oid
            and state.upper() in REVIEW_STATES
        ):
            return True
    return False


def review_step(root_bead_id: str) -> tuple[str, str] | None:
    result = subprocess.run(
        ["gc", "bd", "list", "--all", "--metadata-field", f"gc.root_bead_id={root_bead_id}", "--json"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode:
        return None
    try:
        children = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(children, list):
        return None
    matches = [
        child
        for child in children
        if isinstance(child, dict)
        and isinstance(child.get("id"), str)
        and isinstance(child.get("status"), str)
        and isinstance(child.get("metadata"), dict)
        and child["metadata"].get("gc.step_ref") == REVIEW_STEP_REF
    ]
    if len(matches) != 1:
        return None
    return str(matches[0]["id"]), str(matches[0]["status"])


def run(command: list[str]) -> bool:
    try:
        return subprocess.run(command, check=False).returncode == 0
    except OSError:
        return False


def reconcile_record(record: Mapping[str, Any], env: Mapping[str, str]) -> bool:
    try:
        pr_url = canonicalize_pr_url(str(record.get("pr_url", "")))
    except Exception:
        return False
    head_oid = record.get("head_oid")
    root_bead_id = record.get("workflow_id") or record.get("bead_id")
    directory = record.get("state_dir")
    hook = record.get("notification_hook")
    if not isinstance(head_oid, str) or not head_oid or not isinstance(root_bead_id, str) or not root_bead_id:
        return False
    if not isinstance(directory, str) or not directory:
        return False
    if not isinstance(hook, str):
        return False
    candidate = dict(record)
    candidate["pr_url"] = pr_url
    if not matching_authorization(candidate, env) or not published_review_exists(candidate):
        return False
    step = review_step(root_bead_id)
    if step is None:
        return False
    bead_id, status = step
    if status == "closed":
        return True
    event_dir = Path(directory)
    if not reviewed_event_exists(event_dir, pr_url, head_oid):
        command = [
            str(Path(env.get("GC_CITY") or os.getcwd()) / "scripts" / "notify.sh"),
            "--event",
            "reviewed",
            "--pr",
            pr_url,
            "--head-oid",
            head_oid,
            "--state-dir",
            directory,
        ]
        if hook:
            command.extend(["--hook", hook])
        if not run(command):
            return False
    return run(["gc", "bd", "update", bead_id, "--set-metadata", "gc.work_outcome=shipped"]) and run(
        ["gc", "bd", "close", bead_id, "--reason", "Review published"]
    )


def main(argv: list[str]) -> int:
    if argv:
        print(USAGE, file=sys.stderr)
        return 2
    environment = dict(os.environ)
    if emergency_active(environment):
        print("Emergency stop is active", file=sys.stderr)
        return 77
    for record in dispatches(state_dir(environment)):
        reconcile_record(record, environment)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

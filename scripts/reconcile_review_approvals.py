#!/usr/bin/env python3
"""Publish approvals whose reviewer session was retired before the human replied.

A mail-mode review parks its reviewer session while a human decides. Reviewer
agents are singletons (``max_active_sessions = 1``), so the reconciler drains
that session once demand reaches zero, and the human's reply bead stays
addressed to the retired session's ephemeral ID. No live session then owns the
reply, so the approval strands.

This reconciler is deliberately session-independent: it enumerates outstanding
mail gates from ``review-authorizations.json`` and resolves each one through its
mail *thread*, which stays addressable after every owning session is gone.
Publication is delegated to ``publish_review`` so the head-SHA, direct-reviewer,
immutable-digest, exact-approval, and single-use safeguards all still apply.
"""

from __future__ import annotations

import json
import sys
from typing import Any, Mapping

from review_safety import (
    SAFETY_EXIT_CODE,
    SafetyError,
    control_dir,
    emergency_active,
    publication_environment,
)

import publish_review


USAGE = "Usage: scripts/reconcile-review-approvals.sh [--dry-run]"


def outstanding_gates(env: Mapping[str, str] | None = None) -> list[tuple[str, dict[str, Any]]]:
    """Return unconsumed mail gates that already own a publishable draft."""
    path = control_dir(env) / "review-authorizations.json"
    try:
        authorizations = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return []
    if not isinstance(authorizations, dict):
        return []
    gates: list[tuple[str, dict[str, Any]]] = []
    for token, record in authorizations.items():
        if not isinstance(record, dict) or record.get("post_mode") != "mail":
            continue
        if record.get("consumed"):
            continue
        # A gate awaiting its first draft has no approval to reconcile yet.
        if not record.get("thread_id") or not record.get("action"):
            continue
        gates.append((str(token), record))
    return gates


def reconcile(token: str, record: Mapping[str, Any]) -> bool:
    """Attempt one gate. Returns True when a review was posted."""
    argv = [
        "--authorization",
        token,
        "--pr",
        str(record.get("pr_url", "")),
        "--head-oid",
        str(record.get("head_oid", "")),
        f"--direct-reviewer={record.get('direct_reviewer', '')}",
        "--",
        str(record.get("action", "")),
        "--body",
        str(record.get("body", "")),
    ]
    return publish_review.main(argv) == 0


def main(argv: list[str]) -> int:
    dry_run = False
    for option in argv:
        if option == "--dry-run":
            dry_run = True
            continue
        print(USAGE, file=sys.stderr)
        return 2

    environment = publication_environment()
    try:
        if emergency_active(environment):
            raise SafetyError("Emergency stop is active")
    except SafetyError as exc:
        print(str(exc), file=sys.stderr)
        return SAFETY_EXIT_CODE

    posted = 0
    for token, record in outstanding_gates(environment):
        pr_url = str(record.get("pr_url", ""))
        if dry_run:
            print(f"outstanding approval gate for {pr_url}")
            continue
        # A gate that is still awaiting approval is the normal case, not an
        # error, so one unapproved draft never fails the sweep. A declined or
        # head-stale gate is terminated by the publish helper, which drops it
        # from later sweeps.
        if reconcile(token, record):
            posted += 1
            print(f"published reconciled review for {pr_url}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

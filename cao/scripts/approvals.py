#!/usr/bin/env python3
"""List, inspect, approve, or decline local CAO review approval drafts."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from cao_env import cao_root, default_state_dir, resolve_notification_hook, resolve_notification_methods
from publish_review import _head_and_state, post_review
from request_review_approval import _render_review
from review_safety import (
    SAFETY_EXIT_CODE,
    SafetyError,
    authorization_inline_comments,
    activate_gate_authorization,
    canonical_review,
    canonicalize_pr_url,
    direct_reviewer_requested,
    publication_environment,
    requested_reviewers_endpoint,
    restore_authorization_after_rejected_publication,
    review_digest,
    safety_lock,
    terminate_gate,
)


def _state_dir(environment: dict[str, str]) -> Path:
    configured = environment.get("PR_WATCH_STATE_DIR", "").strip()
    return Path(configured).expanduser() if configured else default_state_dir("review-requests")


def _load_authorizations(environment: dict[str, str]) -> dict[str, dict]:
    try:
        with safety_lock(environment) as directory:
            value = json.loads((directory / "review-authorizations.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return {}
    if not isinstance(value, dict):
        return {}
    return {str(token): record for token, record in value.items() if isinstance(record, dict)}


def _pending(environment: dict[str, str], canonical: str | None = None) -> list[tuple[str, dict]]:
    records: list[tuple[str, dict]] = []
    for token, record in _load_authorizations(environment).items():
        if record.get("consumed") or record.get("post_mode") != "approval" or not record.get("review_digest"):
            continue
        if not isinstance(record.get("review"), dict):
            continue
        try:
            record_canonical = canonicalize_pr_url(str(record.get("pr_url", "")))
        except SafetyError:
            continue
        if canonical is not None and record_canonical != canonical:
            continue
        records.append((token, record))
    return records


def _single_pending(environment: dict[str, str], canonical: str) -> tuple[str, dict]:
    found = _pending(environment, canonical)
    if not found:
        raise SafetyError("no pending draft")
    if len(found) > 1:
        raise SafetyError("multiple gates, resolve manually")
    return found[0]


def _notify(
    environment: dict[str, str],
    *,
    event: str,
    canonical: str,
    head_oid: str,
    methods: str = "",
    hook: str = "",
) -> None:
    command = [
        str(cao_root() / "scripts" / "notify.sh"),
        "--event",
        event,
        "--pr",
        canonical,
        "--head-oid",
        head_oid,
        "--state-dir",
        str(_state_dir(environment)),
    ]
    explicit_hook = "" if hook.strip() == "none" else hook
    try:
        selected_hook = resolve_notification_hook(explicit_hook, env=environment, root=cao_root())
        notification_environment = {**environment, "PR_WATCH_HOOK": selected_hook}
        selected_methods = ",".join(resolve_notification_methods(methods, env=notification_environment, root=cao_root()))
    except ValueError:
        return
    if selected_methods:
        command.extend(["--methods", selected_methods])
    if selected_hook:
        command.extend(["--hook", selected_hook])
    try:
        subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
    except OSError:
        pass


def _list(environment: dict[str, str]) -> int:
    pending = _pending(environment)
    if not pending:
        print("No pending review approvals.")
        return 0
    for index, (_, record) in enumerate(pending):
        if index:
            print()
        review = record["review"]
        comments = review.get("comments", []) if isinstance(review, dict) else []
        pr_url = canonicalize_pr_url(str(record["pr_url"]))
        print(f"PR: {pr_url}")
        print(f"Head SHA: {record.get('head_oid', '')}")
        print(f"Event: {review.get('event', '')}")
        print(f"Digest: {str(record.get('review_digest', ''))[:12]}...")
        print(f"Requested at: {record.get('requested_at', '')}")
        print(f"Draft body: {review.get('body', '')}")
        print(f"Inline comments: {len(comments)}")
        print(f"Next: task cao:review:approve -- --pr {pr_url}")
    return 0


def _show(environment: dict[str, str], canonical: str) -> int:
    _, record = _single_pending(environment, canonical)
    review = canonical_review(record["review"], inline_comments=authorization_inline_comments(record))
    print(_render_review(review, str(record["review_digest"]), canonical, str(record.get("head_oid", ""))), end="")
    return 0


def _approve(environment: dict[str, str], canonical: str) -> int:
    token, record = _single_pending(environment, canonical)
    review = canonical_review(record["review"], inline_comments=authorization_inline_comments(record))
    if str(record.get("review_digest", "")) != review_digest(review):
        raise SafetyError("pending draft digest does not match its stored review")
    current_head, state = _head_and_state(canonical)
    if state != "OPEN":
        terminate_gate(token, reason=f"pr-{state.lower()}", env=environment)
        raise SafetyError(f"The PR is {state.lower()}; approval is closed")
    if str(record.get("head_oid", "")) != current_head or review["commit_id"] != current_head:
        terminate_gate(token, reason="head-changed", env=environment)
        raise SafetyError("Approval is stale: PR head changed")
    direct_reviewer = str(record.get("direct_reviewer", ""))
    if direct_reviewer:
        probe = subprocess.run(
            ["gh", "api", requested_reviewers_endpoint(canonical)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        if probe.returncode:
            raise SafetyError(probe.stderr.strip() or "Could not read requested reviewers")
        if not direct_reviewer_requested(probe.stdout, direct_reviewer):
            terminate_gate(token, reason="direct-reviewer-removed", env=environment)
            raise SafetyError("Direct review request was removed before approval")
    fresh = activate_gate_authorization(
        token,
        canonical,
        head_oid=current_head,
        review=review,
        direct_reviewer=direct_reviewer,
        env=environment,
    )
    # Consume the short-lived publication token immediately before the POST.
    from review_safety import consume_authorization

    consume_authorization(fresh, canonical, direct_reviewer=direct_reviewer, env=environment)
    result, rejected = post_review(canonical, review)
    if rejected:
        try:
            restore_authorization_after_rejected_publication(fresh, canonical, direct_reviewer=direct_reviewer, env=environment)
        except SafetyError as exc:
            print(f"Could not restore rejected review authorization: {exc}", file=sys.stderr)
        else:
            print("GitHub rejected the review; approval remains pending.", file=sys.stderr)
    if result:
        print(f"Could not publish review (exit {result})", file=sys.stderr)
        return result
    _notify(
        environment,
        event="reviewed",
        canonical=canonical,
        head_oid=current_head,
        methods=str(record.get("notification_methods", "")),
        hook=str(record.get("notification_hook", "")),
    )
    print(f"Approved and published review for {canonical}")
    return 0


def _decline(environment: dict[str, str], canonical: str) -> int:
    token, _ = _single_pending(environment, canonical)
    terminate_gate(token, reason="declined", env=environment)
    print(f"Declined review approval for {canonical}")
    return 0


def _parse(argv: list[str]) -> tuple[str, str]:
    if not argv or argv[0] not in {"list", "show", "approve", "decline"}:
        raise SafetyError("Usage: approvals.sh list|show|approve|decline [--pr URL]")
    command = argv[0]
    if command == "list":
        if len(argv) != 1:
            raise SafetyError("list does not accept options")
        return command, ""
    if len(argv) != 3 or argv[1] != "--pr" or not argv[2]:
        raise SafetyError(f"Usage: approvals.sh {command} --pr URL")
    return command, argv[2]


def main(argv: list[str]) -> int:
    try:
        command, pr_url = _parse(argv)
        environment = publication_environment()
        if command == "list":
            return _list(environment)
        canonical = canonicalize_pr_url(pr_url)
        if command == "show":
            return _show(environment, canonical)
        if command == "approve":
            return _approve(environment, canonical)
        return _decline(environment, canonical)
    except SafetyError as exc:
        print(str(exc), file=sys.stderr)
        return SAFETY_EXIT_CODE


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

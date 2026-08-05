#!/usr/bin/env python3
"""Safely publish a head-pinned, structured GitHub pull-request review."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from review_safety import (
    SAFETY_EXIT_CODE,
    SafetyError,
    activate_gate_authorization,
    canonical_review,
    canonicalize_pr_url,
    consume_authorization,
    direct_reviewer_requested,
    read_authorization,
    requested_reviewers_endpoint,
    restore_authorization_after_rejected_publication,
    review_digest,
    stamp_session_link,
    terminate_gate,
)


USAGE = "Usage: gascity/scripts/publish-review.sh --authorization TOKEN --pr URL [--head-oid SHA] [--direct-reviewer LOGIN] [--review-file PATH]"


def parse_args(argv: list[str]) -> tuple[str, str, str, str, str]:
    token = pr_url = direct_reviewer = head_oid = review_file = ""
    values = {"--authorization": "token", "--pr": "pr_url", "--direct-reviewer": "direct_reviewer", "--head-oid": "head_oid", "--review-file": "review_file"}
    index = 0
    while index < len(argv):
        option = argv[index]
        key = values.get(option)
        if key is None or index + 1 >= len(argv):
            raise SafetyError(f"Unknown or incomplete publication option: {option}")
        value = argv[index + 1]
        if not value and key != "direct_reviewer":
            raise SafetyError(f"Missing value for {option}")
        if key == "token":
            token = value
        elif key == "pr_url":
            pr_url = value
        elif key == "direct_reviewer":
            direct_reviewer = value
        elif key == "head_oid":
            head_oid = value
        else:
            review_file = value
        index += 2
    return token, pr_url, direct_reviewer, head_oid, review_file


def _head_and_state(canonical: str) -> tuple[str, str]:
    result = subprocess.run(["gh", "pr", "view", canonical, "--json", "headRefOid,state"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
    if result.returncode or not result.stdout.strip():
        raise SafetyError(result.stderr.strip() or "Could not read current PR head")
    try: view = json.loads(result.stdout)
    except json.JSONDecodeError as exc: raise SafetyError("gh pr view returned malformed JSON") from exc
    head = view.get("headRefOid") if isinstance(view, dict) else None
    state = view.get("state") if isinstance(view, dict) else None
    if not isinstance(head, str) or not head.strip() or not isinstance(state, str) or not state.strip():
        raise SafetyError("GitHub returned a malformed PR head and state")
    return head.strip(), state.strip().upper()


def _review_from_file(path: str) -> dict:
    try: value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc: raise SafetyError(f"Review file is not readable JSON: {path}") from exc
    return canonical_review(value)


def _reviews_endpoint(canonical: str) -> str:
    path = canonical.removeprefix("https://github.com/")
    repository, number = path.split("/pull/", 1)
    return f"repos/{repository}/pulls/{number}/reviews"

def post_review(canonical: str, review: dict) -> tuple[int, bool]:
    """Post one already-canonical review and identify definite client rejections."""
    try:
        result = subprocess.run(
            ["gh", "api", "--method", "POST", _reviews_endpoint(canonical), "--input", "-"],
            input=json.dumps(review, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
    except OSError as exc:
        print(str(exc), file=sys.stderr)
        return 1, False
    if result.stdout:
        print(result.stdout, end="")
    if result.stderr:
        print(result.stderr, file=sys.stderr, end="")
    return result.returncode, bool(result.returncode and re.search(r"\bHTTP 4\d\d\b", result.stderr or ""))


def _first_human_reply(value: object, thread_id: str, initial_message_id: str) -> str | None:
    if not isinstance(value, dict) or value.get("thread_id") != thread_id or not isinstance(value.get("messages"), list): return None
    seen = False
    for message in value["messages"]:
        if not isinstance(message, dict): return None
        if message.get("id") == initial_message_id:
            seen = True
            continue
        if seen and message.get("from") == "human" and message.get("reply_to") == initial_message_id and isinstance(message.get("body"), str):
            return message["body"].strip()
    return None


def _stored_mail_review(token: str, canonical: str, record: dict, supplied_head: str, direct_reviewer: str) -> tuple[dict, str]:
    current_head, state = _head_and_state(canonical)
    if state != "OPEN":
        terminate_gate(token, reason=f"pr-{state.lower()}")
        raise SafetyError(f"The PR is {state.lower()}; publication is closed")
    review = canonical_review(record.get("review"))
    if str(record.get("head_oid", "")) != current_head or review["commit_id"] != current_head or (supplied_head and supplied_head != current_head):
        terminate_gate(token, reason="head-changed")
        raise SafetyError("Mail approval is stale: PR head changed")
    if str(record.get("review_digest", "")) != review_digest(review):
        raise SafetyError("Mail approval has no complete immutable review")
    thread_id = str(record.get("thread_id", ""))
    message_id = str(record.get("message_id", ""))
    if not thread_id or not message_id: raise SafetyError("Mail approval has no complete immutable review")
    result = subprocess.run(["gc", "mail", "thread", thread_id, "--json"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
    if result.returncode: raise SafetyError(result.stderr.strip() or "Could not read approval thread")
    try: reply = _first_human_reply(json.loads(result.stdout), thread_id, message_id)
    except json.JSONDecodeError as exc: raise SafetyError("gc mail thread returned malformed JSON") from exc
    if reply is None: raise SafetyError("No exact human approval was found in the approval thread")
    if reply.lower() != "approve":
        terminate_gate(token, reason="declined")
        raise SafetyError("The human declined this review draft; publication is closed")
    fresh = activate_gate_authorization(token, canonical, head_oid=current_head, review=review, thread_id=thread_id, direct_reviewer=direct_reviewer)
    consume_authorization(fresh, canonical, direct_reviewer=direct_reviewer)
    return review, fresh


def main(argv: list[str]) -> int:
    stamp_session_link()
    try:
        token, pr_url, direct_reviewer, supplied_head, review_file = parse_args(argv)
        if not token or not pr_url: raise SafetyError("Both --authorization and --pr are required")
        canonical = canonicalize_pr_url(pr_url)
        record = read_authorization(token)
        if direct_reviewer:
            probe = subprocess.run(["gh", "api", requested_reviewers_endpoint(canonical)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
            if probe.returncode: raise SafetyError(probe.stderr.strip() or "Could not read requested reviewers")
            if not direct_reviewer_requested(probe.stdout, direct_reviewer): raise SafetyError("Direct review request was removed before publication")
        if record.get("post_mode") == "mail":
            if review_file: raise SafetyError("Mail-approved publication uses only its stored review")
            review, publication_token = _stored_mail_review(token, canonical, record, supplied_head, direct_reviewer)
        elif record.get("post_mode") == "auto":
            if not review_file: raise SafetyError("Automatic publication requires --review-file")
            review = _review_from_file(review_file)
            current_head, state = _head_and_state(canonical)
            if state != "OPEN": raise SafetyError(f"The PR is {state.lower()}; publication is closed")
            authorized_head = str(record.get("head_oid", ""))
            if not authorized_head or authorized_head != current_head or review["commit_id"] != current_head or (supplied_head and supplied_head != current_head):
                raise SafetyError("Review is stale: authorization, draft, and GitHub head must match")
            consume_authorization(token, canonical, direct_reviewer=direct_reviewer)
            publication_token = token
        else:
            raise SafetyError("Review authorization has an unsupported post mode")
    except SafetyError as exc:
        print(str(exc), file=sys.stderr)
        return SAFETY_EXIT_CODE
    result, rejected = post_review(canonical, review)
    if rejected:
        try:
            restore_authorization_after_rejected_publication(publication_token, canonical, direct_reviewer=direct_reviewer)
        except SafetyError as exc:
            print(f"Could not restore rejected review authorization: {exc}", file=sys.stderr)
        else:
            print("GitHub rejected the review; authorization remains available for a corrected retry.", file=sys.stderr)
    return result


if __name__ == "__main__": raise SystemExit(main(sys.argv[1:]))

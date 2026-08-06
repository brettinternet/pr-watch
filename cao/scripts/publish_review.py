#!/usr/bin/env python3
"""Safely publish a head-pinned, structured GitHub pull-request review."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from pr_diff import pull_request_anchors

from review_safety import (
    SAFETY_EXIT_CODE,
    SafetyError,
    authorization_inline_comments,
    canonical_review,
    canonicalize_pr_url,
    consume_authorization,
    deduplicate_review_comments,
    direct_reviewer_requested,
    posted_fingerprints,
    read_authorization,
    requested_reviewers_endpoint,
    restore_authorization_after_rejected_publication,
    validate_anchors,
)

USAGE = "Usage: scripts/publish-review.sh (--authorization TOKEN | --authorization-file PATH) --pr URL [--head-oid SHA] [--direct-reviewer LOGIN] --review-file PATH"


def _read_authorization_file(path: str) -> str:
    authorization_path = Path(path)
    try:
        if not authorization_path.is_file():
            raise SafetyError(f"Authorization file is not a regular file: {path}")
        lines = authorization_path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise SafetyError(f"Authorization file is not readable: {path}") from exc
    if len(lines) != 1:
        raise SafetyError(f"Authorization file must contain exactly one non-empty token: {path}")
    token = lines[0].strip()
    if not token or any(character.isspace() for character in token):
        raise SafetyError(f"Authorization file must contain exactly one non-empty token: {path}")
    return token


def parse_args(argv: list[str]) -> tuple[str, str, str, str, str]:
    token = pr_url = direct_reviewer = head_oid = review_file = ""
    authorization_file = ""
    authorization_supplied = False
    authorization_file_supplied = False
    values = {
        "--authorization": "token",
        "--authorization-file": "authorization_file",
        "--pr": "pr_url",
        "--direct-reviewer": "direct_reviewer",
        "--head-oid": "head_oid",
        "--review-file": "review_file",
    }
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
            authorization_supplied = True
        elif key == "authorization_file":
            authorization_file = value
            authorization_file_supplied = True
        elif key == "pr_url":
            pr_url = value
        elif key == "direct_reviewer":
            direct_reviewer = value
        elif key == "head_oid":
            head_oid = value
        else:
            review_file = value
        index += 2
    if authorization_supplied and authorization_file_supplied:
        raise SafetyError("Use only one of --authorization or --authorization-file")
    if authorization_file_supplied:
        token = _read_authorization_file(authorization_file)
    return token, pr_url, direct_reviewer, head_oid, review_file


def _head_and_state(canonical: str) -> tuple[str, str]:
    result = subprocess.run(
        ["gh", "pr", "view", canonical, "--json", "headRefOid,state"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode or not result.stdout.strip():
        raise SafetyError(result.stderr.strip() or "Could not read current PR head")
    try:
        view = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise SafetyError("gh pr view returned malformed JSON") from exc
    head = view.get("headRefOid") if isinstance(view, dict) else None
    state = view.get("state") if isinstance(view, dict) else None
    if not isinstance(head, str) or not head.strip() or not isinstance(state, str) or not state.strip():
        raise SafetyError("GitHub returned a malformed PR head and state")
    return head.strip(), state.strip().upper()


def _review_from_file(path: str, *, inline_comments: bool) -> dict:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SafetyError(f"Review file is not readable JSON: {path}") from exc
    return canonical_review(value, inline_comments=inline_comments)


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


def main(argv: list[str]) -> int:
    try:
        token, pr_url, direct_reviewer, supplied_head, review_file = parse_args(argv)
        if not token or not pr_url:
            raise SafetyError("Authorization (--authorization or --authorization-file) and --pr are required")
        canonical = canonicalize_pr_url(pr_url)
        record = read_authorization(token)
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
                raise SafetyError("Direct review request was removed before publication")
        if record.get("post_mode") == "approval":
            raise SafetyError("Approval-gated drafts publish through task cao:review:approve")
        if record.get("post_mode") != "auto":
            raise SafetyError("Review authorization has an unsupported post mode")
        if not review_file:
            raise SafetyError("Automatic publication requires --review-file")
        inline_comments = authorization_inline_comments(record)
        review = _review_from_file(review_file, inline_comments=inline_comments)
        current_head, state = _head_and_state(canonical)
        if state != "OPEN":
            raise SafetyError(f"The PR is {state.lower()}; publication is closed")
        authorized_head = str(record.get("head_oid", ""))
        if not authorized_head or authorized_head != current_head or review["commit_id"] != current_head or (supplied_head and supplied_head != current_head):
            raise SafetyError("Review is stale: authorization, draft, and GitHub head must match")
        validate_anchors(review, pull_request_anchors(canonical))
        review = deduplicate_review_comments(review, posted_fingerprints(canonical))
        if review["event"] == "COMMENT" and inline_comments and not review["comments"]:
            print("Every finding was already posted on this pull request; nothing new to publish.")
            return 0
        consume_authorization(token, canonical, direct_reviewer=direct_reviewer)
    except SafetyError as exc:
        print(str(exc), file=sys.stderr)
        return SAFETY_EXIT_CODE
    result, rejected = post_review(canonical, review)
    if rejected:
        try:
            restore_authorization_after_rejected_publication(token, canonical, direct_reviewer=direct_reviewer)
        except SafetyError as exc:
            print(f"Could not restore rejected review authorization: {exc}", file=sys.stderr)
        else:
            print("GitHub rejected the review; authorization remains available for a corrected retry.", file=sys.stderr)
    return result


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

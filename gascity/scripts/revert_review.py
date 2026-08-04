#!/usr/bin/env python3
"""Retract one authenticated GitHub pull-request review."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from typing import Any

from review_safety import SafetyError, authenticated_login, canonicalize_pr_url

DEFAULT_REASON = "Automated review retracted."
USAGE = "Usage: gascity/scripts/revert-review.sh --pr URL [--review-id ID] [--reason TEXT]"
ACTIVE_STATES = {"PENDING", "COMMENTED", "APPROVED", "CHANGES_REQUESTED"}
SUBMITTED_STATES = ACTIVE_STATES | {"DISMISSED"}


class ReversalError(RuntimeError):
    """A review cannot be retracted safely."""


def _fail(message: str, code: int = 1) -> int:
    print(message, file=sys.stderr)
    return code


def _endpoint(canonical: str, suffix: str = "") -> str:
    repository, number = canonical.removeprefix("https://github.com/").split("/pull/", 1)
    return f"repos/{repository}/pulls/{number}{suffix}"


def _parse_args(argv: list[str]) -> tuple[str, int | None, str] | None:
    values = {"pr_url": "", "review_id": "", "reason": DEFAULT_REASON}
    names = {"--pr": "pr_url", "--review-id": "review_id", "--reason": "reason"}
    seen: set[str] = set()
    index = 0
    while index < len(argv):
        option = argv[index]
        if option in {"-h", "--help"}:
            if len(argv) != 1:
                raise ReversalError(USAGE)
            print(USAGE)
            return None
        if option not in names or index + 1 >= len(argv):
            raise ReversalError(USAGE)
        name = names[option]
        if name in seen:
            raise ReversalError(f"Duplicate option: {option}")
        value = argv[index + 1]
        if not value:
            raise ReversalError(f"Missing value for {option}")
        values[name] = value
        seen.add(name)
        index += 2
    if not values["pr_url"]:
        raise ReversalError(USAGE)
    raw_review_id = values["review_id"]
    if not raw_review_id:
        return values["pr_url"], None, values["reason"]
    try:
        review_id = int(raw_review_id)
    except ValueError as exc:
        raise ReversalError("--review-id must be a positive integer") from exc
    if review_id < 1 or str(review_id) != raw_review_id:
        raise ReversalError("--review-id must be a positive integer")
    return values["pr_url"], review_id, values["reason"]


def _run(command: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
    except OSError as exc:
        raise ReversalError(str(exc)) from exc


def _json_response(result: subprocess.CompletedProcess[str], description: str) -> Any:
    if result.returncode:
        raise ReversalError(result.stderr.strip() or f"Could not {description}")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ReversalError(f"GitHub returned malformed JSON while attempting to {description}") from exc


def _review_fields(value: Any) -> tuple[int, str, str]:
    identifier = value.get("id") if isinstance(value, dict) else None
    user = value.get("user") if isinstance(value, dict) else None
    login = user.get("login") if isinstance(user, dict) else None
    state = value.get("state") if isinstance(value, dict) else None
    if (
        not isinstance(identifier, int)
        or isinstance(identifier, bool)
        or identifier < 1
        or not isinstance(login, str)
        or not login
        or not isinstance(state, str)
        or not state
    ):
        raise ReversalError("GitHub returned a malformed review")
    return identifier, login, state.upper()


def _review(value: Any, review_id: int) -> tuple[str, str]:
    identifier, login, state = _review_fields(value)
    if identifier != review_id:
        raise ReversalError("GitHub returned a malformed review")
    return login, state


def _latest_active_review(value: Any, viewer_login: str) -> int:
    if not isinstance(value, list) or not all(isinstance(page, list) for page in value):
        raise ReversalError("GitHub returned malformed pull-request reviews")
    selected: int | None = None
    for page in value:
        for review in page:
            identifier, login, state = _review_fields(review)
            if login.lower() == viewer_login.lower() and state in ACTIVE_STATES:
                selected = identifier
    if selected is None:
        raise ReversalError("No active review by the authenticated GitHub user was found")
    return selected


def _comment_ids(value: Any) -> list[int]:
    if not isinstance(value, list) or not all(isinstance(page, list) for page in value):
        raise ReversalError("GitHub returned malformed review comments")
    ids: list[int] = []
    for page in value:
        for comment in page:
            identifier = comment.get("id") if isinstance(comment, dict) else None
            if not isinstance(identifier, int) or isinstance(identifier, bool) or identifier < 1:
                raise ReversalError("GitHub returned malformed review comments")
            ids.append(identifier)
    return ids


def _not_found(result: subprocess.CompletedProcess[str]) -> bool:
    return result.returncode != 0 and re.search(r"\b404\b", result.stderr) is not None


def main(argv: list[str]) -> int:
    try:
        parsed = _parse_args(argv)
        if parsed is None:
            return 0
        pr_url, review_id, reason = parsed
        canonical = canonicalize_pr_url(pr_url)
        endpoint = _endpoint(canonical)

        viewer = _json_response(_run(["gh", "api", "user"]), "read the authenticated GitHub user")
        viewer_login = authenticated_login(json.dumps(viewer))
        if review_id is None:
            reviews = _json_response(
                _run(["gh", "api", "--paginate", "--slurp", f"{endpoint}/reviews"]),
                "list pull-request reviews",
            )
            review_id = _latest_active_review(reviews, viewer_login)
            print(f"Selected latest active review {review_id}.")
        review_result = _run(["gh", "api", f"{endpoint}/reviews/{review_id}"])
        author, state = _review(_json_response(review_result, "read the pull-request review"), review_id)
        if author.lower() != viewer_login.lower():
            raise ReversalError("Refusing to retract a review not authored by the authenticated GitHub user")

        review_endpoint = f"{endpoint}/reviews/{review_id}"
        comment_endpoint = f"{endpoint.rsplit('/', 1)[0]}/comments"
        if state == "PENDING":
            deleted = _run(["gh", "api", "--method", "DELETE", review_endpoint])
            if deleted.returncode:
                raise ReversalError(deleted.stderr.strip() or "Could not delete the pending review")
            verified = _run(["gh", "api", review_endpoint])
            if not _not_found(verified):
                if verified.returncode:
                    raise ReversalError(verified.stderr.strip() or "Could not verify pending review deletion")
                raise ReversalError("GitHub still reports the pending review after deletion")
            print(f"Deleted pending review {review_id}.")
            return 0

        if state not in SUBMITTED_STATES:
            raise ReversalError(f"Review {review_id} has unsupported state {state}")

        comments = _comment_ids(
            _json_response(
                _run(["gh", "api", "--paginate", "--slurp", f"{review_endpoint}/comments"]),
                "list review comments",
            )
        )
        for comment_id in comments:
            deleted = _run(["gh", "api", "--method", "DELETE", f"{comment_endpoint}/{comment_id}"])
            if deleted.returncode:
                raise ReversalError(deleted.stderr.strip() or f"Could not delete review comment {comment_id}")

        if state != "DISMISSED":
            dismissed = _run(
                [
                    "gh",
                    "api",
                    "--method",
                    "PUT",
                    f"{review_endpoint}/dismissals",
                    "-f",
                    f"message={reason}",
                    "-f",
                    "event=DISMISS",
                ]
            )
            if dismissed.returncode:
                raise ReversalError(dismissed.stderr.strip() or "Could not dismiss the review")

        verified = _run(["gh", "api", review_endpoint])
        _, verified_state = _review(_json_response(verified, "verify review dismissal"), review_id)
        if verified_state != "DISMISSED":
            raise ReversalError(f"GitHub reports review {review_id} as {verified_state}, not DISMISSED")
        print(
            f"Retracted review {review_id}: deleted {len(comments)} inline comment(s); final state DISMISSED. "
            "GitHub retains the submitted review body as a dismissal entry."
        )
        return 0
    except (ReversalError, SafetyError) as exc:
        return _fail(str(exc), 2 if str(exc) == USAGE or str(exc).startswith(("Duplicate option:", "Missing value for", "--review-id")) else 1)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

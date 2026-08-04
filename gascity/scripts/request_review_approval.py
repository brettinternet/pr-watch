#!/usr/bin/env python3
"""Create one human approval request for a structured pull-request review."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from review_safety import (
    SAFETY_EXIT_CODE,
    SafetyError,
    _atomic_write,
    canonical_review,
    canonicalize_pr_url,
    control_dir,
    emergency_active,
    gate_record,
    publication_environment,
    resolve_scope,
    review_digest,
    safety_lock,
    stamp_session_link,
)


USAGE = "Usage: gascity/scripts/request-review-approval.sh --authorization TOKEN --pr URL --head-oid SHA [--direct-reviewer LOGIN] --review-file PATH"


def parse_args(argv: list[str]) -> tuple[str, str, str, str, str]:
    token = pr_url = head_oid = direct_reviewer = review_file = ""
    names = {
        "--authorization": "token",
        "--pr": "pr_url",
        "--head-oid": "head_oid",
        "--direct-reviewer": "direct_reviewer",
        "--review-file": "review_file",
    }
    index = 0
    while index < len(argv):
        option = argv[index]
        key = names.get(option)
        if key is None or index + 1 >= len(argv):
            raise SafetyError(f"Unknown or incomplete approval option: {option}")
        value = argv[index + 1]
        if not value and key != "direct_reviewer":
            raise SafetyError(f"Missing value for {option}")
        if key == "token":
            token = value
        elif key == "pr_url":
            pr_url = value
        elif key == "head_oid":
            head_oid = value
        elif key == "direct_reviewer":
            direct_reviewer = value
        else:
            review_file = value
        index += 2
    return token, pr_url, head_oid, direct_reviewer, review_file


def _mail_identifiers(value: object) -> tuple[str, str]:
    if not isinstance(value, dict):
        return "", ""
    message = value.get("message")
    if isinstance(message, dict):
        thread_id = message.get("thread_id")
        message_id = message.get("id")
        if isinstance(thread_id, str) and isinstance(message_id, str):
            return thread_id, message_id
    return "", ""


def _render_review(review: dict, digest: str, canonical: str, head_oid: str) -> str:
    comments = "\n".join(
        f"- {comment['path']}:{comment['line']} {comment['side']}: {comment['body']}"
        for comment in review["comments"]
    ) or "- none"
    return (
        "GitHub review approval requested\n"
        f"PR: {canonical}\nHead SHA: {head_oid}\nEvent: {review['event']}\nBody:\n{review['body']}\n"
        f"Inline comments:\n{comments}\nDigest: {digest}\n\n"
        "Reply exactly `approve` to post this draft.\n"
        "Your first reply is final; a new push closes this draft."
    )


def send_request(pr_url: str, head_oid: str, review: object, *, token: str, direct_reviewer: str = "") -> dict[str, str]:
    stamp_session_link()
    canonical = canonicalize_pr_url(pr_url)
    review = canonical_review(review)
    if not head_oid.strip() or review["commit_id"] != head_oid:
        raise SafetyError("Review approval is bound to a different PR head")
    digest = review_digest(review)
    environment = publication_environment()
    with safety_lock(environment) as directory:
        if emergency_active(environment):
            raise SafetyError("Emergency stop is active")
        record = gate_record(token, env=environment)
        if record.get("pr_url") != canonical or str(record.get("head_oid", "")) != head_oid:
            raise SafetyError("Mail approval is bound to a different PR head")
        if str(record.get("direct_reviewer", "")) != direct_reviewer.lower():
            raise SafetyError("Review authorization is bound to a different direct reviewer")
        scope = str(record.get("scope", ""))
        configured = [name for name in ("PR_WATCH_REPOSITORY", "PR_WATCH_ORGANIZATION", "PR_WATCH_USER") if environment.get(name, "").strip()]
        if scope == "all":
            if configured:
                raise SafetyError("Global authorization conflicts with configured publication scope")
        elif resolve_scope(canonical, env=environment) != scope:
            raise SafetyError("Review authorization no longer matches configured scope")
        if record.get("review_digest") == digest and record.get("thread_id"):
            return {"thread_id": str(record["thread_id"]), "message_id": str(record.get("message_id", "")), "digest": digest, "reused": "true"}
        if record.get("thread_id"):
            raise SafetyError("Review authorization already owns an outstanding approval draft; issue a new authorization to request a revised draft")
        result = subprocess.run(
            ["gc", "mail", "send", "human", "--json", "--subject", f"Approve PR review: {canonical}", "--message", _render_review(review, digest, canonical, head_oid)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        if result.returncode:
            raise SafetyError(result.stderr.strip() or "Could not send human approval request")
        try:
            thread_id, message_id = _mail_identifiers(json.loads(result.stdout))
        except json.JSONDecodeError as exc:
            raise SafetyError("gc mail returned malformed JSON") from exc
        if not thread_id:
            raise SafetyError("gc mail response did not include a thread or message id")
        path = directory / "review-authorizations.json"
        authorizations = json.loads(path.read_text(encoding="utf-8"))
        authorizations[token].update({"review": review, "review_digest": digest, "thread_id": thread_id, "message_id": message_id})
        _atomic_write(path, authorizations)
        return {"thread_id": thread_id, "message_id": message_id, "digest": digest, "reused": "false"}


def main(argv: list[str]) -> int:
    try:
        token, pr_url, head_oid, direct_reviewer, review_file = parse_args(argv)
        if not token or not pr_url or not review_file:
            raise SafetyError("Authorization, PR, and review file are required")
        try:
            review = json.loads(Path(review_file).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SafetyError(f"Review file is not readable JSON: {review_file}") from exc
        result = send_request(pr_url, head_oid, review, token=token, direct_reviewer=direct_reviewer)
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        return 0
    except SafetyError as exc:
        print(str(exc), file=sys.stderr)
        return SAFETY_EXIT_CODE


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

#!/usr/bin/env python3
"""Safely consume a review authorization before invoking ``gh pr review``."""

from __future__ import annotations

import subprocess
import sys
import json

from review_safety import (
    SAFETY_EXIT_CODE,
    SafetyError,
    canonicalize_pr_url,
    consume_authorization,
    activate_gate_authorization,
    gate_record,
    read_authorization,
    draft_digest,
    direct_reviewer_requested,
    requested_reviewers_endpoint,
    stamp_session_link,
)


USAGE = "Usage: scripts/publish-review.sh --authorization TOKEN --pr URL [--head-oid SHA] [--direct-reviewer LOGIN] -- [gh pr review flags]"


def parse_args(argv: list[str]) -> tuple[str, str, str, str, list[str]]:
    token = ""
    pr_url = ""
    direct_reviewer = ""
    head_oid = ""
    index = 0
    while index < len(argv):
        option = argv[index]
        if option == "--":
            return token, pr_url, direct_reviewer, head_oid, argv[index + 1 :]
        if option.startswith("--direct-reviewer="):
            direct_reviewer = option.split("=", 1)[1]
            index += 1
            continue
        if option not in {"--authorization", "--pr", "--direct-reviewer", "--head-oid"}:
            raise SafetyError(f"Unknown pre-separator option: {option}")
        if index + 1 >= len(argv) or argv[index + 1] == "--":
            raise SafetyError(f"Missing value for {option}")
        if option == "--authorization":
            token = argv[index + 1]
        elif option == "--pr":
            pr_url = argv[index + 1]
        elif option == "--head-oid":
            head_oid = argv[index + 1]
        else:
            direct_reviewer = argv[index + 1]
        index += 2
    raise SafetyError("A -- separator is required before gh pr review flags")


def _approval_reply(value: object, thread_id: str, initial_message_id: str) -> bool:
    """Accept only a direct human reply in the exact structured mail thread."""
    if not isinstance(value, dict) or value.get("thread_id") != thread_id:
        return False
    messages = value.get("messages")
    if not isinstance(messages, list):
        return False
    initial_seen = False
    for message in messages:
        if not isinstance(message, dict):
            return False
        if message.get("id") == initial_message_id:
            initial_seen = True
            continue
        if not initial_seen:
            continue
        if (
            message.get("from") == "human"
            and message.get("reply_to") == initial_message_id
            and isinstance(message.get("body"), str)
            and message["body"].strip().lower() == "approve"
        ):
            return True
    return False


def _requests_changes(flags: list[str]) -> bool:
    """Detect the forbidden action without mistaking an option value for it."""
    index = 0
    while index < len(flags):
        option = flags[index]
        if option in {"--request-changes", "-r"}:
            return True
        if option in {"--body", "-b", "--body-file", "-F"}:
            index += 2
        else:
            index += 1
    return False


def _head_oid(canonical: str, supplied: str) -> str:
    result = subprocess.run(
        ["gh", "pr", "view", canonical, "--json", "headRefOid", "--jq", ".headRefOid"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode or not result.stdout.strip():
        raise SafetyError(result.stderr.strip() or "Could not read current PR head")
    current = result.stdout.strip()
    if supplied and supplied != current:
        raise SafetyError("Mail approval is stale: supplied PR head does not match GitHub")
    return current


def _activate_gate(token: str, canonical: str, direct_reviewer: str, supplied_head: str) -> tuple[str, list[str]]:
    record = gate_record(token)
    current_head = _head_oid(canonical, supplied_head)
    if str(record.get("head_oid", "")) != current_head:
        raise SafetyError("Mail approval is stale: PR head changed")
    thread_id = str(record.get("thread_id", ""))
    action = str(record.get("action", ""))
    body = str(record.get("body", ""))
    digest = str(record.get("body_digest", ""))
    if not thread_id or not action or digest != draft_digest(action, body):
        raise SafetyError("Mail approval has no complete immutable draft")
    try:
        result = subprocess.run(
            ["gc", "mail", "thread", thread_id, "--json"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise SafetyError(str(exc)) from exc
    if result.returncode:
        raise SafetyError(result.stderr.strip() or "Could not read approval thread")
    try:
        thread = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise SafetyError("gc mail thread returned malformed JSON") from exc
    if not _approval_reply(thread, thread_id, str(record.get("message_id", ""))):
        raise SafetyError("No exact human approval was found in the approval thread")
    fresh = activate_gate_authorization(
        token,
        canonical,
        head_oid=current_head,
        action=action,
        body=body,
        thread_id=thread_id,
        direct_reviewer=direct_reviewer,
    )
    consume_authorization(fresh, canonical, direct_reviewer=direct_reviewer, now=None)
    action_flag = action
    return fresh, [action_flag, "--body", body]


def main(argv: list[str]) -> int:
    # Every review — auto or mail — publishes through here, so this is the one
    # call site that reliably links the run node to its reviewer session.
    stamp_session_link()
    try:
        token, pr_url, direct_reviewer, supplied_head, flags = parse_args(argv)
        if not token or not pr_url:
            raise SafetyError("Both --authorization and --pr are required")
        if _requests_changes(flags):
            raise SafetyError("Request-changes reviews are not permitted")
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
        post_mode = record.get("post_mode")
        if post_mode == "mail":
            _unused, flags = _activate_gate(token, canonical, direct_reviewer, supplied_head)
        elif post_mode == "auto":
            consume_authorization(token, canonical, direct_reviewer=direct_reviewer)
        else:
            raise SafetyError("Review authorization has an unsupported post mode")
    except SafetyError as exc:
        print(str(exc), file=sys.stderr)
        return SAFETY_EXIT_CODE
    try:
        result = subprocess.run(["gh", "pr", "review", canonical, *flags], check=False)
    except OSError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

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
    terminate_gate,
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


def _first_human_reply(value: object, thread_id: str, initial_message_id: str) -> str | None:
    """Return the first direct human reply in the exact structured mail thread.

    The first qualifying reply is final: a human who declines has decided, and
    re-reading later messages would let a stale draft publish long after that
    decision. ``None`` means nobody has replied yet, which is not a decision.
    """
    if not isinstance(value, dict) or value.get("thread_id") != thread_id:
        return None
    messages = value.get("messages")
    if not isinstance(messages, list):
        return None
    initial_seen = False
    for message in messages:
        if not isinstance(message, dict):
            return None
        if message.get("id") == initial_message_id:
            initial_seen = True
            continue
        if not initial_seen:
            continue
        if (
            message.get("from") == "human"
            and message.get("reply_to") == initial_message_id
            and isinstance(message.get("body"), str)
        ):
            return message["body"].strip()
    return None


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


def _head_and_state(canonical: str) -> tuple[str, str]:
    """Read the current head and PR state in one GitHub call."""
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


def _activate_gate(token: str, canonical: str, direct_reviewer: str, supplied_head: str) -> tuple[str, list[str]]:
    record = gate_record(token)
    current_head, state = _head_and_state(canonical)
    if state != "OPEN":
        # A closed or merged PR can never want this review, so the draft is
        # dead regardless of whether the human ever replies.
        terminate_gate(token, reason=f"pr-{state.lower()}")
        raise SafetyError(f"The PR is {state.lower()}; publication is closed")
    if str(record.get("head_oid", "")) != current_head:
        # The draft reviewed code that is no longer the head, so no later reply
        # can ever make it publishable. GitHub — not the caller's assertion —
        # decides staleness, so a bad --head-oid never closes a live gate.
        terminate_gate(token, reason="head-changed")
        raise SafetyError("Mail approval is stale: PR head changed")
    if supplied_head and supplied_head != current_head:
        raise SafetyError("Mail approval is stale: supplied PR head does not match GitHub")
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
    reply = _first_human_reply(thread, thread_id, str(record.get("message_id", "")))
    if reply is None:
        raise SafetyError("No exact human approval was found in the approval thread")
    if reply.lower() != "approve":
        # The human decided against this exact draft. That decision is final:
        # revising means a new draft under a new authorization.
        terminate_gate(token, reason="declined")
        raise SafetyError("The human declined this review draft; publication is closed")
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
    return fresh, [action, "--body", body]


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

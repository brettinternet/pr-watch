#!/usr/bin/env python3
"""Create one human mail approval request for a mail-approved review."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from review_safety import (
    SAFETY_EXIT_CODE,
    SafetyError,
    canonical_draft,
    canonicalize_pr_url,
    control_dir,
    draft_digest,
    emergency_active,
    gate_record,
    publication_environment,
    resolve_scope,
    safety_lock,
    stamp_session_link,
    _atomic_write,
)


USAGE = "Usage: scripts/request-review-approval.sh --authorization TOKEN --pr URL --head-oid SHA [--direct-reviewer LOGIN] -- ACTION --body TEXT|--body-file PATH"
_ACTIONS = {"--approve", "--comment"}


def parse_args(argv: list[str]) -> tuple[str, str, str, str, list[str]]:
    token = pr_url = head_oid = direct_reviewer = ""
    index = 0
    while index < len(argv):
        option = argv[index]
        if option == "--":
            return token, pr_url, head_oid, direct_reviewer, argv[index + 1 :]
        if option.startswith("--direct-reviewer="):
            direct_reviewer = option.split("=", 1)[1]
            index += 1
            continue
        if option not in {"--authorization", "--pr", "--head-oid", "--direct-reviewer"}:
            raise SafetyError(f"Unknown pre-separator option: {option}")
        if index + 1 >= len(argv) or argv[index + 1] == "--":
            raise SafetyError(f"Missing value for {option}")
        value = argv[index + 1]
        if option == "--authorization":
            token = value
        elif option == "--pr":
            pr_url = value
        elif option == "--head-oid":
            head_oid = value
        else:
            direct_reviewer = value
        index += 2
    raise SafetyError("A -- separator is required before review draft flags")


def parse_draft(flags: list[str]) -> tuple[str, str]:
    action = ""
    body: str | None = None
    index = 0
    while index < len(flags):
        option = flags[index]
        if option in _ACTIONS:
            if action:
                raise SafetyError("Specify exactly one review action")
            action = option
            index += 1
            continue
        if option in {"--body", "--body-file"}:
            if body is not None or index + 1 >= len(flags):
                raise SafetyError("Specify exactly one of --body or --body-file")
            if flags[index + 1].startswith("--"):
                raise SafetyError(f"Missing value for {option}")
            if option == "--body":
                body = flags[index + 1]
            else:
                try:
                    body = Path(flags[index + 1]).read_text(encoding="utf-8").rstrip("\n")
                except OSError as exc:
                    raise SafetyError(f"Review body file is not readable: {flags[index + 1]}") from exc
            index += 2
            continue
        raise SafetyError(f"Unsafe review flag for human approval: {option}")
    if not action:
        raise SafetyError("A review action is required")
    if body is None:
        body = ""
    return canonical_draft(action, body)


def _mail_identifiers(value: object) -> tuple[str, str]:
    """Extract IDs from the JSONL/object shapes emitted by gc mail."""
    objects: list[object] = value if isinstance(value, list) else [value]
    nested: list[object] = []
    for item in objects:
        if isinstance(item, dict):
            nested.append(item.get("message"))
            messages = item.get("messages")
            if isinstance(messages, list):
                nested.extend(messages)
    objects = nested + objects
    for item in objects:
        if not isinstance(item, dict):
            continue
        thread = next((item.get(key) for key in ("thread_id", "threadId", "thread") if item.get(key)), "")
        message = next((item.get(key) for key in ("message_id", "messageId", "id") if item.get(key)), "")
        if isinstance(thread, dict):
            thread = thread.get("id", "")
        if isinstance(message, dict):
            message = message.get("id", "")
        if thread or message:
            return str(thread or message), str(message or thread)
    return "", ""


def send_request(pr_url: str, head_oid: str, action: str, body: str, *, token: str, direct_reviewer: str = "") -> dict[str, str]:
    # Stamp while the session is alive; it may retire during the approval wait.
    stamp_session_link()
    canonical = canonicalize_pr_url(pr_url)
    if not head_oid.strip():
        raise SafetyError("--head-oid is required")
    digest = draft_digest(action, body)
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
        if record.get("body_digest") == digest and record.get("thread_id"):
            return {"thread_id": str(record["thread_id"]), "message_id": str(record.get("message_id", "")), "digest": digest, "reused": "true"}
        if record.get("thread_id"):
            raise SafetyError(
                "Review authorization already owns an outstanding approval draft; "
                "issue a new authorization to request a revised draft"
            )
        request_body = (
            "GitHub review approval requested\n"
            f"PR: {canonical}\n"
            f"Head SHA: {head_oid}\n"
            f"Action: {action}\n"
            f"Body:\n{body}\n"
            f"Digest: {digest}\n\n"
            "Reply exactly `approve` to post this draft.\n"
            "Your first reply is final: any other reply permanently closes this\n"
            "draft, and a new push closes it too. Either way, revising means a\n"
            "fresh review dispatch."
        )
        try:
            result = subprocess.run(
                [
                    "gc",
                    "mail",
                    "send",
                    "human",
                    "--json",
                    "--subject",
                    f"Approve PR review: {canonical}",
                    "--message",
                    request_body,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
            )
        except OSError as exc:
            raise SafetyError(str(exc)) from exc
        if result.returncode:
            raise SafetyError(result.stderr.strip() or "Could not send human approval request")
        try:
            parsed = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise SafetyError("gc mail returned malformed JSON") from exc
        thread_id, message_id = _mail_identifiers(parsed)
        if not thread_id:
            raise SafetyError("gc mail response did not include a thread or message id")
        path = directory / "review-authorizations.json"
        authorizations = json.loads(path.read_text(encoding="utf-8"))
        record = authorizations[token]
        record.update({"action": action, "body": body, "body_digest": digest, "thread_id": thread_id, "message_id": message_id})
        _atomic_write(path, authorizations)
        return {"thread_id": thread_id, "message_id": message_id, "digest": digest, "reused": "false"}


def main(argv: list[str]) -> int:
    try:
        token, pr_url, head_oid, direct_reviewer, flags = parse_args(argv)
        if not token or not pr_url:
            raise SafetyError("Both --authorization and --pr are required")
        action, body = parse_draft(flags)
        result = send_request(pr_url, head_oid, action, body, token=token, direct_reviewer=direct_reviewer)
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        return 0
    except SafetyError as exc:
        print(str(exc), file=sys.stderr)
        return SAFETY_EXIT_CODE


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

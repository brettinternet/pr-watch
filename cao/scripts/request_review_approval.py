#!/usr/bin/env python3
"""Register one immutable local approval draft for a structured pull-request review."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from cao_env import cao_root, default_state_dir, resolve_notification_hook, resolve_notification_methods
from review_safety import (
    SAFETY_EXIT_CODE,
    SCOPE_VARS,
    SafetyError,
    _atomic_write,
    authorization_inline_comments,
    canonical_review,
    canonicalize_pr_url,
    emergency_active,
    gate_record,
    publication_environment,
    resolve_scope,
    review_digest,
    safety_lock,
)

USAGE = "Usage: scripts/request-review-approval.sh (--authorization TOKEN | --authorization-file PATH) --pr URL --head-oid SHA [--direct-reviewer LOGIN] [--methods METHODS] [--hook PATH] --review-file PATH"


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


def parse_args(argv: list[str]) -> tuple[str, str, str, str, str, str, str]:
    token = pr_url = head_oid = direct_reviewer = methods = hook = review_file = ""
    authorization_file = ""
    authorization_supplied = False
    authorization_file_supplied = False
    names = {
        "--authorization": "token",
        "--authorization-file": "authorization_file",
        "--pr": "pr_url",
        "--head-oid": "head_oid",
        "--direct-reviewer": "direct_reviewer",
        "--methods": "methods",
        "--hook": "hook",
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
            authorization_supplied = True
        elif key == "authorization_file":
            authorization_file = value
            authorization_file_supplied = True
        elif key == "pr_url":
            pr_url = value
        elif key == "head_oid":
            head_oid = value
        elif key == "direct_reviewer":
            direct_reviewer = value
        elif key == "methods":
            methods = value
        elif key == "hook":
            hook = value
        else:
            review_file = value
        index += 2
    if authorization_supplied and authorization_file_supplied:
        raise SafetyError("Use only one of --authorization or --authorization-file")
    if authorization_file_supplied:
        token = _read_authorization_file(authorization_file)
    return token, pr_url, head_oid, direct_reviewer, methods, hook, review_file


def _render_review(
    review: dict,
    digest: str,
    canonical: str,
    head_oid: str,
    session_name: str = "",
) -> str:
    comments = "\n".join(
        f"- {comment['path']}:{comment['line']} {comment['side']}: {comment['body']}"
        for comment in review["comments"]
    ) or "- none"
    interaction = ""
    if session_name:
        interaction = (
            f"Continue with `task cao:review:send -- {session_name} \"MESSAGE\"` or "
            f"`tmux attach -t {session_name}`.\n"
        )
    return (
        "GitHub review approval requested\n"
        f"PR: {canonical}\nHead SHA: {head_oid}\nEvent: {review['event']}\nBody:\n{review['body']}\n"
        f"Inline comments:\n{comments}\nDigest: {digest}\n\n"
        f"{interaction}"
        f"Approve this exact draft with `task cao:review:approve -- --pr {canonical} --digest {digest}`.\n"
        f"Omit `--digest` to approve the latest staged revision. A new push closes approval.\n"
    )


def _state_dir(environment: dict[str, str]) -> Path:
    configured = environment.get("PR_WATCH_REVIEW_STATE_DIR", "").strip()
    return Path(configured).expanduser() if configured else default_state_dir("review-requests")


def _append_event(state_dir: Path, *, canonical: str, head_oid: str, digest: str) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "events.jsonl"
    lock_path = path.with_suffix(path.suffix + ".lock")
    event = {
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "event": "approval-requested",
        "pr_url": canonical,
        "head_oid": head_oid,
        "review_digest": digest,
    }
    with lock_path.open("a+", encoding="utf-8") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            with path.open("a", encoding="utf-8") as output:
                output.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
def _notify(
    environment: dict[str, str],
    *,
    canonical: str,
    head_oid: str,
    state_dir: Path,
    methods: str = "",
    hook: str = "",
) -> None:
    command = [
        str(cao_root() / "scripts" / "notify.sh"),
        "--event",
        "approval-requested",
        "--pr",
        canonical,
        "--head-oid",
        head_oid,
        "--state-dir",
        str(state_dir),
    ]
    if methods:
        command.extend(["--methods", methods])
    if hook:
        command.extend(["--hook", hook])
    try:
        subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
    except OSError:
        # The notification path is advisory; the immutable gate is already stored.
        pass


def send_request(
    pr_url: str,
    head_oid: str,
    review: object,
    *,
    token: str,
    direct_reviewer: str = "",
    methods: str = "",
    hook: str = "",
) -> dict[str, str]:
    canonical = canonicalize_pr_url(pr_url)
    environment = publication_environment()
    try:
        selected_hook = resolve_notification_hook(hook, env=environment, root=cao_root())
        notification_environment = {**environment, "PR_WATCH_HOOK": selected_hook}
        selected_methods = ",".join(resolve_notification_methods(methods, env=notification_environment, root=cao_root()))
    except ValueError as error:
        raise SafetyError(str(error)) from error
    with safety_lock(environment) as directory:
        if emergency_active(environment):
            raise SafetyError("Emergency stop is active")
        record = gate_record(token, env=environment)
        if record.get("pr_url") != canonical or str(record.get("head_oid", "")) != head_oid:
            raise SafetyError("Approval is bound to a different PR head")
        if str(record.get("direct_reviewer", "")) != direct_reviewer.lower():
            raise SafetyError("Review authorization is bound to a different direct reviewer")
        review = canonical_review(review, inline_comments=authorization_inline_comments(record))
        if not head_oid.strip() or review["commit_id"] != head_oid:
            raise SafetyError("Review approval is bound to a different PR head")
        digest = review_digest(review)
        scope = str(record.get("scope", ""))
        configured = [name for name in SCOPE_VARS if environment.get(name, "").strip()]
        if scope == "all":
            if configured:
                raise SafetyError("Global authorization conflicts with configured publication scope")
        elif resolve_scope(canonical, env=environment) != scope:
            raise SafetyError("Review authorization no longer matches configured scope")
        if record.get("review_digest") == digest:
            revisions = record.get("review_revisions")
            revision_count = len(revisions) if isinstance(revisions, list) else 1
            return {
                "digest": digest,
                "reused": "true",
                "revision": str(revision_count),
                "session_name": str(record.get("session_name", "")),
            }
        path = directory / "review-authorizations.json"
        authorizations = json.loads(path.read_text(encoding="utf-8"))
        stored = authorizations[token]
        revisions = stored.get("review_revisions")
        if not isinstance(revisions, list):
            revisions = []
            previous_review = stored.get("review")
            previous_digest = stored.get("review_digest")
            if isinstance(previous_review, dict) and isinstance(previous_digest, str) and previous_digest:
                revisions.append(
                    {
                        "digest": previous_digest,
                        "review": previous_review,
                        "requested_at": str(stored.get("requested_at", "")),
                    }
                )
        requested_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        revisions.append({"digest": digest, "review": review, "requested_at": requested_at})
        stored.update(
            {
                "review": review,
                "review_digest": digest,
                "review_revisions": revisions,
                "requested_at": requested_at,
                "notification_hook": selected_hook,
                "notification_methods": selected_methods,
            }
        )
        _atomic_write(path, authorizations)
        state_dir = _state_dir(environment)
        _append_event(state_dir, canonical=canonical, head_oid=head_oid, digest=digest)
        _notify(
            environment,
            canonical=canonical,
            head_oid=head_oid,
            state_dir=state_dir,
            methods=selected_methods,
            hook=selected_hook,
        )
        return {
            "digest": digest,
            "reused": "false",
            "revision": str(len(revisions)),
            "session_name": str(stored.get("session_name", "")),
        }


def main(argv: list[str]) -> int:
    try:
        token, pr_url, head_oid, direct_reviewer, methods, hook, review_file = parse_args(argv)
        if not token or not pr_url or not review_file:
            raise SafetyError("Authorization (--authorization or --authorization-file), PR, and review file are required")
        try:
            review = json.loads(Path(review_file).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SafetyError(f"Review file is not readable JSON: {review_file}") from exc
        result = send_request(
            pr_url,
            head_oid,
            review,
            token=token,
            direct_reviewer=direct_reviewer,
            methods=methods,
            hook=hook,
        )
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        print(
            _render_review(
                canonical_review(review),
                result["digest"],
                canonicalize_pr_url(pr_url),
                head_oid,
                result.get("session_name", ""),
            ),
            end="",
        )
        return 0
    except SafetyError as exc:
        print(str(exc), file=sys.stderr)
        return SAFETY_EXIT_CODE


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

#!/usr/bin/env python3
"""Dispatch one pull-request review through CAO.

The CAO launch command starts a fixed reviewer profile in a per-PR workdir.
All durable evidence remains local to this CAO implementation.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from string import Template
from typing import Any

from cao_env import cao_command, cao_root, default_state_dir, map_provider, parse_session_name
from instruction_policy import DEFAULT_VOICE_INSTRUCTIONS_FILE, compose_instructions, policy_hash
from review_safety import (
    RATE_LIMIT_EXIT_CODE,
    SAFETY_EXIT_CODE,
    RateLimitError,
    SafetyError,
    canonicalize_pr_url,
    resolve_scope,
    reserve_dispatch_and_issue_authorization,
)


DEFAULT_INSTRUCTIONS = "Review for correctness, security, regressions, and missing tests."
REVIEW_MESSAGE_TEMPLATE = Template(
    """Review one GitHub pull request.

PR URL: $pr_url
Head OID: $head_oid
Direct reviewer: $direct_reviewer
Post mode: $post_mode
Inline comments: $inline_comments
Authorization token: $authorization
Notification hook: $notification_hook
State directory: $state_dir
Review file: $review_file

Instructions:
$instructions
Use only these publication commands:
- automatic mode: $publish_script --authorization "$authorization" --pr "$pr_url" --head-oid "$head_oid" --direct-reviewer "$direct_reviewer_arg" --review-file "$review_file"
- approval mode: $approval_script --authorization "$authorization" --pr "$pr_url" --head-oid "$head_oid" --direct-reviewer "$direct_reviewer_arg" --review-file "$review_file"
After automatic publication, notify with: $notify_script --event reviewed --pr "$pr_url" --head-oid "$head_oid" --state-dir "$state_dir"
The approval request is sent exactly once; do not wait or poll after requesting it.
"""
)
USAGE = """Usage: scripts/dispatch-review.sh --pr URL [options]

Dispatch one fixed `pr-watch-reviewer` profile through CAO.

Options:
  --pr URL                 Pull-request URL (required; PR_WATCH_PR_URL)
  --instructions TEXT      Additional review instructions (PR_WATCH_INSTRUCTIONS)
  --instructions-file PATH Read additional review instructions from a file (PR_WATCH_INSTRUCTIONS_FILE)
  --voice-instructions-file PATH Shared voice instructions (PR_WATCH_VOICE_INSTRUCTIONS_FILE)
  --hook PATH              Executable notification hook (PR_WATCH_HOOK)
  --provider NAME          claude, codex, or mock (PR_WATCH_PROVIDER; default: codex)
  --post-mode MODE         auto or approval (PR_WATCH_REVIEW_POST_MODE; default: auto)
  --state-dir PATH         Local event state (default: cao/.pr-watch/review-requests)
  --head-oid OID           Head revision for durable dispatch evidence
  --direct-reviewer LOGIN  Bind publication to a current direct user request
  --repo OWNER/REPO        Authorize this repository for this dispatch
  --org ORGANIZATION       Authorize repositories owned by this organization
  --user USER              Authorize repositories owned by this user
  --all-repositories       Explicitly allow any repository (CLI-only; no configured scope)
  -h, --help               Show this help

CAO has no `omp` provider; use claude, codex, or mock.
"""


def fail(message: str, code: int = 2) -> int:
    print(message, file=sys.stderr)
    return code


def parse_args(argv: list[str]) -> tuple[dict[str, str] | None, int]:
    def env_or(name: str, default: str) -> str:
        return os.environ.get(name) or default

    values: dict[str, Any] = {
        "pr_url": env_or("PR_WATCH_PR_URL", ""),
        "instructions": os.environ.get("PR_WATCH_INSTRUCTIONS", ""),
        "instructions_file": os.environ.get("PR_WATCH_INSTRUCTIONS_FILE", ""),
        "voice_instructions_file": env_or(
            "PR_WATCH_VOICE_INSTRUCTIONS_FILE", str(DEFAULT_VOICE_INSTRUCTIONS_FILE)
        ),
        "hook": os.environ.get("PR_WATCH_HOOK", ""),
        "provider": env_or("PR_WATCH_PROVIDER", "codex"),
        "post_mode": env_or("PR_WATCH_REVIEW_POST_MODE", "auto"),
        "inline_comments": env_or("PR_WATCH_REVIEW_INLINE_COMMENTS", "true"),
        "state_dir": env_or("PR_WATCH_STATE_DIR", str(default_state_dir("review-requests"))),
        "head_oid": os.environ.get("PR_WATCH_HEAD_OID", ""),
        "direct_reviewer": "",
        "repository": os.environ.get("PR_WATCH_REPOSITORY", ""),
        "organization": os.environ.get("PR_WATCH_ORGANIZATION", ""),
        "user": os.environ.get("PR_WATCH_USER", ""),
        "all_repositories": False,
    }
    options = {
        "--pr": "pr_url",
        "--instructions": "instructions",
        "--instructions-file": "instructions_file",
        "--voice-instructions-file": "voice_instructions_file",
        "--hook": "hook",
        "--provider": "provider",
        "--post-mode": "post_mode",
        "--state-dir": "state_dir",
        "--head-oid": "head_oid",
        "--direct-reviewer": "direct_reviewer",
        "--repo": "repository",
        "--org": "organization",
        "--user": "user",
    }
    cli_scope = ""
    index = 0
    while index < len(argv):
        option = argv[index]
        if option in ("-h", "--help"):
            print(USAGE, end="")
            return None, 0
        if option == "--all-repositories":
            if cli_scope or any(values[name] for name in ("repository", "organization", "user")):
                print("--all-repositories conflicts with configured repository scope.", file=sys.stderr)
                return None, 2
            cli_scope = option
            values["all_repositories"] = True
            index += 1
            continue
        key = options.get(option)
        if key is None:
            print(f"Unknown option: {option}", file=sys.stderr)
            print(USAGE, end="", file=sys.stderr)
            return None, 2
        if index + 1 >= len(argv):
            # Keep this error concise and deterministic; the Bash version's
            # shell-generated line/column prefix was not part of its API.
            print(f"missing value for {option}", file=sys.stderr)
            return None, 2
        values[key] = argv[index + 1]
        if option in {"--repo", "--org", "--user"}:
            if cli_scope and cli_scope != option:
                print("Specify exactly one scope: --repo, --org, or --user.", file=sys.stderr)
                return None, 2
            cli_scope = option
            values["repository"] = values["organization"] = values["user"] = ""
            values[key] = argv[index + 1]
        if key == "instructions":
            values["instructions_file"] = ""
        elif key == "instructions_file":
            values["instructions"] = ""
        index += 2
    try:
        map_provider(str(values["provider"]))
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return None, 2
    if values["post_mode"] not in {"auto", "approval"}:
        print("Unsupported post mode: expected auto or approval.", file=sys.stderr)
        return None, 2
    if values["inline_comments"] not in {"true", "false"}:
        print("PR_WATCH_REVIEW_INLINE_COMMENTS must be true or false.", file=sys.stderr)
        return None, 2
    return values, 0


def json_compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def jq_alternative(value: dict[str, Any], paths: list[tuple[str, ...]]) -> Any:
    """Resolve jq's ``//`` chain (only false and null are absent)."""

    for path in paths:
        current: Any = value
        for part in path:
            if not isinstance(current, dict):
                current = None
                break
            current = current.get(part)
        if current is not None and current is not False:
            return current
    return ""


def value_as_raw_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, (dict, list)):
        return json_compact(value)
    return str(value)


def emit_event(event_name: str, pr_url: str, payload: str) -> None:
    """Keep the root helper API while CAO stores events locally."""
    return None


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json_compact(record))
        stream.write("\n")


def failed_record(
    state_dir: Path,
    timestamp: str,
    pr_url: str,
    head_oid: str,
    policy_hash: str,
    error: str | None = None,
) -> None:
    record: dict[str, Any] = {
        "timestamp": timestamp,
        "event": "failed",
        "pr_url": pr_url,
        "head_oid": head_oid,
        "policy_hash": policy_hash,
    }
    if error is not None:
        record["error"] = error
    payload = json_compact(record)
    append_jsonl(state_dir / "events.jsonl", record)
    emit_event("review.failed", pr_url, payload)


def main(argv: list[str]) -> int:
    parsed, parse_code = parse_args(argv)
    if parsed is None:
        return parse_code
    values = parsed

    instructions = values["instructions"]
    instructions_file = values["instructions_file"]
    if instructions and instructions_file:
        return fail("--instructions and --instructions-file cannot be used together.")
    if instructions_file:
        instruction_path = Path(instructions_file)
        if not instruction_path.is_file() or not os.access(instruction_path, os.R_OK):
            return fail(f"Instructions file is not readable: {instructions_file}")
        try:
            # Bash command substitution removes trailing newline characters.
            instructions = instruction_path.read_text(encoding="utf-8").rstrip("\n")
        except OSError:
            return fail(f"Instructions file is not readable: {instructions_file}")
    elif not instructions:
        instructions = DEFAULT_INSTRUCTIONS
    try:
        instructions = compose_instructions(instructions, values["voice_instructions_file"])
    except (OSError, UnicodeError):
        return fail(f"Voice instructions file is not readable: {values['voice_instructions_file']}")

    pr_url = values["pr_url"]
    if not pr_url:
        return fail("A pull-request URL is required (--pr or PR_WATCH_PR_URL).")

    hook = str(values["hook"])
    pushover_token = os.environ.get("PUSHOVER_TOKEN", "")
    pushover_user = os.environ.get("PUSHOVER_USER_KEY", "")
    if not hook and (pushover_token or pushover_user):
        if not pushover_token or not pushover_user:
            return fail("Set both PUSHOVER_TOKEN and PUSHOVER_USER_KEY to enable Pushover notifications.")
        hook = str(cao_root() / "scripts" / "pushover-hook.sh")

    if hook and not os.access(hook, os.X_OK):
        return fail(f"Notification hook is not executable: {hook}")
    if hook and not os.path.isabs(hook):
        hook = os.path.abspath(hook)

    try:
        pr_url = canonicalize_pr_url(str(values["pr_url"]))
        safety_environment = dict(os.environ)
        safety_environment["PR_WATCH_REPOSITORY"] = str(values["repository"])
        safety_environment["PR_WATCH_ORGANIZATION"] = str(values["organization"])
        safety_environment["PR_WATCH_USER"] = str(values["user"])
        scope = resolve_scope(
            pr_url,
            all_repositories=bool(values["all_repositories"]),
            env=safety_environment,
        )
    except SafetyError as exc:
        return fail(str(exc), SAFETY_EXIT_CODE)
    provider = str(values["provider"])
    try:
        cao_provider = map_provider(provider)
    except ValueError as exc:
        return fail(str(exc))
    post_mode = str(values["post_mode"])
    if post_mode not in {"auto", "approval"}:
        return fail("Unsupported post mode: expected auto or approval.")
    if values["inline_comments"] not in {"true", "false"}:
        return fail("PR_WATCH_REVIEW_INLINE_COMMENTS must be true or false.")

    state_dir = Path(str(values["state_dir"])).expanduser().resolve()
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    head_oid = str(values["head_oid"])
    if not head_oid and shutil.which("gh"):
        try:
            head = subprocess.run(
                ["gh", "pr", "view", pr_url, "--json", "headRefOid", "--jq", ".headRefOid"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                check=False,
            )
            if head.returncode == 0:
                head_oid = head.stdout.rstrip("\n")
        except OSError:
            pass
    if not head_oid:
        return fail("Review publication requires a PR head OID (--head-oid or a successful gh pr view).")

    direct_reviewer = str(values["direct_reviewer"]).strip().lstrip("@").lower()
    dispatch_policy_hash = policy_hash(
        profile="pr-watch-reviewer",
        instructions=instructions,
        provider=provider,
        reviewer=direct_reviewer,
        post_mode=post_mode,
        inline_comments=str(values["inline_comments"]),
        notification_hook=hook,
    )
    safety_environment["PR_WATCH_REPOSITORY"] = str(values["repository"])
    safety_environment["PR_WATCH_ORGANIZATION"] = str(values["organization"])
    safety_environment["PR_WATCH_USER"] = str(values["user"])
    try:
        review_authorization = reserve_dispatch_and_issue_authorization(
            pr_url,
            scope,
            direct_reviewer=direct_reviewer,
            head_oid=head_oid,
            post_mode=post_mode,
            env=safety_environment,
        )
    except RateLimitError as exc:
        return fail(str(exc), RATE_LIMIT_EXIT_CODE)
    except SafetyError as exc:
        return fail(str(exc), SAFETY_EXIT_CODE)
    workdir = cao_root() / ".work" / f"{pr_url.split('/')[3]}-{pr_url.split('/')[4]}-{pr_url.rsplit('/', 1)[1]}"
    workdir.mkdir(parents=True, exist_ok=True)
    review_file = workdir / "REVIEW.json"
    notification_hook = hook or "none"
    message = REVIEW_MESSAGE_TEMPLATE.substitute(
        pr_url=pr_url,
        head_oid=head_oid,
        direct_reviewer=direct_reviewer or "none",
        direct_reviewer_arg=direct_reviewer,
        post_mode=post_mode,
        inline_comments=str(values["inline_comments"]),
        authorization=review_authorization,
        notification_hook=notification_hook,
        state_dir=str(state_dir),
        review_file=str(review_file),
        instructions=instructions,
        publish_script=str(cao_root() / "scripts" / "publish-review.sh"),
        approval_script=str(cao_root() / "scripts" / "request-review-approval.sh"),
        notify_script=str(cao_root() / "scripts" / "notify.sh"),
    )
    launch_command = [
        "launch",
        "--agents",
        "pr-watch-reviewer",
        "--provider",
        cao_provider,
        "--headless",
        "--async",
        "--working-directory",
        str(workdir),
        message,
    ]
    try:
        launched = cao_command(launch_command, capture_output=True, text=True, check=False)
    except OSError as error:
        launched = subprocess.CompletedProcess(launch_command, 127, "", str(error))
    session_name = parse_session_name(launched.stdout or "")
    if launched.returncode or not session_name:
        error = (launched.stderr or "").strip() or "CAO launch did not return a session name"
        failed_record(state_dir, timestamp, pr_url, head_oid, dispatch_policy_hash, error)
        print(f"CAO dispatch failed for {pr_url}: {error}", file=sys.stderr)
        return 1

    dashboard_url = f"http://localhost:{os.environ.get('CAO_SERVER_PORT', '9889')}"
    record = {
        "timestamp": timestamp,
        "event": "dispatched",
        "pr_url": pr_url,
        "head_oid": head_oid,
        "policy_hash": dispatch_policy_hash,
        "session_name": session_name,
        "dashboard_url": dashboard_url,
        "direct_reviewer": direct_reviewer,
        "authorization_digest": hashlib.sha256(review_authorization.encode()).hexdigest(),
        "state_dir": str(state_dir),
        "notification_hook": hook,
    }
    append_jsonl(state_dir / "dispatches.jsonl", record)
    append_jsonl(state_dir / "events.jsonl", record)
    emit_event("review.dispatched", pr_url, json_compact(record))

    notify = str(cao_root() / "scripts" / "notify.sh")
    notify_env = os.environ.copy()
    notify_env["PR_WATCH_HOOK"] = hook
    notify_env["PR_WATCH_STATE_DIR"] = str(state_dir)
    try:
        notification = subprocess.run(
            [notify, "--event", "dispatched", "--pr", pr_url, "--head-oid", head_oid, "--state-dir", str(state_dir)],
            env=notify_env,
            check=False,
        )
        notification_ok = notification.returncode == 0
    except OSError:
        notification_ok = False
    if not notification_ok:
        print("Notification hook failed after dispatch; dispatch evidence was recorded.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
        "--auto-approve",

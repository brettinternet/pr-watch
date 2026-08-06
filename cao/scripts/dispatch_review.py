#!/usr/bin/env python3
"""Dispatch one pull-request review through CAO.

The CAO launch command starts a fixed reviewer profile in a per-PR workdir.
All durable evidence remains local to this CAO implementation.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import shlex
import sys
from datetime import datetime, timezone
from pathlib import Path
from string import Template
from typing import Any

from git_mirror import checkouts_root, materialize_worktree
from cao_env import cao_command, cao_root, control_dir, default_state_dir, install_agent_profile, map_provider, parse_session_name, resolve_notification_hook, resolve_notification_methods, work_directory_name, work_session_name
from pr_context import write_numbered_diff, write_pr_context
from session_failures import failure_dir
from instruction_policy import (
    DEFAULT_VOICE_INSTRUCTIONS_FILE,
    compose_instructions,
    compose_task_instructions,
    policy_hash,
)
from review_safety import (
    RATE_LIMIT_EXIT_CODE,
    SAFETY_EXIT_CODE,
    RateLimitError,
    SafetyError,
    bind_gate_session,
    canonicalize_pr_url,
    resolve_scope,
    reserve_dispatch_and_issue_authorization,
)


DEFAULT_INSTRUCTIONS = "Review for correctness, security, regressions, and missing tests."
# CAO adds the fixed ``cao-`` prefix before validating its 64-character limit.
CAO_SESSION_NAME_MAX_LENGTH = 60
CAO_EFFECTIVE_SESSION_NAME_MAX_LENGTH = 64
SESSION_IDENTITY_DIGEST_LENGTH = 16

REVIEW_MESSAGE_TEMPLATE = Template(
    """Review one GitHub pull request.

PR URL: $pr_url
Head OID: $head_oid
Direct reviewer: $direct_reviewer
Post mode: $post_mode
Escalation model: $escalation_model
Inline comments: $inline_comments
Authorization file: --authorization-file $authorization_file_arg
Notification methods: $notification_methods
State directory: $state_dir
Review file: $review_file
Repository checkout: $repo_dir
PR intent: $intent_file
Review threads: $threads_file
Numbered diff: $diff_file

Instructions:
$instructions
Use only these publication commands:
- automatic mode: $publish_script_arg --authorization-file $authorization_file_arg --pr "$pr_url" --head-oid "$head_oid" --direct-reviewer "$direct_reviewer_arg" --review-file $review_file_arg
- approval mode: $approval_script_arg --authorization-file $authorization_file_arg --pr "$pr_url" --head-oid "$head_oid" --direct-reviewer "$direct_reviewer_arg" --review-file $review_file_arg$method_arg$hook_arg
After automatic publication, notify with: $notify_script_arg --event reviewed --pr "$pr_url" --head-oid "$head_oid" --state-dir $state_dir_arg$method_arg$hook_arg
In approval mode, stage the initial draft and every user-requested revision with the supplied approval command. Never publish it yourself. The approval command reports the actual detached CAO session name and the project-scoped follow-up and tmux attach commands. A human approves a staged digest with the external approval CLI.
"""
)




USAGE = """Usage: scripts/dispatch-review.sh --pr URL [options]

Dispatch one fixed `pr-watch-reviewer` profile through CAO.

Options:
  --pr URL                 Pull-request URL (required; PR_WATCH_PR_URL)
  --instructions TEXT      Additional review instructions (PR_WATCH_REVIEW_INSTRUCTIONS)
  --instructions-file PATH Read shared review instructions from a file (PR_WATCH_REVIEW_INSTRUCTIONS_FILE)
  --voice-instructions TEXT Additional voice instructions (PR_WATCH_VOICE_INSTRUCTIONS)
  --voice-instructions-file PATH Shared voice instructions (PR_WATCH_VOICE_INSTRUCTIONS_FILE)
  --hook PATH              Executable notification hook (PR_WATCH_HOOK)
  --provider NAME          opencode, claude, codex, or mock (PR_WATCH_PROVIDER; default: opencode)
  --model MODEL            Override the reviewer model (PR_WATCH_REVIEW_MODEL; default: provider active model)
  --effort LEVEL           OpenCode reviewer effort variant (PR_WATCH_REVIEW_EFFORT; requires --model)
  --escalation-model MODEL Model for escalated consults (PR_WATCH_REVIEW_ESCALATION_MODEL; default: escalation disabled)
  --escalation-effort LEVEL OpenCode consultant effort variant (PR_WATCH_REVIEW_ESCALATION_EFFORT; requires --escalation-model)
  --post-mode MODE         auto or approval (PR_WATCH_REVIEW_POST_MODE; default: auto)
  --state-dir PATH         Local event state (default: cao/.pr-watch/review-requests)
  --head-oid OID           Head revision for durable dispatch evidence
  --direct-reviewer LOGIN  Bind publication to a current direct user request
  --repo OWNER/REPO        Authorize this repository for this dispatch
  --org ORGANIZATION       Authorize repositories owned by this organization
  --user USER              Authorize repositories owned by this user
  --all-repositories       Explicitly allow any repository (CLI-only; no configured scope)
  -h, --help               Show this help

CAO has no `omp` provider; use opencode, claude, codex, or mock.
"""


def fail(message: str, code: int = 2) -> int:
    print(message, file=sys.stderr)
    return code


def parse_args(argv: list[str]) -> tuple[dict[str, str] | None, int]:
    def env_or(name: str, default: str) -> str:
        return os.environ.get(name) or default

    values: dict[str, Any] = {
        "pr_url": env_or("PR_WATCH_PR_URL", ""),
        "instructions": os.environ.get("PR_WATCH_REVIEW_INSTRUCTIONS", ""),
        "instructions_file": os.environ.get("PR_WATCH_REVIEW_INSTRUCTIONS_FILE", ""),
        "voice_instructions": os.environ.get("PR_WATCH_VOICE_INSTRUCTIONS", ""),
        "voice_instructions_file": env_or(
            "PR_WATCH_VOICE_INSTRUCTIONS_FILE", str(DEFAULT_VOICE_INSTRUCTIONS_FILE)
        ),
        "hook": os.environ.get("PR_WATCH_HOOK", ""),
        "provider": env_or("PR_WATCH_PROVIDER", "opencode"),
        "model": os.environ.get("PR_WATCH_REVIEW_MODEL", ""),
        "effort": os.environ.get("PR_WATCH_REVIEW_EFFORT", ""),
        "escalation_model": os.environ.get("PR_WATCH_REVIEW_ESCALATION_MODEL", ""),
        "escalation_effort": os.environ.get("PR_WATCH_REVIEW_ESCALATION_EFFORT", ""),
        "post_mode": env_or("PR_WATCH_REVIEW_POST_MODE", "auto"),
        "inline_comments": env_or("PR_WATCH_REVIEW_INLINE_COMMENTS", "true"),
        "state_dir": env_or("PR_WATCH_REVIEW_STATE_DIR", str(default_state_dir("review-requests"))),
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
        "--voice-instructions": "voice_instructions",
        "--voice-instructions-file": "voice_instructions_file",
        "--hook": "hook",
        "--provider": "provider",
        "--model": "model",
        "--effort": "effort",
        "--escalation-model": "escalation_model",
        "--escalation-effort": "escalation_effort",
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

def build_requested_session_name(base: str, attempt: str) -> str:
    """Build a CAO session name within its limit while preserving identity."""
    suffix = f"-{attempt}"
    available_base_length = CAO_SESSION_NAME_MAX_LENGTH - len(suffix)
    if len(base) > available_base_length:
        digest = hashlib.sha256(base.encode("utf-8")).hexdigest()[:SESSION_IDENTITY_DIGEST_LENGTH]
        prefix_length = available_base_length - len(digest) - 1
        base = f"{base[:prefix_length]}-{digest}"
    return f"{base}{suffix}"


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
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json_compact(record))
                stream.write("\n")
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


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

def write_authorization_file(path: Path, token: str) -> None:
    """Write a single-dispatch authorization capability with mode 0600."""
    parent = path.parent
    if parent.is_symlink():
        raise OSError(f"Refusing to write authorization file through symlinked directory: {parent}")
    parent.mkdir(parents=True, exist_ok=True)
    if parent.is_symlink():
        raise OSError(f"Refusing to write authorization file through symlinked directory: {parent}")
    flags = os.O_WRONLY | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        os.ftruncate(descriptor, 0)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            descriptor = -1
            stream.write(token)
            stream.write("\n")
    finally:
        if descriptor >= 0:
            os.close(descriptor)



def main(argv: list[str]) -> int:
    parsed, parse_code = parse_args(argv)
    if parsed is None:
        return parse_code
    values = parsed

    try:
        task_instructions = compose_task_instructions(
            str(values["instructions"]), str(values["instructions_file"]), DEFAULT_INSTRUCTIONS
        )
    except (OSError, UnicodeError):
        return fail(f"Instructions file is not readable: {values['instructions_file']}")
    try:
        instructions = compose_instructions(
            task_instructions, values["voice_instructions_file"], str(values["voice_instructions"])
        )
    except (OSError, UnicodeError):
        return fail(f"Voice instructions file is not readable: {values['voice_instructions_file']}")

    pr_url = values["pr_url"]
    if not pr_url:
        return fail("A pull-request URL is required (--pr or PR_WATCH_PR_URL).")

    try:
        hook = resolve_notification_hook(str(values["hook"]), env=os.environ, root=cao_root())
        notification_environment = {**os.environ, "PR_WATCH_HOOK": hook}
        notification_methods = ",".join(resolve_notification_methods(env=notification_environment, root=cao_root()))
    except ValueError as error:
        return fail(str(error))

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
        install_agent_profile(
            "pr-watch-reviewer", cao_provider, str(values["model"]), str(values["effort"])
        )
        if str(values["escalation_model"]).strip() or str(values["escalation_effort"]).strip():
            install_agent_profile(
                "pr-watch-consultant",
                cao_provider,
                str(values["escalation_model"]),
                str(values["escalation_effort"]),
            )
    except (RuntimeError, ValueError) as exc:
        return fail(str(exc), 1)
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
    requested_session_name = build_requested_session_name(work_session_name("review", pr_url, head_oid), secrets.token_hex(8))
    dispatch_policy_hash = policy_hash(
        profile="pr-watch-reviewer",
        instructions=instructions,
        provider=provider,
        model=str(values["model"]).strip(),
        effort=str(values["effort"]).strip(),
        escalation_model=str(values["escalation_model"]).strip(),
        escalation_effort=str(values["escalation_effort"]).strip(),
        reviewer=direct_reviewer,
        post_mode=post_mode,
        inline_comments=str(values["inline_comments"]),
        notification_hook=hook,
        notification_methods=notification_methods,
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
            inline_comments=str(values["inline_comments"]) == "true",
            env=safety_environment,
        )
    except RateLimitError as exc:
        return fail(str(exc), RATE_LIMIT_EXIT_CODE)
    except SafetyError as exc:
        return fail(str(exc), SAFETY_EXIT_CODE)
    workdir = checkouts_root() / work_directory_name(pr_url, head_oid)
    workdir.mkdir(parents=True, exist_ok=True)
    try:
        repo_dir = materialize_worktree(pr_url, head_oid, workdir)
        write_pr_context(pr_url, workdir)
        diff_file = write_numbered_diff(pr_url, workdir)
    except (RuntimeError, SafetyError) as exc:
        failed_record(state_dir, timestamp, pr_url, head_oid, dispatch_policy_hash, str(exc))
        print(f"CAO dispatch failed for {pr_url}: {exc}", file=sys.stderr)
        return 1
    authorization_file = workdir / "context" / "authorization"
    try:
        write_authorization_file(authorization_file, review_authorization)
    except (OSError, UnicodeError) as exc:
        error = f"Could not write review authorization file: {exc}"
        failed_record(state_dir, timestamp, pr_url, head_oid, dispatch_policy_hash, error)
        print(f"CAO dispatch failed for {pr_url}: {error}", file=sys.stderr)
        return 1
    authorization_file_arg = shlex.quote(str(authorization_file))
    review_file = workdir / "REVIEW.json"
    notification_hook = hook or "none"
    hook_arg = f" --hook {shlex.quote(hook)}" if hook else ""
    method_arg = f' --methods "{notification_methods}"' if notification_methods else ""
    state_dir_arg = shlex.quote(str(state_dir))
    review_file_arg = shlex.quote(str(review_file))
    message = REVIEW_MESSAGE_TEMPLATE.substitute(
        pr_url=pr_url,
        head_oid=head_oid,
        direct_reviewer=direct_reviewer or "none",
        direct_reviewer_arg=direct_reviewer,
        post_mode=post_mode,
        escalation_model=str(values["escalation_model"]).strip() or "none",
        inline_comments=str(values["inline_comments"]),
        authorization_file_arg=authorization_file_arg,
        notification_hook=notification_hook,
        notification_methods=notification_methods or "none",
        state_dir=str(state_dir),
        review_file=str(review_file),
        review_file_arg=review_file_arg,
        repo_dir=str(repo_dir),
        intent_file=str(workdir / "context" / "intent.json"),
        threads_file=str(workdir / "context" / "threads.json"),
        instructions=instructions,
        diff_file=str(diff_file),
        publish_script_arg=shlex.quote(str(cao_root() / "scripts" / "publish-review.sh")),
        approval_script_arg=shlex.quote(str(cao_root() / "scripts" / "request-review-approval.sh")),
        notify_script_arg=shlex.quote(str(cao_root() / "scripts" / "notify.sh")),
        state_dir_arg=state_dir_arg,
        method_arg=method_arg,
        hook_arg=hook_arg,
    )
    launch_command = [
        "launch",
        "--agents",
        "pr-watch-reviewer",
        "--session-name",
        requested_session_name,
        "--provider",
        cao_provider,
        "--headless",
        "--async",
        "--auto-approve",
        "--env",
        f"PR_WATCH_SESSION_FAILURE_DIR={failure_dir()}",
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
    try:
        bind_gate_session(review_authorization, session_name, env=safety_environment)
    except SafetyError as exc:
        failed_record(state_dir, timestamp, pr_url, head_oid, dispatch_policy_hash, str(exc))
        return fail(str(exc), SAFETY_EXIT_CODE)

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
        "notification_methods": notification_methods,
    }
    append_jsonl(state_dir / "dispatches.jsonl", record)
    append_jsonl(control_dir() / "session-dispatches.jsonl", record)
    append_jsonl(state_dir / "events.jsonl", record)
    emit_event("review.dispatched", pr_url, json_compact(record))

    notify = str(cao_root() / "scripts" / "notify.sh")
    notify_env = os.environ.copy()
    notify_env["PR_WATCH_HOOK"] = hook
    notify_env["PR_WATCH_NOTIFICATION_METHODS"] = notification_methods
    notify_command = [notify, "--event", "dispatched", "--pr", pr_url, "--head-oid", head_oid, "--state-dir", str(state_dir)]
    if notification_methods:
        notify_command.extend(["--methods", notification_methods])
    if hook:
        notify_command.extend(["--hook", hook])
    try:
        notification = subprocess.run(
            notify_command,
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

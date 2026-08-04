#!/usr/bin/env python3
"""Dispatch a pull-request review through Gas City.

This is intentionally dependency-free: the shell entrypoint is kept only as a
stable compatibility wrapper, while all dispatch and evidence handling lives
here so that JSON can be validated without relying on jq.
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
from typing import Any

from instruction_policy import DEFAULT_VOICE_INSTRUCTIONS_FILE, compose_instructions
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
USAGE = """Usage: scripts/dispatch-review.sh --pr URL [options]

Dispatches the Gas City `pr-review` formula to a reviewer agent.

Options:
  --pr URL                 Pull-request URL (required; PR_WATCH_PR_URL)
  --instructions TEXT      Additional review instructions (PR_WATCH_INSTRUCTIONS)
  --instructions-file PATH Read additional review instructions from a file (PR_WATCH_INSTRUCTIONS_FILE)
  --voice-instructions-file PATH Shared voice instructions (PR_WATCH_VOICE_INSTRUCTIONS_FILE)
  --hook PATH              Executable notification hook (PR_WATCH_HOOK)
  --provider NAME          claude, codex, or opencode (PR_WATCH_PROVIDER; default: codex)
  --target AGENT           Override the selected provider's reviewer agent (PR_WATCH_TARGET)
  --post-mode MODE         auto or mail (PR_WATCH_REVIEW_POST_MODE; default: auto)
  --state-dir PATH         Local event state (default: .pr-watch/review-requests)
  --head-oid OID           Head revision for durable dispatch evidence
  --direct-reviewer LOGIN  Bind publication to a current direct user request
  --repo OWNER/REPO        Authorize this repository for this dispatch
  --org ORGANIZATION       Authorize repositories owned by this organization
  --user USER              Authorize repositories owned by this user
  --all-repositories       Explicitly allow any repository (CLI-only; no configured scope)
  -h, --help               Show this help

When --hook is omitted, setting both PUSHOVER_TOKEN and PUSHOVER_USER_KEY uses
the bundled Pushover hook for the completed-review notification.
"""


def fail(message: str, code: int = 2) -> int:
    print(message, file=sys.stderr)
    return code


def parse_args(argv: list[str]) -> tuple[dict[str, str] | None, int]:
    def env_or(name: str, default: str) -> str:
        return os.environ.get(name) or default

    working_dir = os.environ.get("PWD") or os.getcwd()
    values: dict[str, Any] = {
        "pr_url": env_or("PR_WATCH_PR_URL", ""),
        "instructions": os.environ.get("PR_WATCH_INSTRUCTIONS", ""),
        "instructions_file": os.environ.get("PR_WATCH_INSTRUCTIONS_FILE", ""),
        "voice_instructions_file": env_or(
            "PR_WATCH_VOICE_INSTRUCTIONS_FILE", str(DEFAULT_VOICE_INSTRUCTIONS_FILE)
        ),
        "hook": os.environ.get("PR_WATCH_HOOK", ""),
        "provider": env_or("PR_WATCH_PROVIDER", "codex"),
        "target": os.environ.get("PR_WATCH_TARGET", ""),
        "post_mode": env_or("PR_WATCH_REVIEW_POST_MODE", "auto"),
        "inline_comments": env_or("PR_WATCH_REVIEW_INLINE_COMMENTS", "true"),
        "state_dir": env_or(
            "PR_WATCH_STATE_DIR",
            os.path.join(os.environ.get("GC_CITY") or working_dir, ".pr-watch", "review-requests"),
        ),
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
        "--target": "target",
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
    try:
        subprocess.run(
            ["gc", "event", "emit", event_name, "--subject", pr_url, "--payload", payload],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except OSError:
        pass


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

    hook = values["hook"]
    pushover_token = os.environ.get("PUSHOVER_TOKEN", "")
    pushover_user = os.environ.get("PUSHOVER_USER_KEY", "")
    working_dir = os.environ.get("PWD") or os.getcwd()
    gc_city = os.environ.get("GC_CITY") or working_dir
    if not hook and (pushover_token or pushover_user):
        if not pushover_token or not pushover_user:
            return fail("Set both PUSHOVER_TOKEN and PUSHOVER_USER_KEY to enable Pushover notifications.")
        hook = os.path.join(gc_city, "scripts", "pushover-hook.sh")

    if hook and not os.access(hook, os.X_OK):
        return fail(f"Notification hook is not executable: {hook}")
    if hook and not os.path.isabs(hook):
        hook = os.path.abspath(hook)

    try:
        pr_url = canonicalize_pr_url(pr_url)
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
    provider = values["provider"]
    if provider not in {"claude", "codex", "opencode"}:
        return fail(f"Unsupported provider: {provider} (expected claude, codex, or opencode).")
    target = values["target"] or f"reviewer-{provider}"
    post_mode = values["post_mode"]
    if post_mode not in {"auto", "mail"}:
        return fail("Unsupported post mode: expected auto or mail.")
    if values["inline_comments"] not in {"true", "false"}:
        return fail("PR_WATCH_REVIEW_INLINE_COMMENTS must be true or false.")

    state_dir_arg = values["state_dir"]
    state_dir = Path(state_dir_arg)
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    policy_hash = hashlib.sha256(
        instructions.encode()
        + b"\0"
        + provider.encode()
        + b"\0"
        + target.encode()
        + b"\0"
        + post_mode.encode()
        + b"\0"
        + values["inline_comments"].encode()
    ).hexdigest()
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    head_oid = values["head_oid"]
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

    try:
        review_authorization = reserve_dispatch_and_issue_authorization(
            pr_url,
            scope,
            direct_reviewer=values["direct_reviewer"],
            head_oid=head_oid,
            post_mode=post_mode,
        )
    except RateLimitError as exc:
        return fail(str(exc), RATE_LIMIT_EXIT_CODE)
    except SafetyError as exc:
        return fail(str(exc), SAFETY_EXIT_CODE)

    gc_command = [
        "gc",
        "sling",
        "--json",
        target,
        "pr-review",
        "--formula",
        "--var",
        f"pr_url={pr_url}",
        "--var",
        f"review_instructions={instructions}",
        "--var",
        f"provider={provider}",
        "--var",
        f"notification_hook={hook}",
        "--var",
        f"state_dir={state_dir_arg}",
        "--var",
        f"review_authorization={review_authorization}",
        "--var",
        f"direct_reviewer={values['direct_reviewer']}",
        "--var",
        f"head_oid={head_oid}",
        "--var",
        f"post_mode={post_mode}",
        "--var",
        f"inline_comments={values['inline_comments']}",
    ]
    try:
        dispatch = subprocess.run(
            gc_command,
            stdout=subprocess.PIPE,
            stderr=None,
            text=True,
            check=False,
        )
        gc_ok = dispatch.returncode == 0
        gc_stdout = dispatch.stdout
    except OSError:
        gc_ok = False
        gc_stdout = ""

    if not gc_ok:
        failed_record(state_dir, timestamp, pr_url, head_oid, policy_hash)
        print(f"Gas City dispatch failed for {pr_url}.", file=sys.stderr)
        return 1

    try:
        gc_json: Any = json.loads(gc_stdout)
    except (TypeError, json.JSONDecodeError):
        gc_json = None
    ids = ("bead_id", "molecule_id", "workflow_id")
    valid = (
        isinstance(gc_json, dict)
        and gc_json.get("ok") is True
        and gc_json.get("success") is True
        and any(isinstance(gc_json.get(identifier), str) and len(gc_json[identifier]) > 0 for identifier in ids)
    )
    if not valid:
        failed_record(
            state_dir,
            timestamp,
            pr_url,
            head_oid,
            policy_hash,
            "Gas City returned an invalid dispatch result",
        )
        print(f"Gas City returned an invalid dispatch result for {pr_url}.", file=sys.stderr)
        return 1

    bead_id = value_as_raw_text(
        jq_alternative(
            gc_json,
            [("bead_id",), ("beadId",), ("bead", "id"), ("result", "bead_id"), ("result", "beadId")],
        )
    )
    molecule_id = value_as_raw_text(
        jq_alternative(
            gc_json,
            [
                ("molecule_id",),
                ("moleculeId",),
                ("molecule", "id"),
                ("result", "molecule_id"),
                ("result", "moleculeId"),
            ],
        )
    )
    workflow_id = value_as_raw_text(
        jq_alternative(
            gc_json,
            [
                ("workflow_id",),
                ("workflowId",),
                ("workflow", "id"),
                ("result", "workflow_id"),
                ("result", "workflowId"),
            ],
        )
    )
    dashboard_url = value_as_raw_text(
        jq_alternative(
            gc_json,
            [("dashboard_url",), ("dashboardUrl",), ("url",), ("result", "dashboard_url"), ("result", "dashboardUrl")],
        )
    )
    record = {
        "timestamp": timestamp,
        "event": "dispatched",
        "pr_url": pr_url,
        "head_oid": head_oid,
        "policy_hash": policy_hash,
        "bead_id": bead_id,
        "molecule_id": molecule_id,
        "workflow_id": workflow_id,
        "dashboard_url": dashboard_url,
        "gc_result": gc_json,
        "direct_reviewer": values["direct_reviewer"].lower(),
        "authorization_digest": hashlib.sha256(review_authorization.encode()).hexdigest(),
        "state_dir": str(state_dir.resolve()),
        "notification_hook": hook,
    }
    append_jsonl(state_dir / "dispatches.jsonl", record)
    append_jsonl(state_dir / "events.jsonl", record)
    emit_event("review.dispatched", pr_url, json_compact(record))

    notify = os.path.join(gc_city, "scripts", "notify.sh")
    notify_env = os.environ.copy()
    notify_env["PR_WATCH_HOOK"] = hook
    notify_env["PR_WATCH_STATE_DIR"] = state_dir_arg
    try:
        notification = subprocess.run(
            [notify, "--event", "dispatched", "--pr", pr_url],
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

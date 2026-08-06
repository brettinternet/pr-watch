#!/usr/bin/env python3
"""Dispatch one owned-PR babysitter through CAO."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from string import Template
from typing import Any

from cao_env import (
    cao_command,
    cao_root,
    control_dir,
    default_state_dir,
    install_agent_profile,
    map_provider,
    parse_session_name,
    resolve_notification_hook,
    resolve_notification_methods,
    work_directory_name,
    work_session_name,
)
from dispatch_review import append_jsonl, emit_event, fail, json_compact
from git_mirror import checkouts_root, materialize_babysit_worktree
from instruction_policy import DEFAULT_VOICE_INSTRUCTIONS_FILE, compose_instructions, compose_task_instructions, policy_hash
from pr_context import write_pr_context
from review_safety import SAFETY_EXIT_CODE, SafetyError, canonicalize_pr_url, emergency_active, resolve_scope
from session_failures import failure_dir

DEFAULT_INSTRUCTIONS = "Keep CI green and address valid review feedback with minimal, tested fixes."
BABYSIT_MESSAGE_TEMPLATE = Template(
    """Babysit one GitHub pull request until its checks and review feedback are clear.

PR URL: $pr_url
Head OID: $head_oid
Reviewer: $reviewer
Escalation model: $escalation_model
Notification methods: $notification_methods
State directory: $state_dir
Repository checkout: $repo_dir
PR intent: $intent_file
Review threads: $threads_file

Instructions:
$instructions

Work only in the supplied repository checkout. Notify lifecycle events only with:
- ready: $notify_script_arg --event babysit-ready --pr "$pr_url" --head-oid "$head_oid_arg" --state-dir $state_dir_arg$method_arg$hook_arg
- blocked: $notify_script_arg --event babysit-blocked --pr "$pr_url" --head-oid "$head_oid_arg" --state-dir $state_dir_arg --pin-checkout $workdir_arg$method_arg$hook_arg
Never merge, force-push, dismiss reviews, or write outside the source branch.
"""
)
USAGE = """Usage: scripts/dispatch-babysit.sh --pr URL [options]

Dispatch one fixed `pr-watch-babysitter` profile through CAO.

Options:
  --pr URL                 Pull-request URL (required)
  --reviewer USER          Reviewer to request and await; omit to skip that phase
  --instructions TEXT      Additional babysitting instructions
  --instructions-file PATH Read shared babysitting instructions from a file
  --voice-instructions TEXT Additional voice instructions (PR_WATCH_VOICE_INSTRUCTIONS)
  --voice-instructions-file PATH Shared voice instructions (PR_WATCH_VOICE_INSTRUCTIONS_FILE)
  --hook PATH              Executable notification hook
  --provider NAME          opencode, claude, codex, or mock (PR_WATCH_PROVIDER; default: opencode)
  --model MODEL            Override the babysitter model (PR_WATCH_BABYSIT_MODEL; default: provider active model)
  --effort LEVEL           OpenCode babysitter effort variant (PR_WATCH_BABYSIT_EFFORT; requires --model)
  --escalation-model MODEL Model for escalated consults (PR_WATCH_BABYSIT_ESCALATION_MODEL; default: escalation disabled)
  --escalation-effort LEVEL OpenCode consultant effort variant (PR_WATCH_BABYSIT_ESCALATION_EFFORT; requires --escalation-model)
  --state-dir PATH         Local state (default: cao/.pr-watch/owned-prs)
  --head-oid OID           Initial PR head for durable dispatch evidence
  --repo OWNER/REPO        Authorize this repository for this dispatch
  --org ORGANIZATION       Authorize repositories owned by this organization
  --user USER              Authorize repositories owned by this user
  --all-repositories       Explicitly allow any repository (CLI-only; no configured scope)
  -h, --help               Show this help

CAO has no `omp` provider; use opencode, claude, codex, or mock.
"""


def parse_args(argv: list[str]) -> tuple[dict[str, Any] | None, int]:
    values: dict[str, Any] = {
        "pr_url": os.environ.get("PR_WATCH_PR_URL", ""),
        "reviewer": os.environ.get("PR_WATCH_BABYSIT_REVIEWER", ""),
        "instructions": os.environ.get("PR_WATCH_BABYSIT_INSTRUCTIONS", ""),
        "instructions_file": os.environ.get("PR_WATCH_BABYSIT_INSTRUCTIONS_FILE", ""),
        "voice_instructions": os.environ.get("PR_WATCH_VOICE_INSTRUCTIONS", ""),
        "voice_instructions_file": os.environ.get("PR_WATCH_VOICE_INSTRUCTIONS_FILE") or str(DEFAULT_VOICE_INSTRUCTIONS_FILE),
        "hook": os.environ.get("PR_WATCH_HOOK", ""),
        "provider": os.environ.get("PR_WATCH_PROVIDER") or "opencode",
        "model": os.environ.get("PR_WATCH_BABYSIT_MODEL", ""),
        "effort": os.environ.get("PR_WATCH_BABYSIT_EFFORT", ""),
        "escalation_model": os.environ.get("PR_WATCH_BABYSIT_ESCALATION_MODEL", ""),
        "escalation_effort": os.environ.get("PR_WATCH_BABYSIT_ESCALATION_EFFORT", ""),
        "state_dir": os.environ.get("PR_WATCH_BABYSIT_STATE_DIR") or str(default_state_dir("owned-prs")),
        "head_oid": os.environ.get("PR_WATCH_HEAD_OID", ""),
        "repository": os.environ.get("PR_WATCH_REPOSITORY", ""),
        "organization": os.environ.get("PR_WATCH_ORGANIZATION", ""),
        "user": os.environ.get("PR_WATCH_USER", ""),
        "all_repositories": False,
    }
    options = {
        "--pr": "pr_url", "--reviewer": "reviewer", "--instructions": "instructions",
        "--instructions-file": "instructions_file", "--voice-instructions": "voice_instructions",
        "--voice-instructions-file": "voice_instructions_file", "--hook": "hook", "--provider": "provider",
        "--model": "model", "--effort": "effort", "--escalation-model": "escalation_model", "--escalation-effort": "escalation_effort", "--state-dir": "state_dir",
        "--head-oid": "head_oid", "--repo": "repository", "--org": "organization", "--user": "user",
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
    return values, 0


def record_failure(state_dir: Path, record: dict[str, Any], error: str) -> None:
    record["event"] = "failed"
    record["error"] = error
    append_jsonl(state_dir / "events.jsonl", record)
    emit_event("babysit.failed", str(record["pr_url"]), json_compact(record))


def main(argv: list[str]) -> int:
    values, code = parse_args(argv)
    if values is None:
        return code
    if not values["pr_url"]:
        return fail("A pull-request URL is required (--pr or PR_WATCH_PR_URL).")
    try:
        values["instructions"] = compose_task_instructions(str(values["instructions"]), str(values["instructions_file"]), DEFAULT_INSTRUCTIONS)
        values["instructions"] = compose_instructions(str(values["instructions"]), str(values["voice_instructions_file"]), str(values["voice_instructions"]))
    except (OSError, UnicodeError):
        return fail("Instructions or voice instructions file is not readable.")
    reviewer = str(values["reviewer"]).strip().removeprefix("@")
    if values["reviewer"] and not reviewer:
        return fail("--reviewer must name a GitHub user.")
    values["reviewer"] = reviewer
    try:
        hook = resolve_notification_hook(str(values["hook"]), env=os.environ, root=cao_root())
        notification_methods = ",".join(resolve_notification_methods(env={**os.environ, "PR_WATCH_HOOK": hook}, root=cao_root()))
    except ValueError as error:
        return fail(str(error))
    try:
        pr_url = canonicalize_pr_url(str(values["pr_url"]))
    except SafetyError as error:
        return fail(str(error))
    safety_environment = dict(os.environ)
    safety_environment["PR_WATCH_REPOSITORY"] = str(values["repository"])
    safety_environment["PR_WATCH_ORGANIZATION"] = str(values["organization"])
    safety_environment["PR_WATCH_USER"] = str(values["user"])
    try:
        if emergency_active(safety_environment):
            raise SafetyError("Emergency stop is active")
        resolve_scope(pr_url, all_repositories=bool(values["all_repositories"]), env=safety_environment)
    except SafetyError as error:
        return fail(str(error), SAFETY_EXIT_CODE)
    state_dir = Path(str(values["state_dir"])).expanduser().resolve()
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        print(error, file=sys.stderr)
        return 1
    provider = str(values["provider"])
    try:
        cao_provider = map_provider(provider)
        install_agent_profile(
            "pr-watch-babysitter", cao_provider, str(values["model"]), str(values["effort"])
        )
        if str(values["escalation_model"]).strip() or str(values["escalation_effort"]).strip():
            install_agent_profile(
                "pr-watch-consultant",
                cao_provider,
                str(values["escalation_model"]),
                str(values["escalation_effort"]),
            )
    except (RuntimeError, ValueError) as error:
        return fail(str(error), 1)
    head_oid = str(values["head_oid"])
    if not head_oid and shutil.which("gh"):
        try:
            head = subprocess.run(["gh", "pr", "view", pr_url, "--json", "headRefOid", "--jq", ".headRefOid"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, check=False)
            if head.returncode == 0:
                head_oid = head.stdout.rstrip("\n")
        except OSError:
            pass
    if not head_oid:
        return fail("Babysitting requires a PR head OID (--head-oid or a successful gh pr view).")
    dispatch_policy_hash = policy_hash(profile="pr-watch-babysitter", instructions=str(values["instructions"]), provider=provider, model=str(values["model"]).strip(), effort=str(values["effort"]).strip(), escalation_model=str(values["escalation_model"]).strip(), escalation_effort=str(values["escalation_effort"]).strip(), reviewer=reviewer, notification_hook=hook, notification_methods=notification_methods)
    record: dict[str, Any] = {"timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "watcher_type": "owned-prs", "pr_url": pr_url, "head_oid": head_oid, "policy_hash": dispatch_policy_hash, "reviewer": reviewer, "state_dir": str(state_dir), "notification_hook": hook, "notification_methods": notification_methods}
    workdir = checkouts_root() / work_directory_name(pr_url, head_oid)
    workdir.mkdir(parents=True, exist_ok=True)
    try:
        repo_dir = materialize_babysit_worktree(pr_url, head_oid, workdir)
        write_pr_context(pr_url, workdir)
    except RuntimeError as error:
        record_failure(state_dir, record, str(error))
        print(f"CAO dispatch failed for {pr_url}: {error}", file=sys.stderr)
        return 1
    hook_arg = f" --hook {shlex.quote(hook)}" if hook else ""
    method_arg = f' --methods "{notification_methods}"' if notification_methods else ""
    message = BABYSIT_MESSAGE_TEMPLATE.substitute(pr_url=pr_url, head_oid=head_oid, head_oid_arg=head_oid, reviewer=reviewer or "none", escalation_model=str(values["escalation_model"]).strip() or "none", notification_methods=notification_methods or "none", state_dir=str(state_dir), repo_dir=str(repo_dir), intent_file=str(workdir / "context" / "intent.json"), threads_file=str(workdir / "context" / "threads.json"), instructions=str(values["instructions"]), notify_script_arg=shlex.quote(str(cao_root() / "scripts" / "notify.sh")), state_dir_arg=shlex.quote(str(state_dir)), workdir_arg=shlex.quote(str(workdir)), method_arg=method_arg, hook_arg=hook_arg)
    launch_command = ["launch", "--agents", "pr-watch-babysitter", "--session-name", work_session_name("babysit", pr_url, head_oid), "--provider", cao_provider, "--headless", "--async", "--auto-approve", "--env", f"PR_WATCH_SESSION_FAILURE_DIR={failure_dir()}", "--working-directory", str(workdir), message]
    try:
        launched = cao_command(launch_command, capture_output=True, text=True, check=False)
    except OSError as error:
        launched = subprocess.CompletedProcess(launch_command, 127, "", str(error))
    session_name = parse_session_name(launched.stdout or "")
    if launched.returncode or not session_name:
        error = (launched.stderr or "").strip() or "CAO launch did not return a session name"
        record_failure(state_dir, record, error)
        print(f"CAO dispatch failed for {pr_url}: {error}", file=sys.stderr)
        return 1
    record.update({"event": "dispatched", "session_name": session_name, "dashboard_url": f"http://localhost:{os.environ.get('CAO_SERVER_PORT', '9889')}"})
    append_jsonl(state_dir / "dispatches.jsonl", record)
    append_jsonl(control_dir() / "session-dispatches.jsonl", record)
    append_jsonl(state_dir / "events.jsonl", record)
    emit_event("babysit.dispatched", pr_url, json_compact(record))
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
        notification_ok = subprocess.run(notify_command, env=notify_env, check=False).returncode == 0
    except OSError:
        notification_ok = False
    if not notification_ok:
        print("Notification hook failed after dispatch; dispatch evidence was recorded.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

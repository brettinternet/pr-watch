#!/usr/bin/env python3
"""Poll GitHub for review-requested pull requests and dispatch reviews."""

from __future__ import annotations

import json
import os
import random
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import cast

from cao_env import cao_root, default_state_dir, resolve_notification_hook, resolve_notification_methods
from instruction_policy import (
    DEFAULT_VOICE_INSTRUCTIONS_FILE,
    compose_instruction_text,
    compose_task_instructions,
    compose_voice_instructions,
    policy_hash,
)
from review_safety import (
    SafetyError,
    authenticated_login,
    direct_reviewer_requested,
    requested_reviewers_endpoint,
)
from watcher_runtime import PollingWatcher, blocklist_qualifiers, parse_blocklists


USAGE = """Usage: scripts/watch-review-requests.sh [--repo OWNER/REPO | --org ORG | --user USER] [options]

Finds open pull requests matching the configured review-requested filter,
dispatches each head revision and review policy once to CAO, and records local
dispatch state.

Scope (exactly one unless explicitly global):
  --repo OWNER/REPO         One repository (PR_WATCH_REPOSITORY)
  --org ORG                 Repositories owned by an organization (PR_WATCH_ORGANIZATION)
  --user USER               Repositories owned by a user (PR_WATCH_USER)
  --all-repositories        Explicit one-shot search across every accessible repository

Recurring discovery never permits an all-repositories search.

Options:
  --review-requested USER   Filter by requested reviewer (PR_WATCH_REVIEW_REQUESTED; default: @me)
  --no-review-requested     Do not filter by requested reviewer
  --required-checks         Dispatch only after required CI checks pass (default)
  --no-required-checks      Dispatch without waiting for required CI checks
  --search-query QUERY      Additional GitHub search query (PR_WATCH_SEARCH_QUERY)
  --block-org ORG           Exclude organization (repeatable; PR_WATCH_BLOCKED_ORGANIZATIONS)
  --block-user USER         Exclude PR author (repeatable; PR_WATCH_BLOCKED_USERS)
  --block-repo OWNER/REPO   Exclude repository (repeatable; PR_WATCH_BLOCKED_REPOSITORIES)
  --instructions TEXT       Additional review instructions (PR_WATCH_INSTRUCTIONS)
  --instructions-file PATH  Read shared review instructions from a file (PR_WATCH_INSTRUCTIONS_FILE)
  --voice-instructions TEXT Additional voice instructions (PR_WATCH_VOICE_INSTRUCTIONS)
  --voice-instructions-file PATH Shared voice instructions (PR_WATCH_VOICE_INSTRUCTIONS_FILE)
  --hook PATH               Executable notification hook (PR_WATCH_HOOK)
  --provider NAME           opencode, claude, codex, or mock (PR_WATCH_PROVIDER; default: opencode)
  --model MODEL            Override the reviewer model (PR_WATCH_REVIEW_MODEL; default: provider active model)
  --escalation-model MODEL Model for escalated consults (PR_WATCH_REVIEW_ESCALATION_MODEL; default: escalation disabled)
  --post-mode MODE          auto or approval (PR_WATCH_REVIEW_POST_MODE; default: auto)
  --state-dir PATH          Local dispatch state (default: cao/.pr-watch/review-requests)
  --timeout SECONDS         Wait before each new review dispatch, 0–2147483647 (PR_WATCH_REVIEW_TIMEOUT; default: 0)
  --timeout-minutes MINUTES Wait before each new review dispatch in minutes (PR_WATCH_REVIEW_TIMEOUT_MINUTES)
  --jitter SECONDS          Add a random 0–SECONDS delay, 0–32767 (PR_WATCH_REVIEW_JITTER; default: 0)
  --jitter-minutes MINUTES  Add a random 0–MINUTES delay (PR_WATCH_REVIEW_JITTER_MINUTES)
  --limit NUMBER            Maximum PRs per poll (PR_WATCH_LIMIT; default: 30)
  --max-dispatches NUMBER   Maximum new reviews per poll (PR_WATCH_MAX_DISPATCHES; default: 1)
  -h, --help                Show this help

Use `task cao:review:state:clear` to allow currently matching PRs to dispatch again.
"""


def env_default(name: str, default: str = "") -> str:
    """Implement Bash's ${VAR:-default} expansion."""
    return os.environ.get(name) or default


def parse_args(argv: list[str]) -> dict[str, object] | None:
    env = os.environ
    config: dict[str, object] = {
        "repository": env_default("PR_WATCH_REPOSITORY"),
        "organization": env_default("PR_WATCH_ORGANIZATION"),
        "user": env_default("PR_WATCH_USER"),
        "all_repositories": False,
        "review_requested": env.get("PR_WATCH_REVIEW_REQUESTED", "@me"),
        "required_checks": env_default("PR_WATCH_REQUIRED_CHECKS", "true"),
        "search_query": env.get("PR_WATCH_SEARCH_QUERY", ""),
        "instructions": env_default("PR_WATCH_INSTRUCTIONS"),
        "instructions_file": env_default("PR_WATCH_INSTRUCTIONS_FILE"),
        "voice_instructions_inline": env_default("PR_WATCH_VOICE_INSTRUCTIONS"),
        "voice_instructions_file": env_default(
            "PR_WATCH_VOICE_INSTRUCTIONS_FILE", str(DEFAULT_VOICE_INSTRUCTIONS_FILE)
        ),
        "hook": env_default("PR_WATCH_HOOK"),
        "provider": env_default("PR_WATCH_PROVIDER", "opencode"),
        "model": env_default("PR_WATCH_REVIEW_MODEL"),
        "escalation_model": env_default("PR_WATCH_REVIEW_ESCALATION_MODEL"),
        "post_mode": env_default("PR_WATCH_REVIEW_POST_MODE", "auto"),
        "inline_comments": env_default("PR_WATCH_REVIEW_INLINE_COMMENTS", "true"),
        "state_dir": env_default("PR_WATCH_STATE_DIR", str(default_state_dir("review-requests"))),
        "timeout_seconds": env_default("PR_WATCH_REVIEW_TIMEOUT"),
        "timeout_minutes": env_default("PR_WATCH_REVIEW_TIMEOUT_MINUTES"),
        "jitter_seconds": env_default("PR_WATCH_REVIEW_JITTER"),
        "jitter_minutes": env_default("PR_WATCH_REVIEW_JITTER_MINUTES"),
        "limit": env_default("PR_WATCH_LIMIT", "30"),
        "max_dispatches": env_default("PR_WATCH_MAX_DISPATCHES", "1"),
        "blocklists": {},
    }
    value_options = {
        "--repo": "repository", "--org": "organization", "--user": "user",
        "--review-requested": "review_requested", "--search-query": "search_query",
        "--instructions": "instructions", "--instructions-file": "instructions_file",
        "--voice-instructions": "voice_instructions_inline",
        "--voice-instructions-file": "voice_instructions_file",
        "--hook": "hook", "--provider": "provider",
        "--model": "model",
        "--escalation-model": "escalation_model",
        "--post-mode": "post_mode",
        "--state-dir": "state_dir", "--timeout": "timeout_seconds",
        "--timeout-minutes": "timeout_minutes", "--jitter": "jitter_seconds",
        "--jitter-minutes": "jitter_minutes", "--limit": "limit",
        "--max-dispatches": "max_dispatches",
    }
    cli_blocklists = {"organizations": [], "users": [], "repositories": []}
    cli_scope = ""
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("-h", "--help"):
            print(USAGE, end="")
            raise SystemExit(0)
        if arg == "--no-review-requested":
            config["review_requested"] = ""
            i += 1
            continue
        if arg in {"--required-checks", "--no-required-checks"}:
            config["required_checks"] = arg == "--required-checks"
            i += 1
            continue
        blocklist_option = {
            "--block-org": "organizations",
            "--block-user": "users",
            "--block-repo": "repositories",
        }.get(arg)
        if blocklist_option is not None:
            if i + 1 >= len(argv):
                print(f"missing value for {arg}", file=sys.stderr)
                raise SystemExit(2)
            cli_blocklists[blocklist_option].append(argv[i + 1])
            i += 2
            continue
        if arg == "--all-repositories":
            if cli_scope:
                print("--all-repositories cannot be combined with --repo, --org, or --user.", file=sys.stderr)
                raise SystemExit(2)
            if any(config[name] for name in ("repository", "organization", "user")):
                print("--all-repositories conflicts with configured PR_WATCH_* scope.", file=sys.stderr)
                raise SystemExit(2)
            cli_scope = arg
            config["all_repositories"] = True
            config["repository"] = config["organization"] = config["user"] = ""
            i += 1
            continue
        key = value_options.get(arg)
        if key is None:
            print(f"Unknown option: {arg}", file=sys.stderr)
            print(USAGE, end="", file=sys.stderr)
            raise SystemExit(2)
        if i + 1 >= len(argv):
            print(f"missing value for {arg}", file=sys.stderr)
            raise SystemExit(2)
        if arg in {"--repo", "--org", "--user"}:
            if cli_scope and cli_scope != arg:
                print("Specify at most one scope: --repo, --org, or --user.", file=sys.stderr)
                raise SystemExit(2)
            cli_scope = arg
        config[key] = argv[i + 1]
        if arg == "--repo":
            config["organization"] = config["user"] = ""
        elif arg == "--org":
            config["repository"] = config["user"] = ""
        elif arg == "--user":
            config["repository"] = config["organization"] = ""
        elif arg == "--timeout":
            config["timeout_minutes"] = ""
        elif arg == "--timeout-minutes":
            config["timeout_seconds"] = ""
        elif arg == "--jitter":
            config["jitter_minutes"] = ""
        elif arg == "--jitter-minutes":
            config["jitter_seconds"] = ""
        i += 2
    try:
        config["blocklists"] = parse_blocklists(
            organizations=cli_blocklists["organizations"],
            users=cli_blocklists["users"],
            repositories=cli_blocklists["repositories"],
        )
    except ValueError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(2)
    instructions_file = str(config["instructions_file"])
    try:
        config["instructions"] = compose_task_instructions(
            str(config["instructions"]),
            instructions_file,
            "Review for correctness, security, regressions, and missing tests.",
        )
    except (OSError, UnicodeError):
        print(f"Instructions file is not readable: {instructions_file}", file=sys.stderr)
        raise SystemExit(2)
    voice_instructions_file = str(config["voice_instructions_file"])
    try:
        config["voice_instructions"] = compose_voice_instructions(
            voice_instructions_file, str(config["voice_instructions_inline"])
        )
    except (OSError, UnicodeError):
        print(f"Voice instructions file is not readable: {voice_instructions_file}", file=sys.stderr)
        raise SystemExit(2)
    scopes = [config["repository"], config["organization"], config["user"]]
    scope_count = sum(bool(scope) for scope in scopes)
    if bool(config["all_repositories"]) and scope_count:
        print("--all-repositories cannot be combined with a configured scope.", file=sys.stderr)
        raise SystemExit(2)
    if not config["all_repositories"] and scope_count != 1:
        print("Specify exactly one scope: --repo, --org, or --user (or use --all-repositories explicitly).", file=sys.stderr)
        raise SystemExit(2)
    provider = str(config["provider"])
    try:
        from cao_env import map_provider

        map_provider(provider)
    except ValueError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(2)
    if config["post_mode"] not in {"auto", "approval"}:
        print("Unsupported post mode: expected auto or approval.", file=sys.stderr)
        raise SystemExit(2)
    if config["inline_comments"] not in {"true", "false"}:
        print("PR_WATCH_REVIEW_INLINE_COMMENTS must be true or false.", file=sys.stderr)
        raise SystemExit(2)
    required_checks = config["required_checks"]
    if not isinstance(required_checks, bool):
        normalized_required_checks = str(required_checks).lower()
        if normalized_required_checks not in {"true", "false"}:
            print("PR_WATCH_REQUIRED_CHECKS must be true or false.", file=sys.stderr)
            raise SystemExit(2)
        config["required_checks"] = normalized_required_checks == "true"
    limit = str(config["limit"])
    if not re.fullmatch(r"[1-9][0-9]*", limit):
        print("--limit must be a positive integer.", file=sys.stderr)
        raise SystemExit(2)
    max_dispatches = str(config["max_dispatches"])
    if not re.fullmatch(r"[1-9][0-9]*", max_dispatches):
        print("--max-dispatches must be a positive integer.", file=sys.stderr)
        raise SystemExit(2)
    config["timeout"] = parse_duration(config["timeout_minutes"], config["timeout_seconds"], 35791394, 2147483647, "--timeout", minute_label="--timeout-minutes")
    config["jitter"] = parse_duration(config["jitter_minutes"], config["jitter_seconds"], 546, 32767, "--jitter", minute_label="--jitter-minutes")
    try:
        config["hook"] = resolve_notification_hook(str(config["hook"]), env=env, root=cao_root())
        notification_environment = {**env, "PR_WATCH_HOOK": str(config["hook"])}
        config["notification_methods"] = ",".join(resolve_notification_methods(env=notification_environment, root=cao_root()))
    except ValueError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(2)
    config["limit"] = int(limit)
    config["max_dispatches"] = int(max_dispatches)
    return config


def normalize_integer(value: str) -> int:
    return int(value.lstrip("0") or "0", 10)


def parse_duration(minutes: object, seconds: object, max_minutes: int, max_seconds: int, label: str, *, minute_label: str) -> int:
    minute_text, second_text = str(minutes), str(seconds)
    if minute_text:
        if not re.fullmatch(r"[0-9]+", minute_text):
            print(f"{minute_label} must be a non-negative integer.", file=sys.stderr)
            raise SystemExit(2)
        value = normalize_integer(minute_text)
        if value > max_minutes:
            print(f"{minute_label} must not exceed {max_minutes} minutes.", file=sys.stderr)
            raise SystemExit(2)
        result = value * 60
    elif second_text:
        if not re.fullmatch(r"[0-9]+", second_text):
            print(f"{label} must be a non-negative integer.", file=sys.stderr)
            raise SystemExit(2)
        result = normalize_integer(second_text)
    else:
        result = 0
    if result > max_seconds:
        print(f"{label} must not exceed {max_seconds} seconds.", file=sys.stderr)
        raise SystemExit(2)
    return result


class ReviewRequestWatcher(PollingWatcher):
    def __init__(self, config: dict[str, object]):
        super().__init__(
            config,
            watcher_type="review-request",
            event_namespace="review",
            identity_file="dispatched-prs",
            policy_hash_value=policy_hash(
                profile="pr-watch-reviewer",
                instructions=compose_instruction_text(
                    str(config["instructions"]), str(config.get("voice_instructions", ""))
                ),
                provider=str(config["provider"]),
                model=str(config.get("model", "")).strip(),
                escalation_model=str(config.get("escalation_model", "")).strip(),
                reviewer=str(config.get("direct_reviewer", "")).strip().lower(),
                post_mode=str(config["post_mode"]),
                inline_comments=str(config.get("inline_comments", "true")),
                notification_hook=str(config.get("hook", "")),
                notification_methods=str(config.get("notification_methods", "")),
            ),
        )
        self.repository = str(config["repository"])
        self.organization = str(config["organization"])
        self.user = str(config["user"])

    def set_policy_hash(self, direct_reviewer: str) -> None:
        self.policy_hash = policy_hash(
            profile="pr-watch-reviewer",
            instructions=compose_instruction_text(
                str(self.config["instructions"]), str(self.config.get("voice_instructions", ""))
            ),
            provider=str(self.config["provider"]),
            model=str(self.config.get("model", "")).strip(),
            escalation_model=str(self.config.get("escalation_model", "")).strip(),
            reviewer=direct_reviewer.strip().lower(),
            post_mode=str(self.config["post_mode"]),
            inline_comments=str(self.config.get("inline_comments", "true")),
            notification_hook=str(self.config.get("hook", "")),
            notification_methods=str(self.config.get("notification_methods", "")),
        )

    def search_args(self) -> list[str]:
        args = ["gh", "search", "prs", "--state", "open", "--json", "url", "--jq", ".[].url", "--limit", str(self.config["limit"])]
        if self.config["review_requested"]:
            args += ["--review-requested", str(self.config["review_requested"])]
        if self.repository:
            args += ["--repo", self.repository]
        elif self.organization:
            args += ["--owner", self.organization]
        elif self.user:
            args += ["--owner", self.user]
        query_parts = blocklist_qualifiers(cast(dict[str, list[str]], self.config.get("blocklists", {})))
        if self.config["search_query"]:
            query_parts.extend(shlex.split(str(self.config["search_query"])))
        if query_parts:
            args += ["--", *query_parts]
        return args

    def direct_reviewer_login(self) -> tuple[bool, str, str]:
        if self.config["review_requested"] != "@me":
            return True, "", ""
        return self.authenticated_viewer_login()

    def authenticated_viewer_login(self) -> tuple[bool, str, str]:
        result = self.run_command(["gh", "api", "user"], capture=True)
        if result.returncode:
            return False, "", result.stderr.strip() or "Could not resolve authenticated GitHub login"
        try:
            return True, authenticated_login(result.stdout), ""
        except SafetyError as error:
            return False, "", str(error)

    def current_head_review(
        self, pr_url: str, viewer_login: str
    ) -> tuple[bool, str, bool, str]:
        result = self.run_command(
            ["gh", "pr", "view", pr_url, "--json", "headRefOid,reviews"],
            capture=True,
        )
        if result.returncode:
            return False, "", False, result.stderr.strip() or "Could not read pull-request reviews"
        try:
            details = json.loads(result.stdout)
        except (TypeError, json.JSONDecodeError):
            return False, "", False, "GitHub returned invalid pull-request review JSON"
        if not isinstance(details, dict) or not isinstance(details.get("headRefOid"), str) or not details["headRefOid"]:
            return False, "", False, "GitHub returned malformed pull-request review data"
        reviews = details.get("reviews")
        if not isinstance(reviews, list):
            return False, "", False, "GitHub returned malformed pull-request review data"
        head_oid = details["headRefOid"]
        reviewed = False
        for review in reviews:
            if not isinstance(review, dict) or not isinstance(review.get("author"), dict):
                return False, "", False, "GitHub returned malformed pull-request review data"
            login = review["author"].get("login")
            if not isinstance(login, str) or not login:
                return False, "", False, "GitHub returned malformed pull-request review data"
            if "commit" in review:
                commit = review["commit"]
                commit_oid = commit.get("oid") if isinstance(commit, dict) else None
            else:
                commit_oid = review.get("commitOid")
            if not isinstance(commit_oid, str) or not commit_oid:
                return False, "", False, "GitHub returned malformed pull-request review data"
            if (
                login.casefold() == viewer_login.casefold()
                and commit_oid == head_oid
            ):
                reviewed = True
                break
        return True, head_oid, reviewed, ""

    def directly_requested(self, pr_url: str, login: str) -> tuple[bool, bool, str]:
        try:
            endpoint = requested_reviewers_endpoint(pr_url)
        except SafetyError as error:
            return False, False, str(error)
        result = self.run_command(["gh", "api", endpoint], capture=True)
        if result.returncode:
            return False, False, result.stderr.strip() or "Could not read requested reviewers"
        try:
            return True, direct_reviewer_requested(result.stdout, login), ""
        except SafetyError as error:
            return False, False, str(error)

    def wait_before_dispatch(self) -> int:
        delay = cast(int, self.config["timeout"])
        jitter = cast(int, self.config["jitter"])
        if jitter:
            delay += random.SystemRandom().randint(0, jitter)
        if delay:
            print(f"Waiting {delay} seconds before dispatching a PR review.", file=sys.stderr)
            result = self.run_command(["sleep", str(delay)])
            if result.returncode:
                raise subprocess.CalledProcessError(result.returncode, ["sleep", str(delay)])
        return delay

    def required_checks_pass(self, pr_url: str) -> tuple[bool, bool, str]:
        result = self.run_command(
            ["gh", "pr", "checks", pr_url, "--required", "--json", "bucket"],
            capture=True,
        )
        if any(
            message in result.stderr
            for message in ("no checks reported on", "no required checks reported on")
        ):
            return True, True, ""
        if result.returncode:
            error = result.stderr.strip() or "Could not read required CI checks"
            return False, False, error
        try:
            checks = json.loads(result.stdout)
        except (TypeError, json.JSONDecodeError):
            checks = None
        if isinstance(checks, list):
            satisfied = all(
                isinstance(check, dict) and check.get("bucket") in {"pass", "skipping"}
                for check in checks
            )
            return True, satisfied, "" if satisfied else "Required CI checks have not passed"
        error = result.stderr.strip() or "Could not read required CI checks"
        return False, False, error

    def dispatch_once(self) -> bool:
        search_args = self.search_args()
        ok, pr_urls, error = self.gh_text(search_args)
        if not ok:
            self.write_heartbeat("failure", error)
            self.record_event("failed", "", "", error)
            return False
        ok, direct_login, error = self.direct_reviewer_login()
        if not ok:
            self.write_heartbeat("failure", error)
            self.record_event("failed", "", "", error)
            return False
        viewer_login = direct_login
        self.set_policy_hash(direct_login)
        if not viewer_login:
            ok, viewer_login, error = self.authenticated_viewer_login()
            if not ok:
                self.write_heartbeat("failure", error)
                self.record_event("failed", "", "", error)
                return False
        dispatched = 0
        for pr_url in pr_urls.splitlines():
            if dispatched >= cast(int, self.config["max_dispatches"]):
                break
            if not pr_url:
                continue
            if direct_login:
                ok, requested, error = self.directly_requested(pr_url, direct_login)
                if not ok:
                    self.write_heartbeat("failure", error)
                    self.record_event("failed", pr_url, "", error)
                    return False
                if not requested:
                    self.record_event("skipped", pr_url, "", "Review is requested from a team, not directly from @me")
                    continue
            ok, head_oid, error = self.gh_text(["gh", "pr", "view", pr_url, "--json", "headRefOid", "--jq", ".headRefOid"])
            if not ok:
                self.write_heartbeat("failure", error)
                self.record_event("failed", pr_url, "", error)
                return False
            if self.already_dispatched(pr_url, head_oid):
                continue
            waited = self.wait_before_dispatch()
            if waited:
                ok, refreshed, error = self.gh_text(search_args)
                if not ok:
                    self.write_heartbeat("failure", error)
                    self.record_event("failed", pr_url, head_oid, error)
                    return False
                if pr_url not in refreshed.splitlines():
                    self.record_event("skipped", pr_url, head_oid, "Review is no longer requested")
                    continue
                ok, head_oid, error = self.gh_text(["gh", "pr", "view", pr_url, "--json", "headRefOid", "--jq", ".headRefOid"])
                if not ok:
                    self.write_heartbeat("failure", error)
                    self.record_event("failed", pr_url, "", error)
                    return False
                if self.already_dispatched(pr_url, head_oid):
                    continue
            if cast(bool, self.config["required_checks"]):
                ok, checks_passed, error = self.required_checks_pass(pr_url)
                if not ok:
                    self.write_heartbeat("failure", error)
                    self.record_event("failed", pr_url, head_oid, error)
                    return False
                if not checks_passed:
                    self.record_event("skipped", pr_url, head_oid, error)
                    continue
                ok, checked_head_oid, error = self.gh_text(
                    ["gh", "pr", "view", pr_url, "--json", "headRefOid", "--jq", ".headRefOid"]
                )
                if not ok:
                    self.write_heartbeat("failure", error)
                    self.record_event("failed", pr_url, head_oid, error)
                    return False
                if checked_head_oid != head_oid:
                    self.record_event("skipped", pr_url, head_oid, "Head changed while checking required CI checks")
                    continue
            if direct_login:
                ok, requested, error = self.directly_requested(pr_url, direct_login)
                if not ok:
                    self.write_heartbeat("failure", error)
                    self.record_event("failed", pr_url, head_oid, error)
                    return False
                if not requested:
                    self.record_event("skipped", pr_url, head_oid, "Direct @me review request was removed before dispatch")
                    continue
            ok, reviewed_head_oid, reviewed, error = self.current_head_review(pr_url, viewer_login)
            if not ok:
                self.write_heartbeat("failure", error)
                self.record_event("failed", pr_url, head_oid, error)
                return False
            if reviewed_head_oid != head_oid:
                self.record_event("skipped", pr_url, head_oid, "Head changed before checking existing review")
                continue
            if reviewed:
                self.record_event("skipped", pr_url, head_oid, "Authenticated user already reviewed the current head")
                continue
            self.record_event("discovered", pr_url, head_oid)
            dispatch_args = [
                "--pr", pr_url,
                "--instructions", str(self.config["instructions"]),
                "--voice-instructions",
                str(self.config.get("voice_instructions_inline", "")),
                "--voice-instructions-file",
                str(self.config.get("voice_instructions_file", DEFAULT_VOICE_INSTRUCTIONS_FILE)),
                "--provider", str(self.config["provider"]),
                "--model", str(self.config["model"]),
                "--escalation-model", str(self.config["escalation_model"]),
                "--post-mode", str(self.config["post_mode"]),
                "--state-dir", str(self.state_dir),
                "--head-oid", head_oid,
            ]
            if self.config["hook"]:
                dispatch_args += ["--hook", str(self.config["hook"])]
            if direct_login:
                dispatch_args += ["--direct-reviewer", direct_login]
            if self.config["all_repositories"]:
                dispatch_args += ["--all-repositories"]
            elif self.repository:
                dispatch_args += ["--repo", self.repository]
            elif self.organization:
                dispatch_args += ["--org", self.organization]
            else:
                dispatch_args += ["--user", self.user]
            self.announce_dispatch("review", pr_url)
            dispatch_environment = dict(os.environ)
            for name in (
                "PR_WATCH_INSTRUCTIONS",
                "PR_WATCH_INSTRUCTIONS_FILE",
                "PR_WATCH_VOICE_INSTRUCTIONS",
                "PR_WATCH_VOICE_INSTRUCTIONS_FILE",
                "PR_WATCH_REVIEW_MODEL",
                "PR_WATCH_REVIEW_ESCALATION_MODEL",
            ):
                dispatch_environment.pop(name, None)
            result = self.run_command(
                [str(cao_root() / "scripts" / "dispatch-review.sh")] + dispatch_args,
                env=dispatch_environment,
            )
            if result.returncode == 75:
                self.record_event("skipped", pr_url, head_oid, "Hourly review dispatch budget exhausted")
                break
            if result.returncode:
                self.write_heartbeat("failure", f"Review dispatch failed for {pr_url}")
                return False
            self.mark_dispatched(pr_url, head_oid)
            dispatched += 1
        self.write_heartbeat("success")
        return True

def main(argv: list[str]) -> int:
    try:
        config = parse_args(argv)
        assert config is not None
        return ReviewRequestWatcher(config).run()
    except subprocess.CalledProcessError as error:
        return error.returncode or 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

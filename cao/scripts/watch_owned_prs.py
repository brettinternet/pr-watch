#!/usr/bin/env python3
"""Discover the authenticated user's open PRs and dispatch one babysitter each."""

from __future__ import annotations
import json
import os
import re
import sys
from pathlib import Path
from typing import cast

from cao_env import cao_root, default_state_dir, map_provider, resolve_notification_hook, resolve_notification_methods
from instruction_policy import (
    DEFAULT_VOICE_INSTRUCTIONS_FILE,
    compose_instruction_text,
    compose_task_instructions,
    compose_voice_instructions,
    policy_hash,
)
from watch_review_requests import env_default
from reap_sessions import live_pr_urls
from watcher_runtime import PollingWatcher, blocklist_qualifiers, parse_blocklists


USAGE = """Usage: scripts/watch-owned-prs.sh [--repo OWNER/REPO | --org ORG | --user USER] [options]

Finds open pull requests authored by the authenticated GitHub user and
dispatches one long-lived babysitter per PR and babysitting policy.

Scope (exactly one unless explicitly global):
  --repo OWNER/REPO          One repository (PR_WATCH_REPOSITORY)
  --org ORG                  Repositories owned by an organization (PR_WATCH_ORGANIZATION)
  --user USER                Repositories owned by a user (PR_WATCH_USER)
  --all-repositories         Explicit one-shot search across every accessible repository

Recurring discovery never permits an all-repositories search.

Options:
  --reviewer USER            Reviewer to request and await (PR_WATCH_BABYSIT_REVIEWER)
  --search-query QUERY       Additional GitHub search query (PR_WATCH_BABYSIT_SEARCH_QUERY)
  --block-org ORG            Exclude organization (repeatable; PR_WATCH_BLOCKED_ORGANIZATIONS)
  --block-user USER          Exclude PR author (repeatable; PR_WATCH_BLOCKED_USERS)
  --block-repo OWNER/REPO    Exclude repository (repeatable; PR_WATCH_BLOCKED_REPOSITORIES)
  --instructions TEXT        Additional babysitting instructions (PR_WATCH_BABYSIT_INSTRUCTIONS)
  --instructions-file PATH   Read shared babysitting instructions from a file (PR_WATCH_BABYSIT_INSTRUCTIONS_FILE)
  --voice-instructions TEXT  Additional voice instructions (PR_WATCH_VOICE_INSTRUCTIONS)
  --voice-instructions-file PATH Shared voice instructions (PR_WATCH_VOICE_INSTRUCTIONS_FILE)
  --hook PATH                Executable notification hook (PR_WATCH_HOOK)
  --provider NAME            opencode, claude, codex, or mock (PR_WATCH_PROVIDER; default: opencode)
  --model MODEL             Override the babysitter model (PR_WATCH_BABYSIT_MODEL; default: provider active model)
  --effort LEVEL            OpenCode babysitter effort variant (PR_WATCH_BABYSIT_EFFORT; requires --model)
  --escalation-model MODEL  Model for escalated consults (PR_WATCH_BABYSIT_ESCALATION_MODEL; default: escalation disabled)
  --escalation-effort LEVEL OpenCode consultant effort variant (PR_WATCH_BABYSIT_ESCALATION_EFFORT; requires --escalation-model)
  --state-dir PATH          Local state (default: cao/.pr-watch/owned-prs)
  --limit NUMBER           Maximum PRs per poll (PR_WATCH_LIMIT; default: 30)
  --max-dispatches NUMBER  Maximum new babysitters per poll (PR_WATCH_MAX_DISPATCHES; default: 1)
  -h, --help                 Show this help

The babysitter itself keeps working until CI and feedback are clear and, when
a reviewer is supplied, that exact reviewer approves. It never merges the PR.
CAO has no `omp` provider; use opencode, claude, codex, or mock.
"""


def parse_args(argv: list[str]) -> dict[str, object]:
    env = os.environ
    config: dict[str, object] = {
        "repository": env_default("PR_WATCH_REPOSITORY"),
        "organization": env_default("PR_WATCH_ORGANIZATION"),
        "user": env_default("PR_WATCH_USER"),
        "all_repositories": False,
        "reviewer": env_default("PR_WATCH_BABYSIT_REVIEWER"),
        "search_query": env.get("PR_WATCH_BABYSIT_SEARCH_QUERY", ""),
        "instructions": env_default("PR_WATCH_BABYSIT_INSTRUCTIONS"),
        "instructions_file": env_default("PR_WATCH_BABYSIT_INSTRUCTIONS_FILE"),
        "voice_instructions_inline": env_default("PR_WATCH_VOICE_INSTRUCTIONS"),
        "voice_instructions_file": env_default(
            "PR_WATCH_VOICE_INSTRUCTIONS_FILE", str(DEFAULT_VOICE_INSTRUCTIONS_FILE)
        ),
        "hook": env_default("PR_WATCH_HOOK"),
        "provider": env_default("PR_WATCH_PROVIDER", "opencode"),
        "model": env_default("PR_WATCH_BABYSIT_MODEL"),
        "effort": env_default("PR_WATCH_BABYSIT_EFFORT"),
        "escalation_model": env_default("PR_WATCH_BABYSIT_ESCALATION_MODEL"),
        "escalation_effort": env_default("PR_WATCH_BABYSIT_ESCALATION_EFFORT"),
        "state_dir": env_default("PR_WATCH_BABYSIT_STATE_DIR", str(default_state_dir("owned-prs"))),
        "limit": env_default("PR_WATCH_LIMIT", "30"),
        "max_dispatches": env_default("PR_WATCH_MAX_DISPATCHES", "1"),
    }
    cli_blocklists = {"organizations": [], "users": [], "repositories": []}
    value_options = {
        "--repo": "repository",
        "--org": "organization",
        "--user": "user",
        "--reviewer": "reviewer",
        "--search-query": "search_query",
        "--instructions": "instructions",
        "--instructions-file": "instructions_file",
        "--voice-instructions": "voice_instructions_inline",
        "--voice-instructions-file": "voice_instructions_file",
        "--hook": "hook",
        "--provider": "provider",
        "--model": "model",
        "--effort": "effort",
        "--escalation-model": "escalation_model",
        "--escalation-effort": "escalation_effort",
        "--state-dir": "state_dir",
        "--limit": "limit",
        "--max-dispatches": "max_dispatches",
    }
    cli_scope = ""
    index = 0
    while index < len(argv):
        option = argv[index]
        if option in ("-h", "--help"):
            print(USAGE, end="")
            raise SystemExit(0)
        if option == "--all-repositories":
            if cli_scope:
                print("--all-repositories cannot be combined with --repo, --org, or --user.", file=sys.stderr)
                raise SystemExit(2)
            if any(config[name] for name in ("repository", "organization", "user")):
                print("--all-repositories conflicts with configured PR_WATCH_* scope.", file=sys.stderr)
                raise SystemExit(2)
            cli_scope = option
            config["all_repositories"] = True
            config["repository"] = config["organization"] = config["user"] = ""
            index += 1
            continue
        blocklist_option = {
            "--block-org": "organizations",
            "--block-user": "users",
            "--block-repo": "repositories",
        }.get(option)
        if blocklist_option is not None:
            if index + 1 >= len(argv):
                print(f"missing value for {option}", file=sys.stderr)
                raise SystemExit(2)
            cli_blocklists[blocklist_option].append(argv[index + 1])
            index += 2
            continue
        key = value_options.get(option)
        if key is None:
            print(f"Unknown option: {option}", file=sys.stderr)
            print(USAGE, end="", file=sys.stderr)
            raise SystemExit(2)
        if index + 1 >= len(argv):
            print(f"missing value for {option}", file=sys.stderr)
            raise SystemExit(2)
        if option in {"--repo", "--org", "--user"}:
            if cli_scope and cli_scope != option:
                print("Specify at most one scope: --repo, --org, or --user.", file=sys.stderr)
                raise SystemExit(2)
            cli_scope = option
        config[key] = argv[index + 1]
        if option == "--repo":
            config["organization"] = config["user"] = ""
        elif option == "--org":
            config["repository"] = config["user"] = ""
        elif option == "--user":
            config["repository"] = config["organization"] = ""
        index += 2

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
            "Keep CI green and address valid review feedback with minimal, tested fixes.",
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

    scope_count = sum(bool(scope) for scope in (config["repository"], config["organization"], config["user"]))
    if bool(config["all_repositories"]) and scope_count:
        print("--all-repositories cannot be combined with a configured scope.", file=sys.stderr)
        raise SystemExit(2)
    if not config["all_repositories"] and scope_count != 1:
        print("Specify exactly one scope: --repo, --org, or --user (or use --all-repositories explicitly).", file=sys.stderr)
        raise SystemExit(2)
    provider = str(config["provider"])
    try:
        map_provider(provider)
    except ValueError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(2)
    reviewer = str(config["reviewer"])
    if reviewer.startswith("@"):
        reviewer = reviewer[1:]
    if "@" in str(config["reviewer"]) and not reviewer:
        print("--reviewer must name a GitHub user.", file=sys.stderr)
        raise SystemExit(2)
    config["reviewer"] = reviewer
    try:
        config["hook"] = resolve_notification_hook(str(config["hook"]), env=env, root=cao_root())
        notification_environment = {**env, "PR_WATCH_HOOK": str(config["hook"])}
        config["notification_methods"] = ",".join(resolve_notification_methods(env=notification_environment, root=cao_root()))
    except ValueError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(2)
    for name, error in (("limit", "--limit must be a positive integer."), ("max_dispatches", "--max-dispatches must be a positive integer.")):
        if not re.fullmatch(r"[1-9][0-9]*", str(config[name])):
            print(error, file=sys.stderr)
            raise SystemExit(2)
        config[name] = int(str(config[name]))
    return config


class OwnedPRWatcher(PollingWatcher):
    def __init__(self, config: dict[str, object]):
        super().__init__(
            config,
            watcher_type="owned-prs",
            event_namespace="babysit",
            identity_file="babysat-prs",
            policy_hash_value=policy_hash(
                profile="pr-watch-babysitter",
                instructions=compose_instruction_text(
                    str(config["instructions"]), str(config.get("voice_instructions", ""))
                ),
                provider=str(config["provider"]),
                model=str(config.get("model", "")).strip(),
                effort=str(config.get("effort", "")).strip(),
                escalation_model=str(config.get("escalation_model", "")).strip(),
                escalation_effort=str(config.get("escalation_effort", "")).strip(),
                reviewer=str(config["reviewer"]),
                notification_hook=str(config.get("hook", "")),
                notification_methods=str(config.get("notification_methods", "")),
            ),
        )

    def search_args(self, viewer: str) -> list[str]:
        qualifiers = ["is:pr", "is:open", f"author:{viewer}"]
        if self.config["repository"]:
            qualifiers.append(f"repo:{self.config['repository']}")
        elif self.config["organization"]:
            qualifiers.append(f"org:{self.config['organization']}")
        elif self.config["user"]:
            qualifiers.append(f"user:{self.config['user']}")
        qualifiers.extend(blocklist_qualifiers(cast(dict[str, list[str]], self.config.get("blocklists", {}))))
        if self.config["search_query"]:
            qualifiers.append(str(self.config["search_query"]))
        query = """query($endCursor:String,$searchQuery:String!){
  search(query:$searchQuery,type:ISSUE,first:100,after:$endCursor){
    nodes{... on PullRequest{url}}
    pageInfo{hasNextPage endCursor}
  }
}"""
        args = [
            "gh",
            "api",
            "graphql",
            "--paginate",
            "-f",
            f"query={query}",
            "-f",
            f"searchQuery={' '.join(qualifiers)}",
            "--jq",
            ".data.search.nodes[].url",
        ]
        return args

    @staticmethod
    def candidate_error(details: dict[str, object], viewer: str) -> str:
        author = details.get("author")
        login = author.get("login") if isinstance(author, dict) else None
        if details.get("state") != "OPEN" or login != viewer:
            return "PR is not an open PR by the authenticated user"
        head_repository = details.get("headRepository")
        if not isinstance(head_repository, dict) or not head_repository.get("nameWithOwner"):
            return "PR head repository is unavailable"
        if not details.get("headRefName") or not details.get("headRefOid"):
            return "PR head ref is unavailable"
        return ""

    def dispatch_once(self) -> bool:
        ok, viewer, error = self.gh_text(["gh", "api", "user", "--jq", ".login"])
        if not ok or not viewer:
            message = error or "GitHub returned an empty authenticated-user login"
            self.write_heartbeat("failure", message)
            self.record_event("failed", "", error=message)
            return False
        ok, urls, error = self.gh_text(self.search_args(viewer))
        if not ok:
            self.write_heartbeat("failure", error)
            self.record_event("failed", "", error=error)
            return False
        try:
            live = live_pr_urls()
        except RuntimeError as error:
            self.write_heartbeat("failure", str(error))
            self.record_event("failed", "", error=str(error))
            return False
        dispatched = 0
        for pr_url in urls.splitlines()[: cast(int, self.config["limit"])]:
            if dispatched >= cast(int, self.config["max_dispatches"]):
                break
            if not pr_url:
                continue
            fields = "number,state,url,headRefOid,headRefName,headRepository,author,isDraft"
            ok, raw, error = self.gh_text(["gh", "pr", "view", pr_url, "--json", fields])
            if not ok:
                self.record_event("failed", pr_url, error=error)
                continue
            try:
                details = json.loads(raw)
            except json.JSONDecodeError:
                self.record_event("failed", pr_url, error="GitHub returned invalid PR detail JSON")
                continue
            candidate_error = self.candidate_error(details, viewer)
            head_oid = str(details.get("headRefOid") or "")
            if candidate_error:
                event = "skipped" if "authenticated user" in candidate_error else "blocked"
                self.record_event(event, pr_url, head_oid, candidate_error)
                continue
            if pr_url in live:
                self.record_event("skipped", pr_url, head_oid, "A babysitter session is still live for this PR")
                continue
            if self.already_dispatched(pr_url, head_oid):
                continue
            self.record_event("discovered", pr_url, head_oid)
            args = ["--pr", pr_url, "--reviewer", str(self.config["reviewer"]), "--instructions", str(self.config["instructions"]), "--voice-instructions", str(self.config.get("voice_instructions_inline", "")), "--voice-instructions-file", str(self.config.get("voice_instructions_file", DEFAULT_VOICE_INSTRUCTIONS_FILE)), "--provider", str(self.config["provider"]), "--model", str(self.config["model"]), "--effort", str(self.config["effort"]), "--escalation-model", str(self.config["escalation_model"]), "--escalation-effort", str(self.config["escalation_effort"]), "--state-dir", str(self.state_dir), "--head-oid", head_oid]
            if self.config["all_repositories"]:
                args.append("--all-repositories")
            elif self.config["repository"]:
                args += ["--repo", str(self.config["repository"])]
            elif self.config["organization"]:
                args += ["--org", str(self.config["organization"])]
            elif self.config["user"]:
                args += ["--user", str(self.config["user"])]
            if self.config["hook"]:
                args += ["--hook", str(self.config["hook"])]
            self.announce_dispatch("babysitter", pr_url)
            dispatch_environment = dict(os.environ)
            for name in ("PR_WATCH_BABYSIT_INSTRUCTIONS", "PR_WATCH_BABYSIT_INSTRUCTIONS_FILE", "PR_WATCH_VOICE_INSTRUCTIONS", "PR_WATCH_VOICE_INSTRUCTIONS_FILE", "PR_WATCH_BABYSIT_MODEL", "PR_WATCH_BABYSIT_EFFORT", "PR_WATCH_BABYSIT_ESCALATION_MODEL", "PR_WATCH_BABYSIT_ESCALATION_EFFORT"):
                dispatch_environment.pop(name, None)
            result = self.run_command([str(cao_root() / "scripts" / "dispatch-babysit.sh")] + args, env=dispatch_environment)
            if result.returncode:
                self.write_heartbeat("failure", f"Babysitter dispatch failed for {pr_url}")
                return False
            self.mark_dispatched(pr_url, head_oid)
            dispatched += 1
        self.write_heartbeat("success")
        return True

def main(argv: list[str]) -> int:
    try:
        return OwnedPRWatcher(parse_args(argv)).run()
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

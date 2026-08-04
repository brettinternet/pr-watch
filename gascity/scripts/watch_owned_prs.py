#!/usr/bin/env python3
"""Discover the authenticated user's open PRs and dispatch one babysitter each."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import cast

from instruction_policy import DEFAULT_VOICE_INSTRUCTIONS_FILE, read_voice_instructions
from watch_review_requests import env_default
from watcher_runtime import PollingWatcher, blocklist_qualifiers, parse_blocklists


USAGE = """Usage: gascity/scripts/watch-owned-prs.sh [--repo OWNER/REPO | --org ORG | --user USER] [options]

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
  --instructions-file PATH   Read additional instructions from a file
  --voice-instructions-file PATH Shared voice instructions (PR_WATCH_VOICE_INSTRUCTIONS_FILE)
  --hook PATH                Executable notification hook (PR_WATCH_HOOK)
  --provider NAME            claude, codex, or omp (PR_WATCH_PROVIDER; default: codex)
  --target AGENT             Override the provider's babysitter agent
  --state-dir PATH           Local state (default: .pr-watch/owned-prs)
  -h, --help                 Show this help

The babysitter itself keeps working until CI and feedback are clear and, when
a reviewer is supplied, that exact reviewer approves. It never merges the PR.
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
        "voice_instructions_file": env_default(
            "PR_WATCH_VOICE_INSTRUCTIONS_FILE", str(DEFAULT_VOICE_INSTRUCTIONS_FILE)
        ),
        "hook": env_default("PR_WATCH_HOOK"),
        "provider": env_default("PR_WATCH_PROVIDER", "codex"),
        "target": env_default("PR_WATCH_BABYSIT_TARGET"),
        "state_dir": env_default(
            "PR_WATCH_BABYSIT_STATE_DIR",
            os.path.join(env_default("GC_CITY", os.getcwd()), ".pr-watch", "owned-prs"),
        ),
        "blocklists": {},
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
        "--voice-instructions-file": "voice_instructions_file",
        "--hook": "hook",
        "--provider": "provider",
        "--target": "target",
        "--state-dir": "state_dir",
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
        elif option == "--instructions":
            config["instructions_file"] = ""
        elif option == "--instructions-file":
            config["instructions"] = ""
        index += 2

    if config["instructions"] and config["instructions_file"]:
        print("--instructions and --instructions-file cannot be used together.", file=sys.stderr)
        raise SystemExit(2)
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
    if instructions_file:
        path = Path(instructions_file)
        if not path.is_file() or not os.access(path, os.R_OK):
            print(f"Instructions file is not readable: {instructions_file}", file=sys.stderr)
            raise SystemExit(2)
        config["instructions"] = path.read_text().rstrip("\n")
    elif not config["instructions"]:
        config["instructions"] = "Keep CI green and address valid review feedback with minimal, tested fixes."
    voice_instructions_file = str(config["voice_instructions_file"])
    try:
        config["voice_instructions"] = read_voice_instructions(voice_instructions_file)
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
    if provider not in {"claude", "codex", "omp"}:
        print(f"Unsupported provider: {provider} (expected claude, codex, or omp).", file=sys.stderr)
        raise SystemExit(2)
    if not config["target"]:
        config["target"] = f"babysitter-{provider}"
    reviewer = str(config["reviewer"])
    if reviewer.startswith("@"):
        reviewer = reviewer[1:]
    if "@" in str(config["reviewer"]) and not reviewer:
        print("--reviewer must name a GitHub user.", file=sys.stderr)
        raise SystemExit(2)
    config["reviewer"] = reviewer
    hook = str(config["hook"])
    if hook and not (os.path.isfile(hook) and os.access(hook, os.X_OK)):
        print(f"Notification hook is not executable: {hook}", file=sys.stderr)
        raise SystemExit(2)
    return config


class OwnedPRWatcher(PollingWatcher):
    def __init__(self, config: dict[str, object]):
        super().__init__(
            config,
            watcher_type="owned-prs",
            event_namespace="babysit",
            identity_file="babysat-prs",
            policy_values=(
                str(config["reviewer"]),
                str(config["instructions"]),
                str(config.get("voice_instructions", "")),
                str(config["provider"]),
                str(config["target"]),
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
        for pr_url in urls.splitlines():
            if not pr_url or self.already_dispatched(pr_url):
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
            if candidate_error:
                event = "skipped" if "authenticated user" in candidate_error else "blocked"
                self.record_event(event, pr_url, str(details.get("headRefOid") or ""), candidate_error)
                continue
            head_oid = str(details.get("headRefOid") or "")
            self.record_event("discovered", pr_url, head_oid)
            args = [
                "--pr", pr_url,
                "--reviewer", str(self.config["reviewer"]),
                "--instructions", str(self.config["instructions"]),
                "--voice-instructions-file",
                str(self.config.get("voice_instructions_file", DEFAULT_VOICE_INSTRUCTIONS_FILE)),
                "--provider", str(self.config["provider"]),
                "--target", str(self.config["target"]),
                "--state-dir", str(self.state_dir),
                "--head-oid", head_oid,
            ]
            if self.config["hook"]:
                args += ["--hook", str(self.config["hook"])]
            city = env_default("GC_CITY", os.getcwd())
            self.announce_dispatch("babysitter", pr_url)

            result = self.run_command([os.path.join(city, "scripts", "dispatch-babysit.sh")] + args)
            if result.returncode:
                self.write_heartbeat("failure", f"Babysitter dispatch failed for {pr_url}")
                return False
            self.mark_dispatched(pr_url)
        self.write_heartbeat("success")
        return True

def main(argv: list[str]) -> int:
    try:
        return OwnedPRWatcher(parse_args(argv)).run()
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

#!/usr/bin/env python3
"""Poll GitHub for review-requested pull requests and dispatch reviews."""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import cast


USAGE = """Usage: scripts/watch-prs.sh (--repo OWNER/REPO | --org ORG | --user USER) [options]

Finds open pull requests matching the configured review-requested filter,
dispatches each head revision and review policy once to Gas City, and records
local dispatch state.

Scope (exactly one required):
  --repo OWNER/REPO         One repository (PR_WATCH_REPOSITORY)
  --org ORG                 Repositories owned by an organization (PR_WATCH_ORGANIZATION)
  --user USER               Repositories owned by a user (PR_WATCH_USER)

Options:
  --review-requested USER   Filter by requested reviewer (PR_WATCH_REVIEW_REQUESTED; default: @me)
  --no-review-requested     Do not filter by requested reviewer
  --search-query QUERY      Additional GitHub search query (PR_WATCH_SEARCH_QUERY)
  --instructions TEXT       Additional review instructions (PR_WATCH_INSTRUCTIONS)
  --instructions-file PATH  Read additional review instructions from a file (PR_WATCH_INSTRUCTIONS_FILE)
  --hook PATH               Executable notification hook (PR_WATCH_HOOK)
  --provider NAME           claude, codex, or omp (PR_WATCH_PROVIDER; default: codex)
  --target AGENT            Override the selected provider's reviewer agent (PR_WATCH_TARGET)
  --state-dir PATH          Local dispatch state (PR_WATCH_STATE_DIR; default: .pr-watch)
  --timeout SECONDS         Wait before each new review dispatch, 0–2147483647 (PR_WATCH_REVIEW_TIMEOUT; default: 0)
  --timeout-minutes MINUTES Wait before each new review dispatch in minutes (PR_WATCH_REVIEW_TIMEOUT_MINUTES)
  --jitter SECONDS          Add a random 0–SECONDS delay, 0–32767 (PR_WATCH_REVIEW_JITTER; default: 0)
  --jitter-minutes MINUTES  Add a random 0–MINUTES delay (PR_WATCH_REVIEW_JITTER_MINUTES)
  --limit NUMBER            Maximum PRs per poll (PR_WATCH_LIMIT; default: 30)
  --watch                   Poll repeatedly (PR_WATCH_WATCH=1)
  --interval SECONDS        Poll interval when watching (PR_WATCH_INTERVAL; default: 300)
  --interval-minutes MINUTES Poll interval when watching in minutes (PR_WATCH_INTERVAL_MINUTES)
  -h, --help                Show this help

Use `task state:clear` to allow all currently matching PRs to be dispatched again.
"""


def env_default(name: str, default: str = "") -> str:
    """Implement Bash's ${VAR:-default} expansion."""
    return os.environ.get(name) or default


def timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compact_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def parse_args(argv: list[str]) -> dict[str, object] | None:
    env = os.environ
    config: dict[str, object] = {
        "repository": env_default("PR_WATCH_REPOSITORY"),
        "organization": env_default("PR_WATCH_ORGANIZATION"),
        "user": env_default("PR_WATCH_USER"),
        "review_requested": env.get("PR_WATCH_REVIEW_REQUESTED", "@me"),
        "search_query": env.get("PR_WATCH_SEARCH_QUERY", ""),
        "instructions": env_default("PR_WATCH_INSTRUCTIONS"),
        "instructions_file": env_default("PR_WATCH_INSTRUCTIONS_FILE"),
        "hook": env_default("PR_WATCH_HOOK"),
        "provider": env_default("PR_WATCH_PROVIDER", "codex"),
        "target": env_default("PR_WATCH_TARGET"),
        "state_dir": env_default("PR_WATCH_STATE_DIR", os.path.join(env_default("GC_CITY", os.getcwd()), ".pr-watch")),
        "timeout_seconds": env_default("PR_WATCH_REVIEW_TIMEOUT"),
        "timeout_minutes": env_default("PR_WATCH_REVIEW_TIMEOUT_MINUTES"),
        "jitter_seconds": env_default("PR_WATCH_REVIEW_JITTER"),
        "jitter_minutes": env_default("PR_WATCH_REVIEW_JITTER_MINUTES"),
        "limit": env_default("PR_WATCH_LIMIT", "30"),
        "watch": env_default("PR_WATCH_WATCH", "0"),
        "interval_seconds": env_default("PR_WATCH_INTERVAL"),
        "interval_minutes": env_default("PR_WATCH_INTERVAL_MINUTES"),
    }
    value_options = {
        "--repo": "repository", "--org": "organization", "--user": "user",
        "--review-requested": "review_requested", "--search-query": "search_query",
        "--instructions": "instructions", "--instructions-file": "instructions_file",
        "--hook": "hook", "--provider": "provider", "--target": "target",
        "--state-dir": "state_dir", "--timeout": "timeout_seconds",
        "--timeout-minutes": "timeout_minutes", "--jitter": "jitter_seconds",
        "--jitter-minutes": "jitter_minutes", "--limit": "limit",
        "--interval": "interval_seconds", "--interval-minutes": "interval_minutes",
    }
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("-h", "--help"):
            print(USAGE, end="")
            raise SystemExit(0)
        if arg == "--watch":
            config["watch"] = "1"
            i += 1
            continue
        if arg == "--no-review-requested":
            config["review_requested"] = ""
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
        config[key] = argv[i + 1]
        if arg == "--repo":
            config["organization"] = config["user"] = ""
        elif arg == "--org":
            config["repository"] = config["user"] = ""
        elif arg == "--user":
            config["repository"] = config["organization"] = ""
        elif arg == "--instructions":
            config["instructions_file"] = ""
        elif arg == "--instructions-file":
            config["instructions"] = ""
        elif arg == "--timeout":
            config["timeout_minutes"] = ""
        elif arg == "--timeout-minutes":
            config["timeout_seconds"] = ""
        elif arg == "--jitter":
            config["jitter_minutes"] = ""
        elif arg == "--jitter-minutes":
            config["jitter_seconds"] = ""
        elif arg == "--interval":
            config["interval_minutes"] = ""
        elif arg == "--interval-minutes":
            config["interval_seconds"] = ""
        i += 2
    if config["instructions"] and config["instructions_file"]:
        print("--instructions and --instructions-file cannot be used together.", file=sys.stderr)
        raise SystemExit(2)
    instructions_file = str(config["instructions_file"])
    if instructions_file:
        path = Path(instructions_file)
        if not path.is_file() or not os.access(path, os.R_OK):
            print(f"Instructions file is not readable: {instructions_file}", file=sys.stderr)
            raise SystemExit(2)
        config["instructions"] = path.read_text().rstrip("\n")
    elif not config["instructions"]:
        config["instructions"] = "Review for correctness, security, regressions, and missing tests."
    scopes = [config["repository"], config["organization"], config["user"]]
    if sum(bool(scope) for scope in scopes) != 1:
        print("Specify exactly one scope: --repo, --org, or --user.", file=sys.stderr)
        raise SystemExit(2)
    provider = str(config["provider"])
    if provider not in {"claude", "codex", "omp"}:
        print(f"Unsupported provider: {provider} (expected claude, codex, or omp).", file=sys.stderr)
        raise SystemExit(2)
    if not config["target"]:
        config["target"] = f"reviewer-{provider}"
    limit = str(config["limit"])
    if not re.fullmatch(r"[1-9][0-9]*", limit):
        print("--limit must be a positive integer.", file=sys.stderr)
        raise SystemExit(2)
    config["timeout"] = parse_duration(config["timeout_minutes"], config["timeout_seconds"], 35791394, 2147483647, "--timeout", minute_label="--timeout-minutes")
    config["jitter"] = parse_duration(config["jitter_minutes"], config["jitter_seconds"], 546, 32767, "--jitter", minute_label="--jitter-minutes")
    config["interval"] = parse_interval(config["interval_minutes"], config["interval_seconds"])
    hook = str(config["hook"])
    if hook and not (os.path.isfile(hook) and os.access(hook, os.X_OK)):
        print(f"Notification hook is not executable: {hook}", file=sys.stderr)
        raise SystemExit(2)
    config["limit"] = int(limit)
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


def parse_interval(minutes: object, seconds: object) -> int:
    minute_text, second_text = str(minutes), str(seconds)
    if minute_text:
        if not re.fullmatch(r"[0-9]+", minute_text):
            print("--interval-minutes must be a non-negative integer.", file=sys.stderr)
            raise SystemExit(2)
        value = normalize_integer(minute_text)
        if value > 35791394:
            print("--interval-minutes must not exceed 35791394 minutes.", file=sys.stderr)
            raise SystemExit(2)
        result = value * 60
    elif second_text:
        if not re.fullmatch(r"[1-9][0-9]*", second_text):
            print("--interval must be a positive integer.", file=sys.stderr)
            raise SystemExit(2)
        result = normalize_integer(second_text)
    else:
        result = 300
    if result < 1:
        print("--interval must be a positive integer.", file=sys.stderr)
        raise SystemExit(2)
    return result


class Watcher:
    def __init__(self, config: dict[str, object]):
        self.config = config
        self.repository = str(config["repository"])
        self.organization = str(config["organization"])
        self.user = str(config["user"])
        self.state_dir = Path(str(config["state_dir"]))
        self.state_file = self.state_dir / "dispatched-prs"
        self.heartbeat_file = self.state_dir / "heartbeat.json"
        self.events_file = self.state_dir / "events.jsonl"
        policy_input = "\0".join((str(config["instructions"]), str(config["provider"]), str(config["target"]))).encode()
        self.policy_hash = hashlib.sha256(policy_input).hexdigest()
        self.watch_lock = self.state_dir / "watch.lock"
        self.lock_owner: str | None = None

    def acquire_lock(self) -> None:
        pid = str(os.getpid())
        try:
            os.symlink(pid, self.watch_lock)
            self.lock_owner = pid
            return
        except OSError:
            pass
        try:
            owner = os.readlink(self.watch_lock)
        except OSError:
            owner = ""
        if re.fullmatch(r"[1-9][0-9]*", owner):
            try:
                os.kill(int(owner), 0)
            except OSError:
                pass
            else:
                print(f"Another PR watcher is already using {self.state_dir} (PID {owner}).", file=sys.stderr)
                raise SystemExit(1)
        try:
            os.unlink(self.watch_lock)
        except OSError:
            pass
        try:
            os.symlink(pid, self.watch_lock)
        except OSError:
            print(f"Another PR watcher acquired {self.state_dir} while removing a stale lock.", file=sys.stderr)
            raise SystemExit(1)
        self.lock_owner = pid

    def release_lock(self) -> None:
        if self.lock_owner is None:
            return
        try:
            if self.watch_lock.is_symlink() and os.readlink(self.watch_lock) == self.lock_owner:
                os.unlink(self.watch_lock)
        except OSError:
            pass

    def run_command(self, args: list[str], *, capture: bool = False, quiet: bool = False) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                args,
                text=True,
                capture_output=capture,
                stdout=subprocess.DEVNULL if quiet else None,
                stderr=subprocess.DEVNULL if quiet else None,
                check=False,
            )
        except FileNotFoundError as error:
            # Match a shell command-not-found status while keeping the caller's
            # normal failure/heartbeat handling intact.
            return subprocess.CompletedProcess(args, 127, "", str(error))

    def write_heartbeat(self, status: str, error: str = "") -> None:
        record = {"timestamp": timestamp(), "status": status,
                  "scope": {"repo": self.repository, "org": self.organization, "user": self.user},
                  "error": error or ""}
        fd, name = tempfile.mkstemp(prefix=".heartbeat.", dir=self.state_dir)
        try:
            with os.fdopen(fd, "w") as stream:
                stream.write(compact_json(record) + "\n")
            os.replace(name, self.heartbeat_file)
        finally:
            try: os.unlink(name)
            except OSError: pass

    def record_event(self, event: str, pr_url: str, head_oid: str = "", error: str = "") -> None:
        record = {"timestamp": timestamp(), "event": event, "pr_url": pr_url,
                  "head_oid": head_oid, "policy_hash": self.policy_hash, "error": error or ""}
        with self.events_file.open("a") as stream:
            stream.write(compact_json(record) + "\n")
        self.run_command(["gc", "event", "emit", f"review.{event}", "--subject", pr_url, "--payload", compact_json(record)], quiet=True)

    def search_args(self) -> list[str]:
        args = ["gh", "search", "prs", "--state", "open", "--json", "url", "--jq", ".[].url", "--limit", str(self.config["limit"])]
        if self.config["review_requested"]:
            args += ["--review-requested", str(self.config["review_requested"])]
        if self.repository:
            args += ["--repo", self.repository]
        elif self.organization:
            args += ["--owner", self.organization]
        else:
            args += ["--owner", self.user]
        if self.config["search_query"]:
            args += ["--", str(self.config["search_query"])]
        return args

    def already_dispatched(self, pr_url: str, head_oid: str) -> bool:
        key = f"{pr_url}\t{head_oid}\t{self.policy_hash}"
        try:
            if any(line.rstrip("\n") == key for line in self.state_file.open()):
                return True
        except FileNotFoundError:
            pass
        dispatches = self.state_dir / "dispatches.jsonl"
        try:
            for line in dispatches.open():
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if item.get("pr_url") == pr_url and item.get("head_oid") == head_oid and item.get("policy_hash") == self.policy_hash:
                    return True
        except FileNotFoundError:
            pass
        return False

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

    def gh_text(self, args: list[str]) -> tuple[bool, str, str]:
        result = self.run_command(args, capture=True)
        return result.returncode == 0, result.stdout.rstrip("\n"), result.stderr

    def dispatch_once(self) -> bool:
        search_args = self.search_args()
        ok, pr_urls, error = self.gh_text(search_args)
        if not ok:
            self.write_heartbeat("failure", error)
            self.record_event("failed", "", "", error)
            return False
        for pr_url in pr_urls.splitlines():
            if not pr_url:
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
            self.record_event("discovered", pr_url, head_oid)
            dispatch_args = ["--pr", pr_url, "--instructions", str(self.config["instructions"]),
                             "--provider", str(self.config["provider"]), "--target", str(self.config["target"]),
                             "--state-dir", str(self.state_dir), "--head-oid", head_oid]
            if self.config["hook"]:
                dispatch_args += ["--hook", str(self.config["hook"])]
            city = env_default("GC_CITY", os.getcwd())
            result = self.run_command([os.path.join(city, "scripts", "dispatch-review.sh")] + dispatch_args)
            if result.returncode:
                self.write_heartbeat("failure", f"Review dispatch failed for {pr_url}")
                return False
            with self.state_file.open("a") as stream:
                stream.write(f"{pr_url}\t{head_oid}\t{self.policy_hash}\n")
        self.write_heartbeat("success")
        return True

    def run(self) -> int:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.acquire_lock()
        self.state_file.touch()
        try:
            if str(self.config["watch"]) != "1":
                return 0 if self.dispatch_once() else 1
            while True:
                if not self.dispatch_once():
                    print(f"PR watch poll failed; retrying in {self.config['interval']} seconds.", file=sys.stderr)
                result = self.run_command(["sleep", str(self.config["interval"])])
                if result.returncode:
                    return result.returncode
        finally:
            self.release_lock()


def main(argv: list[str]) -> int:
    try:
        config = parse_args(argv)
        assert config is not None
        return Watcher(config).run()
    except subprocess.CalledProcessError as error:
        return error.returncode or 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

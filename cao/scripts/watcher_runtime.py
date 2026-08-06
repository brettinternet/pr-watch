"""Shared process runtime for PR Watch discovery loops."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path


def timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compact_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


GITHUB_IDENTIFIER = re.compile(r"^[A-Za-z0-9_.-]+$")
BLOCKLIST_ENV_VARS = {
    "organizations": "PR_WATCH_BLOCKED_ORGANIZATIONS",
    "users": "PR_WATCH_BLOCKED_USERS",
    "repositories": "PR_WATCH_BLOCKED_REPOSITORIES",
}


def parse_blocklists(
    env: Mapping[str, str] | None = None,
    *,
    organizations: Iterable[str] = (),
    users: Iterable[str] = (),
    repositories: Iterable[str] = (),
) -> dict[str, list[str]]:
    """Parse and validate shared search blocklists from env and CLI values."""
    values = os.environ if env is None else env
    result: dict[str, list[str]] = {key: [] for key in BLOCKLIST_ENV_VARS}
    cli_values = {"organizations": organizations, "users": users, "repositories": repositories}
    for kind, env_name in BLOCKLIST_ENV_VARS.items():
        entries = list(str(values.get(env_name, "")).split()) + [str(item) for item in cli_values[kind]]
        for entry in entries:
            if kind == "repositories":
                parts = entry.split("/")
                valid = len(parts) == 2 and all(GITHUB_IDENTIFIER.fullmatch(part) for part in parts)
            else:
                valid = bool(GITHUB_IDENTIFIER.fullmatch(entry))
            if not valid:
                label = {
                    "organizations": "--block-org / PR_WATCH_BLOCKED_ORGANIZATIONS",
                    "users": "--block-user / PR_WATCH_BLOCKED_USERS",
                    "repositories": "--block-repo / PR_WATCH_BLOCKED_REPOSITORIES",
                }[kind]
                expected = "OWNER/REPO" if kind == "repositories" else "a GitHub owner identifier"
                raise ValueError(f"{label} contains invalid value {entry!r}; expected {expected}.")
            if not any(item.lower() == entry.lower() for item in result[kind]):
                result[kind].append(entry)
    return result


def blocklist_qualifiers(blocklists: Mapping[str, Iterable[str]]) -> list[str]:
    """Compile blocklists into GitHub search exclusions."""
    qualifiers: list[str] = []
    for item in blocklists.get("organizations", ()):
        qualifiers.append(f"-org:{item}")
    for item in blocklists.get("users", ()):
        qualifiers.append(f"-author:{item}")
    for item in blocklists.get("repositories", ()):
        qualifiers.append(f"-repo:{item}")
    return qualifiers


class PollingWatcher(ABC):
    """Own locking, durable evidence, and deduplication for one discovery run."""

    def __init__(
        self,
        config: dict[str, object],
        *,
        watcher_type: str,
        event_namespace: str,
        identity_file: str,
        policy_hash_value: str,
    ) -> None:
        self.config = config
        self.watcher_type = watcher_type
        self.event_namespace = event_namespace
        self.state_dir = Path(str(config["state_dir"]))
        self.state_file = self.state_dir / identity_file
        self.heartbeat_file = self.state_dir / "heartbeat.json"
        self.events_file = self.state_dir / "events.jsonl"
        self.watch_lock = self.state_dir / "watch.lock"
        self.lock_owner: str | None = None
        self.policy_hash = policy_hash_value

    def run_command(
        self,
        args: list[str],
        *,
        capture: bool = False,
        quiet: bool = False,
        env: Mapping[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                args,
                text=True,
                capture_output=capture,
                stdout=subprocess.DEVNULL if quiet else None,
                stderr=subprocess.DEVNULL if quiet else None,
                check=False,
                env=env,
            )
        except FileNotFoundError as error:
            return subprocess.CompletedProcess(args, 127, "", str(error))

    def gh_text(self, args: list[str]) -> tuple[bool, str, str]:
        result = self.run_command(args, capture=True)
        return result.returncode == 0, result.stdout.rstrip("\n"), result.stderr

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
                print(
                    f"Another {self.watcher_type} watcher is already using {self.state_dir} (PID {owner}).",
                    file=sys.stderr,
                )
                raise SystemExit(1)
        try:
            os.unlink(self.watch_lock)
        except OSError:
            pass
        try:
            os.symlink(pid, self.watch_lock)
        except OSError:
            print(
                f"Another {self.watcher_type} watcher acquired {self.state_dir} while removing a stale lock.",
                file=sys.stderr,
            )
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

    def write_heartbeat(self, status: str, error: str = "") -> None:
        record = {
            "timestamp": timestamp(),
            "status": status,
            "watcher_type": self.watcher_type,
            "scope": {
                "repo": self.config["repository"],
                "org": self.config["organization"],
                "user": self.config["user"],
            },
            "error": error,
        }
        fd, name = tempfile.mkstemp(prefix=".heartbeat.", dir=self.state_dir)
        try:
            with os.fdopen(fd, "w") as stream:
                stream.write(compact_json(record) + "\n")
            os.replace(name, self.heartbeat_file)
        finally:
            try:
                os.unlink(name)
            except OSError:
                pass

    def record_event(self, event: str, pr_url: str, head_oid: str = "", error: str = "") -> None:
        record = {
            "timestamp": timestamp(),
            "event": event,
            "watcher_type": self.watcher_type,
            "pr_url": pr_url,
            "head_oid": head_oid,
            "policy_hash": self.policy_hash,
            "error": error,
        }
        with self.events_file.open("a") as stream:
            stream.write(compact_json(record) + "\n")

    def identity_key(self, pr_url: str, revision: str = "") -> str:
        return f"{pr_url}\t{revision}\t{self.policy_hash}"

    def already_dispatched(self, pr_url: str, revision: str = "") -> bool:
        latest_event: str | None = None
        try:
            with self.events_file.open() as stream:
                for line in stream:
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(item, dict):
                        continue
                    event = item.get("event")
                    same_revision = not revision or item.get("head_oid") == revision
                    if (
                        isinstance(event, str)
                        and event in {"delivery-failed", "dispatched"}
                        and item.get("pr_url") == pr_url
                        and same_revision
                        and item.get("policy_hash") == self.policy_hash
                    ):
                        latest_event = event
        except FileNotFoundError:
            pass
        if latest_event == "delivery-failed":
            return False
        if latest_event == "dispatched":
            return True

        key = self.identity_key(pr_url, revision)
        try:
            with self.state_file.open() as stream:
                if any(line.rstrip("\n") == key for line in stream):
                    return True
        except FileNotFoundError:
            pass
        try:
            with (self.state_dir / "dispatches.jsonl").open() as stream:
                for line in stream:
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    same_revision = not revision or item.get("head_oid") == revision
                    if item.get("pr_url") == pr_url and same_revision and item.get("policy_hash") == self.policy_hash:
                        return True
        except FileNotFoundError:
            pass
        return False

    def mark_dispatched(self, pr_url: str, revision: str = "") -> None:
        with self.state_file.open("a") as stream:
            stream.write(self.identity_key(pr_url, revision) + "\n")

    def announce_dispatch(self, action: str, pr_url: str) -> None:
        print(f"Starting {action}: {pr_url}")


    @abstractmethod
    def dispatch_once(self) -> bool:
        raise NotImplementedError

    def run(self) -> int:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.acquire_lock()
        self.state_file.touch()
        try:
            return 0 if self.dispatch_once() else 1
        finally:
            self.release_lock()

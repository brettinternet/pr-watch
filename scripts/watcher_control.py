#!/usr/bin/env python3
"""Manage expiring watcher leases and the emergency-stop latch."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


KINDS = ("review", "babysit")
MAX_LEASE_MINUTES = 24 * 60


def city_root() -> Path:
    return Path(os.environ.get("GC_CITY_PATH") or os.environ.get("GC_CITY") or os.getcwd()).resolve()


def control_dir() -> Path:
    return city_root() / ".gc" / "pr-watch-control"


def utc_timestamp(epoch: float | None = None) -> str:
    value = time.time() if epoch is None else epoch
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, separators=(",", ":"))
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def configured_scope() -> tuple[str, str]:
    values = (
        ("repository", os.environ.get("PR_WATCH_REPOSITORY", "")),
        ("organization", os.environ.get("PR_WATCH_ORGANIZATION", "")),
        ("user", os.environ.get("PR_WATCH_USER", "")),
    )
    selected = [(name, value) for name, value in values if value]
    if len(selected) != 1:
        raise ValueError(
            "Configure exactly one of PR_WATCH_REPOSITORY, PR_WATCH_ORGANIZATION, "
            "or PR_WATCH_USER before enabling recurring discovery."
        )
    return selected[0]


def lease_path(kind: str) -> Path:
    return control_dir() / f"{kind}-lease.json"


def load_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def grant(kind: str, minutes: int, now: float | None = None) -> dict[str, Any]:
    if minutes < 1 or minutes > MAX_LEASE_MINUTES:
        raise ValueError(f"--minutes must be between 1 and {MAX_LEASE_MINUTES}.")
    scope_type, scope_value = configured_scope()
    issued_at = time.time() if now is None else now
    record = {
        "kind": kind,
        "enabled": True,
        "issued_at": utc_timestamp(issued_at),
        "expires_at": utc_timestamp(issued_at + minutes * 60),
        "expires_at_epoch": int(issued_at + minutes * 60),
        "scope": {"type": scope_type, "value": scope_value},
    }
    atomic_write(lease_path(kind), record)
    return record


def revoke(kind: str, now: float | None = None) -> None:
    atomic_write(
        lease_path(kind),
        {"kind": kind, "enabled": False, "revoked_at": utc_timestamp(now)},
    )


def lease_active(kind: str, now: float | None = None) -> tuple[bool, str]:
    record = load_json(lease_path(kind))
    if record is None:
        return False, f"{kind} discovery is disabled: no activation lease."
    if record.get("enabled") is not True:
        return False, f"{kind} discovery is disabled: lease revoked."
    expiry = record.get("expires_at_epoch")
    if not isinstance(expiry, int):
        return False, f"{kind} discovery is disabled: invalid activation lease."
    current = time.time() if now is None else now
    if current >= expiry:
        return False, f"{kind} discovery is disabled: activation lease expired."
    try:
        scope_type, scope_value = configured_scope()
    except ValueError as error:
        return False, str(error)
    if record.get("scope") != {"type": scope_type, "value": scope_value}:
        return False, f"{kind} discovery is disabled: configured scope changed after activation."
    return True, f"{kind} discovery enabled until {record.get('expires_at', expiry)}."


def emergency_path() -> Path:
    return control_dir() / "emergency-stop.json"


def set_emergency(stopped: bool, now: float | None = None) -> None:
    atomic_write(
        emergency_path(),
        {"stopped": stopped, "updated_at": utc_timestamp(now)},
    )


def emergency_stopped() -> bool:
    path = emergency_path()
    if not path.exists():
        return False
    record = load_json(path)
    return record is None or record.get("stopped") is True


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser()
    subparsers = result.add_subparsers(dest="command", required=True)

    grant_parser = subparsers.add_parser("grant")
    grant_parser.add_argument("kind", choices=KINDS)
    grant_parser.add_argument("--minutes", type=int, required=True)

    check_parser = subparsers.add_parser("check")
    check_parser.add_argument("kind", choices=KINDS)

    revoke_parser = subparsers.add_parser("revoke")
    revoke_parser.add_argument("kind", choices=(*KINDS, "all"))

    emergency_parser = subparsers.add_parser("emergency")
    emergency_parser.add_argument("state", choices=("set", "clear", "status"))
    return result


def main(argv: list[str]) -> int:
    args = parser().parse_args(argv)
    if args.command == "grant":
        if emergency_stopped():
            print("Emergency stop is set; clear it explicitly before granting a lease.", file=sys.stderr)
            return 2
        try:
            record = grant(args.kind, args.minutes)
        except ValueError as error:
            print(error, file=sys.stderr)
            return 2
        print(json.dumps(record, separators=(",", ":")))
        return 0
    if args.command == "check":
        if emergency_stopped():
            print("Discovery is disabled: emergency stop is set.", file=sys.stderr)
            return 3
        active, message = lease_active(args.kind)
        print(message, file=sys.stderr)
        return 0 if active else 3
    if args.command == "revoke":
        kinds = KINDS if args.kind == "all" else (args.kind,)
        for kind in kinds:
            revoke(kind)
        return 0
    if args.state == "set":
        set_emergency(True)
        return 0
    if args.state == "clear":
        set_emergency(False)
        return 0
    print("set" if emergency_stopped() else "clear")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

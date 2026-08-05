from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Iterable

from cao_env import control_dir

_TERMINAL_ID = re.compile(r"^[a-f0-9]{8}$")
_KINDS = frozenset({"api", "provider_auth"})


def failure_dir() -> Path:
    configured = os.environ.get("PR_WATCH_SESSION_FAILURE_DIR", "").strip()
    return Path(configured).expanduser() if configured else control_dir() / "session-failures"


def load(terminal_id: str) -> dict[str, str] | None:
    if not _TERMINAL_ID.fullmatch(terminal_id):
        return None
    try:
        record = json.loads((failure_dir() / f"{terminal_id}.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return None
    if not isinstance(record, dict):
        return None
    if record.get("terminal_id") != terminal_id or record.get("kind") not in _KINDS:
        return None
    detail = record.get("detail")
    observed_at = record.get("observed_at")
    if not isinstance(detail, str) or not detail or not isinstance(observed_at, str) or not observed_at:
        return None
    return {"detail": detail, "kind": str(record["kind"]), "observed_at": observed_at}


def remove(terminal_id: str) -> None:
    if not _TERMINAL_ID.fullmatch(terminal_id):
        return
    try:
        (failure_dir() / f"{terminal_id}.json").unlink()
    except FileNotFoundError:
        pass


def prune(active_terminal_ids: Iterable[str]) -> None:
    active = set(active_terminal_ids)
    try:
        entries = list(failure_dir().iterdir())
    except FileNotFoundError:
        return
    except OSError:
        return
    for entry in entries:
        terminal_id = entry.stem
        if entry.suffix == ".json" and _TERMINAL_ID.fullmatch(terminal_id) and terminal_id not in active:
            try:
                entry.unlink()
            except OSError:
                pass

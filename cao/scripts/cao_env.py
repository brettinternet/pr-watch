from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Mapping, Sequence

PROVIDER_MAP: dict[str, str] = {
    "opencode": "opencode_cli",
    "claude": "claude_code",
    "codex": "codex",
    "mock": "mock_cli",
}
_STATE_KINDS = frozenset({"review-requests", "owned-prs"})
_CAO_COMMANDS = frozenset({"cao", "cao-server"})


def cao_root() -> Path:
    """Return the self-contained CAO implementation directory."""
    return Path(__file__).resolve().parent.parent


def cao_home() -> Path:
    """Return CAO's project-local home, honoring an explicit test/runtime override."""
    configured = os.environ.get("CAO_HOME_DIR")
    return Path(configured).expanduser() if configured else cao_root() / ".cao"


def control_dir() -> Path:
    """Return the shared PR Watch control directory."""
    configured = os.environ.get("PR_WATCH_CONTROL_DIR")
    return Path(configured).expanduser() if configured else cao_root() / ".pr-watch" / "control"


def default_state_dir(kind: str) -> Path:
    """Return the project-local state directory for a supported watcher kind."""
    if kind not in _STATE_KINDS:
        raise ValueError(f"Unsupported CAO state kind: {kind}")
    return cao_root() / ".pr-watch" / kind


def map_provider(name: str) -> str:
    """Map a public provider name to the CAO provider literal."""
    try:
        return PROVIDER_MAP[name]
    except KeyError as exc:
        supported = ", ".join(PROVIDER_MAP)
        raise ValueError(f"Unsupported provider {name!r}; expected one of: {supported}") from exc


def work_session_name(work_type: str, pr_url: str, head_oid: str) -> str:
    """Build a readable, per-revision CAO session name for a canonical PR URL."""
    repository, number = pr_url.removeprefix("https://github.com/").rsplit("/pull/", 1)
    revision = re.sub(r"[^A-Za-z0-9_.-]+", "-", head_oid).strip("-")[:12]
    if head_oid and not revision:
        revision = hashlib.sha256(head_oid.encode()).hexdigest()[:12]
    parts = [work_type, repository.replace("/", "-"), number]
    if revision:
        parts.append(revision)
    return "-".join(parts)

def resolve_notification_hook(
    explicit: str = "",
    *,
    env: Mapping[str, str] | None = None,
    root: Path | None = None,
) -> str:
    """Resolve an executable hook, failing closed for partial Pushover config."""
    values = os.environ if env is None else env
    hook = str(explicit or values.get("PR_WATCH_HOOK", "")).strip()
    if not hook:
        token = values.get("PUSHOVER_TOKEN", "").strip()
        user_key = values.get("PUSHOVER_USER_KEY", "").strip()
        if token or user_key:
            if not token or not user_key:
                raise ValueError("Set both PUSHOVER_TOKEN and PUSHOVER_USER_KEY to enable Pushover notifications.")
            hook = str((root or cao_root()) / "scripts" / "pushover-hook.sh")
    if not hook:
        return ""
    path = Path(hook).expanduser()
    if not path.is_absolute():
        path = path.resolve()
    if not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError(f"Notification hook is not executable: {path}")
    return str(path)


def cao_command(args: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    """Run a CAO command with this implementation's CAO home injected."""
    command = list(args)
    if not command:
        command = ["cao"]
    elif command[0] not in _CAO_COMMANDS:
        command.insert(0, "cao")

    provided_env = kwargs.pop("env", None)
    environment = os.environ.copy()
    if provided_env is not None:
        environment.update({str(key): str(value) for key, value in provided_env.items()})
    environment["CAO_HOME_DIR"] = str(cao_home())
    environment["CAO_API_PORT"] = (
        environment.get("CAO_SERVER_PORT")
        or environment.get("CAO_API_PORT")
        or "9889"
    )
    return subprocess.run(command, env=environment, **kwargs)


def parse_session_name(stdout: str) -> str:
    """Extract the generated session name from CAO launch output."""
    prefix = "Session created:"
    for line in stdout.splitlines():
        if line.startswith(prefix):
            name = line[len(prefix) :].strip()
            if name:
                return name
    return ""

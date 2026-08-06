from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

PROVIDER_MAP: dict[str, str] = {
    "opencode": "opencode_cli",
    "claude": "claude_code",
    "codex": "codex",
    "mock": "mock_cli",
}

PROFILE_NAMES: tuple[str, ...] = ("pr-watch-reviewer", "pr-watch-babysitter", "pr-watch-consultant")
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


def work_revision(head_oid: str) -> str:
    """Return the filesystem-safe revision suffix used for CAO work."""
    revision = re.sub(r"[^A-Za-z0-9_.-]+", "-", head_oid).strip("-")[:12]
    if head_oid and not revision:
        return hashlib.sha256(head_oid.encode()).hexdigest()[:12]
    return revision


def work_directory_name(pr_url: str, head_oid: str) -> str:
    """Build a per-revision work-directory name for a canonical PR URL."""
    repository, number = pr_url.removeprefix("https://github.com/").rsplit("/pull/", 1)
    parts = [repository.replace("/", "-"), number]
    if revision := work_revision(head_oid):
        parts.append(revision)
    return "-".join(parts)


def work_session_name(work_type: str, pr_url: str, head_oid: str) -> str:
    """Build a readable, per-revision CAO session name for a canonical PR URL."""
    return "-".join((work_type, work_directory_name(pr_url, head_oid)))

SUPPORTED_NOTIFICATION_METHODS = frozenset({"hook", "pushover", "macos"})


def resolve_notification_hook(
    explicit: str = "",
    *,
    env: Mapping[str, str] | None = None,
    root: Path | None = None,
) -> str:
    """Resolve an explicit custom notification hook."""
    values = os.environ if env is None else env
    hook = str(explicit or values.get("PR_WATCH_HOOK", "")).strip()
    if not hook:
        return ""
    path = Path(hook).expanduser()
    if not path.is_absolute():
        path = path.resolve()
    if not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError(f"Notification hook is not executable: {path}")
    return str(path)


def resolve_notification_methods(
    explicit: str = "",
    *,
    env: Mapping[str, str] | None = None,
    root: Path | None = None,
) -> tuple[str, ...]:
    """Resolve configured notification methods and validate their prerequisites."""
    values = os.environ if env is None else env
    configured = str(explicit or values.get("PR_WATCH_NOTIFICATION_METHODS", "")).strip()
    if configured:
        methods = tuple(part.strip() for part in configured.split(",") if part.strip())
        if not methods or len(set(methods)) != len(methods):
            raise ValueError("PR_WATCH_NOTIFICATION_METHODS must list unique non-empty methods.")
    else:
        if str(values.get("PR_WATCH_HOOK", "")).strip():
            methods = ("hook",)
        elif str(values.get("PUSHOVER_TOKEN", "")).strip() or str(values.get("PUSHOVER_USER_KEY", "")).strip():
            methods = ("pushover",)
        else:
            methods = ()
    unknown = sorted(set(methods) - SUPPORTED_NOTIFICATION_METHODS)
    if unknown:
        raise ValueError(f"Unsupported notification method: {', '.join(unknown)}")
    if "hook" in methods:
        if not resolve_notification_hook(env=values, root=root):
            raise ValueError("PR_WATCH_NOTIFICATION_METHODS=hook requires PR_WATCH_HOOK.")
    if "pushover" in methods:
        token = str(values.get("PUSHOVER_TOKEN", "")).strip()
        user_key = str(values.get("PUSHOVER_USER_KEY", "")).strip()
        if not token or not user_key:
            raise ValueError("Set both PUSHOVER_TOKEN and PUSHOVER_USER_KEY to enable Pushover notifications.")
    return methods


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


def install_agent_profile(
    profile_name: str, provider: str, model: str = "", effort: str = ""
) -> None:
    """Install a profile with an optional model and OpenCode effort variant."""
    source = cao_root() / "agents" / f"{profile_name}.md"
    normalized_model = model.strip()
    normalized_effort = effort.strip()
    if normalized_effort and not normalized_model:
        raise ValueError("An effort setting requires an explicit model.")
    if normalized_effort and provider != "opencode_cli":
        raise ValueError("Effort settings require the opencode provider.")
    if not normalized_model:
        _install_profile(source, profile_name, provider)
        return

    source_text = source.read_text(encoding="utf-8")
    match = re.match(r"\A---\n(?P<metadata>.*?)^---\n", source_text, re.DOTALL | re.MULTILINE)
    if match is None:
        raise ValueError(f"CAO profile {profile_name!r} has no YAML front matter")
    metadata = re.sub(r"^(?:model|variant):.*\n", "", match.group("metadata"), flags=re.MULTILINE)
    overrides = f"model: {json.dumps(normalized_model)}\n"
    if normalized_effort:
        overrides += f"variant: {json.dumps(normalized_effort)}\n"
    materialized = f"---\n{metadata}{overrides}---\n{source_text[match.end():]}"
    with tempfile.TemporaryDirectory() as directory:
        profile = Path(directory) / source.name
        profile.write_text(materialized, encoding="utf-8")
        _install_profile(profile, profile_name, provider)


def _install_profile(profile: Path, profile_name: str, provider: str) -> None:
    try:
        installed = cao_command(["install", str(profile), "--provider", provider], capture_output=True, text=True, check=False)
    except OSError as error:
        raise RuntimeError(f"Unable to install CAO profile {profile_name}: {error}") from error
    if installed.returncode:
        error = (installed.stderr or installed.stdout or "CAO profile installation failed").strip()
        raise RuntimeError(f"Unable to install CAO profile {profile_name}: {error}")


def parse_session_name(stdout: str) -> str:
    """Extract the generated session name from CAO launch output."""
    prefix = "Session created:"
    for line in stdout.splitlines():
        if line.startswith(prefix):
            name = line[len(prefix) :].strip()
            if name:
                return name
    return ""

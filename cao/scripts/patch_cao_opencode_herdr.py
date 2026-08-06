#!/usr/bin/env python3
"""Patch CAO 2.4.1 Herdr/OpenCode delivery for atomic raw input."""

from __future__ import annotations

import argparse
import importlib.metadata
import importlib.util
import sys
from pathlib import Path

CAO_PACKAGE = "cli-agent-orchestrator"
CAO_VERSION = "2.4.1"
HERDR_MODULE = "cli_agent_orchestrator.backends.herdr_backend"
TERMINAL_SERVICE_MODULE = "cli_agent_orchestrator.services.terminal_service"

# Keep these matches deliberately narrow. The patch fails closed when CAO
# changes an implementation detail instead of silently editing a similar
# implementation. The backend has three historical revisions (v1-v3) before
# the terminal-service pairing makes the atomic v5 behavior possible.
EXPECTED_CONDITION = (
    "        if force_bracketed_paste and not self._pane_is_bracketed_paste_incompatible(\n"
    "            session_name, window_name\n"
    "        ):\n"
)
PATCHED_CONDITION = (
    "        if force_bracketed_paste and not self._pane_is_bracketed_paste_incompatible(\n"
    "            session_name, window_name\n"
    '        ) and self.get_pane_current_command(session_name, window_name) != "opencode":\n'
)
EXPECTED_RESOLVER = (
    '            processes = info.get("foreground_processes")\n'
    "            if not processes:\n"
    "                return None\n"
    '            return cast(Optional[str], processes[0].get("name"))\n'
)
PATCHED_RESOLVER = (
    '            processes = info.get("foreground_processes")\n'
    "            if not processes:\n"
    "                return None\n"
    '            if any(process.get("name") == "opencode" for process in processes):\n'
    '                return "opencode"\n'
    '            return cast(Optional[str], processes[0].get("name"))\n'
)

# v3 checked the current process before deciding whether to use pane run. That
# leaves the first message exposed to the process-info race. Keep the old
# marker so v3 sources can be upgraded strictly, then replace it with v5,
# whose false flag short-circuits before any process lookup.
OPENCODE_BRANCH = (
    '        if self.get_pane_current_command(session_name, window_name) == "opencode":\n'
    '            self._run_herdr(["pane", "run", pane_id, keys])\n'
    "            return\n"
)
OPENCODE_BRANCH_V5 = (
    "        if not force_bracketed_paste or self.get_pane_current_command(\n"
    "            session_name, window_name\n"
    '        ) == "opencode":\n'
    '            self._run_herdr(["pane", "run", pane_id, keys])\n'
    "            return\n"
)
EXPECTED_SEND_KEYS_ANCHOR = (
    "        pane_id = self._resolve_pane_id_from_window(session_name, window_name)\n"
    "\n"
    "        # Wrap in bracketed paste sequences when requested -- UNLESS the pane's\n"
)
PATCHED_SEND_KEYS_ANCHOR = (
    "        pane_id = self._resolve_pane_id_from_window(session_name, window_name)\n"
    + OPENCODE_BRANCH
    + "\n"
    "        # Wrap in bracketed paste sequences when requested -- UNLESS the pane's\n"
)
PATCHED_SEND_KEYS_ANCHOR_V5 = (
    "        pane_id = self._resolve_pane_id_from_window(session_name, window_name)\n"
    + OPENCODE_BRANCH_V5
    + "\n"
    "        # Wrap in bracketed paste sequences when requested -- UNLESS the pane's\n"
)

# The terminal service's pinned send_input call is the other half of the
# change. A provider-class name check avoids a new import/circular dependency;
# supports_event_inbox is false for tmux and true for Herdr.
EXPECTED_TERMINAL_SEND_INPUT = (
    "            enter_count=enter_count,\n"
    "            force_bracketed_paste=True,\n"
    "            submit_delay=provider.paste_submit_delay if provider else 0.3,\n"
)
PATCHED_TERMINAL_SEND_INPUT = (
    "            enter_count=enter_count,\n"
    "            force_bracketed_paste=not (\n"
    "                provider is not None\n"
    '                and provider.__class__.__name__ == "OpenCodeCliProvider"\n'
    "                and get_backend().supports_event_inbox()\n"
    "            ),\n"
    "            submit_delay=provider.paste_submit_delay if provider else 0.3,\n"
)

# Descriptive aliases keep the source-shape vocabulary useful to callers that
# only need to inspect the terminal-service hunk.
EXPECTED_TERMINAL_FORCE = EXPECTED_TERMINAL_SEND_INPUT
PATCHED_TERMINAL_FORCE = PATCHED_TERMINAL_SEND_INPUT


class PatchError(RuntimeError):
    """Raised when installed CAO source is absent or not recognized."""


def _read_source(path: Path, description: str) -> str:
    try:
        with path.open("r", encoding="utf-8", newline="") as source_file:
            return source_file.read()
    except (OSError, UnicodeError) as exc:
        raise PatchError(f"cannot read {description} {path}: {exc}") from exc


def _write_source(path: Path, source: str, description: str) -> None:
    try:
        with path.open("w", encoding="utf-8", newline="") as target_file:
            target_file.write(source)
    except OSError as exc:
        raise PatchError(f"cannot write {description} {path}: {exc}") from exc


def _herdr_source_state(source: str) -> str | None:
    expected_condition_count = source.count(EXPECTED_CONDITION)
    patched_condition_count = source.count(PATCHED_CONDITION)
    expected_resolver_count = source.count(EXPECTED_RESOLVER)
    patched_resolver_count = source.count(PATCHED_RESOLVER)
    expected_send_keys_anchor_count = source.count(EXPECTED_SEND_KEYS_ANCHOR)
    patched_send_keys_anchor_count = source.count(PATCHED_SEND_KEYS_ANCHOR)
    patched_send_keys_anchor_v5_count = source.count(PATCHED_SEND_KEYS_ANCHOR_V5)
    opencode_branch_count = source.count(OPENCODE_BRANCH)
    opencode_branch_v5_count = source.count(OPENCODE_BRANCH_V5)

    if (
        expected_condition_count == 1
        and patched_condition_count == 0
        and expected_resolver_count == 1
        and patched_resolver_count == 0
        and expected_send_keys_anchor_count == 1
        and patched_send_keys_anchor_count == 0
        and patched_send_keys_anchor_v5_count == 0
        and opencode_branch_count == 0
        and opencode_branch_v5_count == 0
    ):
        return "canonical"
    if (
        expected_condition_count == 0
        and patched_condition_count == 1
        and expected_resolver_count == 1
        and patched_resolver_count == 0
        and expected_send_keys_anchor_count == 1
        and patched_send_keys_anchor_count == 0
        and patched_send_keys_anchor_v5_count == 0
        and opencode_branch_count == 0
        and opencode_branch_v5_count == 0
    ):
        return "v1"
    if (
        expected_condition_count == 0
        and patched_condition_count == 1
        and expected_resolver_count == 0
        and patched_resolver_count == 1
        and expected_send_keys_anchor_count == 1
        and patched_send_keys_anchor_count == 0
        and patched_send_keys_anchor_v5_count == 0
        and opencode_branch_count == 0
        and opencode_branch_v5_count == 0
    ):
        return "v2"
    if (
        expected_condition_count == 0
        and patched_condition_count == 1
        and expected_resolver_count == 0
        and patched_resolver_count == 1
        and expected_send_keys_anchor_count == 0
        and patched_send_keys_anchor_count == 1
        and patched_send_keys_anchor_v5_count == 0
        and opencode_branch_count == 1
        and opencode_branch_v5_count == 0
    ):
        return "v3"
    if (
        expected_condition_count == 0
        and patched_condition_count == 1
        and expected_resolver_count == 0
        and patched_resolver_count == 1
        and expected_send_keys_anchor_count == 0
        and patched_send_keys_anchor_count == 0
        and patched_send_keys_anchor_v5_count == 1
        and opencode_branch_count == 0
        and opencode_branch_v5_count == 1
    ):
        return "v5"
    return None


def _prepare_herdr_source(source: str, path: Path) -> tuple[str, str]:
    state = _herdr_source_state(source)
    if state is None:
        raise PatchError(
            f"unsupported or mixed CAO Herdr source in {path}: "
            "expected canonical, v1, v2, v3, or v5"
        )
    if state == "v5":
        return state, source

    patched_source = source
    if state == "canonical":
        patched_source = patched_source.replace(EXPECTED_CONDITION, PATCHED_CONDITION, 1)
    if state in {"canonical", "v1"}:
        patched_source = patched_source.replace(EXPECTED_RESOLVER, PATCHED_RESOLVER, 1)
    if state in {"canonical", "v1", "v2"}:
        patched_source = patched_source.replace(
            EXPECTED_SEND_KEYS_ANCHOR, PATCHED_SEND_KEYS_ANCHOR, 1
        )
    patched_source = patched_source.replace(
        PATCHED_SEND_KEYS_ANCHOR, PATCHED_SEND_KEYS_ANCHOR_V5, 1
    )
    if _herdr_source_state(patched_source) != "v5":
        raise PatchError(f"failed to form v5 CAO Herdr source in {path}")
    return state, patched_source


def _terminal_source_state(source: str) -> str | None:
    expected_count = source.count(EXPECTED_TERMINAL_SEND_INPUT)
    patched_count = source.count(PATCHED_TERMINAL_SEND_INPUT)
    if expected_count == 1 and patched_count == 0:
        return "canonical"
    if expected_count == 0 and patched_count == 1:
        return "v5"
    return None


def _prepare_terminal_source(source: str, path: Path) -> tuple[str, str]:
    state = _terminal_source_state(source)
    if state is None:
        raise PatchError(
            f"unsupported or mixed CAO terminal service source in {path}: "
            "expected canonical or v5"
        )
    if state == "v5":
        return state, source
    patched_source = source.replace(EXPECTED_TERMINAL_SEND_INPUT, PATCHED_TERMINAL_SEND_INPUT, 1)
    if _terminal_source_state(patched_source) != "v5":
        raise PatchError(f"failed to form v5 CAO terminal service source in {path}")
    return state, patched_source


def patch_herdr_backend(target: Path | str) -> bool:
    """Upgrade one Herdr source to v5 and return whether it changed.

    The pair-aware entry point used by :func:`main` is
    :func:`patch_cao_sources`; this single-file helper remains useful for
    callers and tests that only need to inspect the backend transformation.
    """
    path = Path(target)
    source = _read_source(path, "CAO Herdr backend")
    state, patched_source = _prepare_herdr_source(source, path)
    if state == "v5":
        return False
    _write_source(path, patched_source, "CAO Herdr backend")
    return True


def patch_terminal_service(target: Path | str) -> bool:
    """Upgrade one terminal-service source to v5 and return whether changed."""
    path = Path(target)
    source = _read_source(path, "CAO terminal service")
    state, patched_source = _prepare_terminal_source(source, path)
    if state == "v5":
        return False
    _write_source(path, patched_source, "CAO terminal service")
    return True


def patch_cao_sources(
    herdr_target: Path | str, terminal_service_target: Path | str
) -> tuple[bool, bool]:
    """Patch the pinned Herdr/service pair after validating both sources.

    All source classification and final-shape validation happens before either
    file is opened for writing. Partial historical backend revisions are valid
    only with an untouched terminal service; a final v5 backend is valid only
    with its final v5 terminal-service partner.
    """
    herdr_path = Path(herdr_target)
    terminal_path = Path(terminal_service_target)
    herdr_source = _read_source(herdr_path, "CAO Herdr backend")
    terminal_source = _read_source(terminal_path, "CAO terminal service")

    herdr_state, patched_herdr = _prepare_herdr_source(herdr_source, herdr_path)
    terminal_state, patched_terminal = _prepare_terminal_source(terminal_source, terminal_path)

    pair_is_canonical = terminal_state == "canonical" and herdr_state in {
        "canonical",
        "v1",
        "v2",
        "v3",
    }
    pair_is_v5 = herdr_state == "v5" and terminal_state == "v5"
    if not (pair_is_canonical or pair_is_v5):
        raise PatchError(
            f"unsupported or mixed CAO Herdr/service pair: "
            f"backend={herdr_state!r}, terminal_service={terminal_state!r}"
        )

    herdr_changed = patched_herdr != herdr_source
    terminal_changed = patched_terminal != terminal_source
    if herdr_changed:
        _write_source(herdr_path, patched_herdr, "CAO Herdr backend")
    if terminal_changed:
        _write_source(terminal_path, patched_terminal, "CAO terminal service")
    return herdr_changed, terminal_changed


def patch_runtime(
    herdr_target: Path | str, terminal_service_target: Path | str
) -> bool:
    """Patch the paired CAO runtime and return whether either file changed."""
    changed_herdr, changed_terminal = patch_cao_sources(
        herdr_target, terminal_service_target
    )
    return changed_herdr or changed_terminal


def installed_herdr_backend() -> Path:
    """Locate the Herdr backend belonging to this Python installation."""
    try:
        spec = importlib.util.find_spec(HERDR_MODULE)
    except (ImportError, AttributeError, ValueError) as exc:
        raise PatchError(f"cannot locate installed CAO module {HERDR_MODULE}: {exc}") from exc
    if spec is None or spec.origin in (None, "built-in"):
        raise PatchError(f"cannot locate installed CAO module {HERDR_MODULE}")
    target = Path(spec.origin)
    if target.name != "herdr_backend.py":
        raise PatchError(f"CAO module {HERDR_MODULE} resolved to unexpected path {target}")
    return target


def installed_terminal_service() -> Path:
    """Locate the terminal service belonging to this Python installation."""
    try:
        spec = importlib.util.find_spec(TERMINAL_SERVICE_MODULE)
    except (ImportError, AttributeError, ValueError) as exc:
        raise PatchError(
            f"cannot locate installed CAO module {TERMINAL_SERVICE_MODULE}: {exc}"
        ) from exc
    if spec is None or spec.origin in (None, "built-in"):
        raise PatchError(f"cannot locate installed CAO module {TERMINAL_SERVICE_MODULE}")
    target = Path(spec.origin)
    if target.name != "terminal_service.py":
        raise PatchError(
            f"CAO module {TERMINAL_SERVICE_MODULE} resolved to unexpected path {target}"
        )
    return target


def _require_pinned_cao() -> None:
    try:
        version = importlib.metadata.version(CAO_PACKAGE)
    except importlib.metadata.PackageNotFoundError as exc:
        raise PatchError(f"installed package {CAO_PACKAGE!r} was not found") from exc
    if version != CAO_VERSION:
        raise PatchError(f"unsupported {CAO_PACKAGE} version {version!r}; expected {CAO_VERSION}")


def main(argv: list[str] | None = None) -> int:
    """Patch the Herdr backend and terminal service used by this interpreter."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)
    try:
        _require_pinned_cao()
        herdr_target = installed_herdr_backend()
        terminal_service_target = installed_terminal_service()
        changed = patch_runtime(herdr_target, terminal_service_target)
    except PatchError as exc:
        print(f"patch_cao_opencode_herdr: {exc}", file=sys.stderr)
        return 1

    state = "patched" if changed else "already patched"
    print(
        f"CAO Herdr/OpenCode terminal delivery {state}: "
        f"{herdr_target}, {terminal_service_target}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

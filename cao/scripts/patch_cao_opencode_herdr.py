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
OPENCODE_PROVIDER_MODULE = "cli_agent_orchestrator.providers.opencode_cli"
OPENCODE_MODULE = OPENCODE_PROVIDER_MODULE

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

# CAO's parser unwraps the outer Herdr result envelope. The process-info
# payload then lives under ``process_info`` rather than ``pane``.
EXPECTED_PROCESS_INFO = (
    '            info = data.get("pane", data) if isinstance(data, dict) else data\n'
)
PATCHED_PROCESS_INFO = (
    '            info = data.get("process_info", data) if isinstance(data, dict) else data\n'
)
PATCHED_RESOLVER_V7 = PATCHED_PROCESS_INFO + PATCHED_RESOLVER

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

# The pinned OpenCode provider must retain its canonical imports and idle guard.
# v7 waited for the OpenCode process; v8 additionally waits for the rendered
# input prompt, which is the first state where Herdr can reliably submit text.
EXPECTED_OPENCODE_IMPORT = (
    "import logging\n"
    "import re\n"
    "import shlex\n"
)
PATCHED_OPENCODE_IMPORT = (
    "import asyncio\n"
    "import logging\n"
    "import re\n"
    "import shlex\n"
)
EXPECTED_OPENCODE_INITIALIZE = (
    "        if not await wait_until_status(\n"
    "            self.terminal_id,\n"
    "            {TerminalStatus.IDLE, TerminalStatus.COMPLETED},\n"
    "            timeout=120.0,\n"
    "        ):\n"
    '            raise TimeoutError("OpenCode CLI initialization timed out after 120 seconds")\n'
    "\n"
    "        self._initialized = True\n"
)
PATCHED_OPENCODE_INITIALIZE_V7 = (
    "        if not await wait_until_status(\n"
    "            self.terminal_id,\n"
    "            {TerminalStatus.IDLE, TerminalStatus.COMPLETED},\n"
    "            timeout=120.0,\n"
    "        ):\n"
    '            raise TimeoutError("OpenCode CLI initialization timed out after 120 seconds")\n'
    "\n"
    "        loop = asyncio.get_running_loop()\n"
    "        deadline = loop.time() + 15.0\n"
    "        while loop.time() < deadline:\n"
    "            if get_backend().get_pane_current_command(\n"
    "                self.session_name, self.window_name\n"
    '            ) == "opencode":\n'
    "                break\n"
    "            await asyncio.sleep(0.1)\n"
    "        else:\n"
    "            raise TimeoutError(\n"
    '                "OpenCode foreground process did not become ready within 15 seconds"\n'
    "            )\n"
    "\n"
    "        self._initialized = True\n"
)
PATCHED_OPENCODE_INITIALIZE_V8 = (
    "        if not await wait_until_status(\n"
    "            self.terminal_id,\n"
    "            {TerminalStatus.IDLE, TerminalStatus.COMPLETED},\n"
    "            timeout=120.0,\n"
    "        ):\n"
    '            raise TimeoutError("OpenCode CLI initialization timed out after 120 seconds")\n'
    "\n"
    "        loop = asyncio.get_running_loop()\n"
    "        deadline = loop.time() + 15.0\n"
    "        while loop.time() < deadline:\n"
    "            backend = get_backend()\n"
    "            if (\n"
    "                backend.get_pane_current_command(\n"
    "                    self.session_name, self.window_name\n"
    '                ) == "opencode"\n'
    '                and "Ask anything..." in backend.get_history(\n'
    "                    self.session_name, self.window_name, tail_lines=40, strip_escapes=True\n"
    "                )\n"
    "            ):\n"
    "                break\n"
    "            await asyncio.sleep(0.1)\n"
    "        else:\n"
    "            raise TimeoutError(\n"
    '                "OpenCode input did not become ready within 15 seconds"\n'
    "            )\n"
    "\n"
    "        self._initialized = True\n"
)
# v7 is the previously deployed process-only readiness state.
PATCHED_OPENCODE_INITIALIZE = PATCHED_OPENCODE_INITIALIZE_V7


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
    expected_process_info_count = source.count(EXPECTED_PROCESS_INFO)
    patched_process_info_count = source.count(PATCHED_PROCESS_INFO)
    patched_resolver_v7_count = source.count(PATCHED_RESOLVER_V7)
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
        and expected_process_info_count == 1
        and patched_process_info_count == 0
        and patched_resolver_v7_count == 0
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
        and expected_process_info_count == 1
        and patched_process_info_count == 0
        and patched_resolver_v7_count == 0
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
        and expected_process_info_count == 1
        and patched_process_info_count == 0
        and patched_resolver_v7_count == 0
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
        and expected_process_info_count == 1
        and patched_process_info_count == 0
        and patched_resolver_v7_count == 0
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
        and expected_process_info_count == 1
        and patched_process_info_count == 0
        and patched_resolver_v7_count == 0
        and expected_send_keys_anchor_count == 0
        and patched_send_keys_anchor_count == 0
        and patched_send_keys_anchor_v5_count == 1
        and opencode_branch_count == 0
        and opencode_branch_v5_count == 1
    ):
        return "v5"
    if (
        expected_condition_count == 0
        and patched_condition_count == 1
        and expected_resolver_count == 0
        and patched_resolver_count == 1
        and expected_process_info_count == 0
        and patched_process_info_count == 1
        and patched_resolver_v7_count == 1
        and expected_send_keys_anchor_count == 0
        and patched_send_keys_anchor_count == 0
        and patched_send_keys_anchor_v5_count == 1
        and opencode_branch_count == 0
        and opencode_branch_v5_count == 1
    ):
        return "v7"
    return None


def _prepare_herdr_source(source: str, path: Path) -> tuple[str, str]:
    state = _herdr_source_state(source)
    if state is None:
        raise PatchError(
            f"unsupported or mixed CAO Herdr source in {path}: "
            "expected canonical, v1, v2, v3, v5, or v7"
        )
    if state == "v7":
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
    patched_source = patched_source.replace(EXPECTED_PROCESS_INFO, PATCHED_PROCESS_INFO, 1)
    if _herdr_source_state(patched_source) != "v7":
        raise PatchError(f"failed to form v7 CAO Herdr source in {path}")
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

def _opencode_source_state(source: str) -> str | None:
    expected_import_count = source.count(EXPECTED_OPENCODE_IMPORT)
    patched_import_count = source.count(PATCHED_OPENCODE_IMPORT)
    asyncio_import_count = source.count("import asyncio\n")
    expected_initialize_count = source.count(EXPECTED_OPENCODE_INITIALIZE)
    patched_initialize_v7_count = source.count(PATCHED_OPENCODE_INITIALIZE_V7)
    patched_initialize_v8_count = source.count(PATCHED_OPENCODE_INITIALIZE_V8)
    if (
        expected_import_count == 1
        and patched_import_count == 0
        and asyncio_import_count == 0
        and expected_initialize_count == 1
        and patched_initialize_v7_count == 0
        and patched_initialize_v8_count == 0
    ):
        return "canonical"
    if (
        expected_import_count == 1
        and patched_import_count == 1
        and asyncio_import_count == 1
        and expected_initialize_count == 0
        and patched_initialize_v7_count == 1
        and patched_initialize_v8_count == 0
    ):
        return "v7"
    if (
        expected_import_count == 1
        and patched_import_count == 1
        and asyncio_import_count == 1
        and expected_initialize_count == 0
        and patched_initialize_v7_count == 0
        and patched_initialize_v8_count == 1
    ):
        return "v8"
    return None


def _prepare_opencode_source(source: str, path: Path) -> tuple[str, str]:
    state = _opencode_source_state(source)
    if state is None:
        raise PatchError(
            f"unsupported or mixed CAO OpenCode provider source in {path}: "
            "expected canonical, v7, or v8"
        )
    if state == "v8":
        return state, source
    patched_source = source
    if state == "canonical":
        patched_source = patched_source.replace(
            EXPECTED_OPENCODE_IMPORT, PATCHED_OPENCODE_IMPORT, 1
        )
        patched_source = patched_source.replace(
            EXPECTED_OPENCODE_INITIALIZE, PATCHED_OPENCODE_INITIALIZE_V7, 1
        )
    patched_source = patched_source.replace(
        PATCHED_OPENCODE_INITIALIZE_V7, PATCHED_OPENCODE_INITIALIZE_V8, 1
    )
    if _opencode_source_state(patched_source) != "v8":
        raise PatchError(f"failed to form v8 CAO OpenCode provider source in {path}")
    return state, patched_source


def patch_opencode_provider(target: Path | str) -> bool:
    """Upgrade one OpenCode provider source to v8 and return whether changed."""
    path = Path(target)
    source = _read_source(path, "CAO OpenCode provider")
    state, patched_source = _prepare_opencode_source(source, path)
    if state == "v8":
        return False
    _write_source(path, patched_source, "CAO OpenCode provider")
    return True


def patch_herdr_backend(target: Path | str) -> bool:
    """Upgrade one Herdr source to v7 and return whether it changed.

    The triple-aware entry point used by :func:`main` is
    :func:`patch_cao_sources`; this single-file helper remains useful for
    callers and tests that only need to inspect the backend transformation.
    """
    path = Path(target)
    source = _read_source(path, "CAO Herdr backend")
    state, patched_source = _prepare_herdr_source(source, path)
    if state == "v7":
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
    herdr_target: Path | str,
    terminal_service_target: Path | str,
    opencode_target: Path | str,
) -> tuple[bool, bool, bool]:
    """Patch the pinned Herdr/service/provider triple after preflight.

    All three source classifications and final-shape validation happen before
    any file is opened for writing. Historical Herdr revisions may be upgraded
    only with a canonical terminal service and OpenCode provider. A v5 or v7
    Herdr paired with terminal-service v5 may be upgraded with any recognized
    OpenCode provider revision. The only already patched state is v7/v5/v8.
    """
    herdr_path = Path(herdr_target)
    terminal_path = Path(terminal_service_target)
    opencode_path = Path(opencode_target)
    herdr_source = _read_source(herdr_path, "CAO Herdr backend")
    terminal_source = _read_source(terminal_path, "CAO terminal service")
    opencode_source = _read_source(opencode_path, "CAO OpenCode provider")

    herdr_state, patched_herdr = _prepare_herdr_source(herdr_source, herdr_path)
    terminal_state, patched_terminal = _prepare_terminal_source(terminal_source, terminal_path)
    opencode_state, patched_opencode = _prepare_opencode_source(opencode_source, opencode_path)

    pair_is_canonical = (
        terminal_state == "canonical"
        and herdr_state in {"canonical", "v1", "v2", "v3"}
    )
    pair_is_v5 = terminal_state == "v5" and herdr_state in {"v5", "v7"}
    triple_is_canonical = pair_is_canonical and opencode_state == "canonical"
    triple_is_v5_upgrade = pair_is_v5 and opencode_state in {"canonical", "v7", "v8"}
    triple_is_v8 = herdr_state == "v7" and terminal_state == "v5" and opencode_state == "v8"
    if not (triple_is_canonical or triple_is_v5_upgrade or triple_is_v8):
        raise PatchError(
            "unsupported or mixed CAO Herdr/service/OpenCode triple: "
            f"backend={herdr_state!r}, terminal_service={terminal_state!r}, "
            f"opencode={opencode_state!r}"
        )

    herdr_changed = patched_herdr != herdr_source
    terminal_changed = patched_terminal != terminal_source
    opencode_changed = patched_opencode != opencode_source
    if herdr_changed:
        _write_source(herdr_path, patched_herdr, "CAO Herdr backend")
    if terminal_changed:
        _write_source(terminal_path, patched_terminal, "CAO terminal service")
    if opencode_changed:
        _write_source(opencode_path, patched_opencode, "CAO OpenCode provider")
    return herdr_changed, terminal_changed, opencode_changed


def patch_runtime(
    herdr_target: Path | str,
    terminal_service_target: Path | str,
    opencode_target: Path | str,
) -> bool:
    """Patch the pinned CAO runtime and return whether any file changed."""
    changed_herdr, changed_terminal, changed_opencode = patch_cao_sources(
        herdr_target, terminal_service_target, opencode_target
    )
    return changed_herdr or changed_terminal or changed_opencode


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

def installed_opencode_provider() -> Path:
    """Locate the OpenCode provider belonging to this Python installation."""
    try:
        spec = importlib.util.find_spec(OPENCODE_PROVIDER_MODULE)
    except (ImportError, AttributeError, ValueError) as exc:
        raise PatchError(
            f"cannot locate installed CAO module {OPENCODE_PROVIDER_MODULE}: {exc}"
        ) from exc
    if spec is None or spec.origin in (None, "built-in"):
        raise PatchError(f"cannot locate installed CAO module {OPENCODE_PROVIDER_MODULE}")
    target = Path(spec.origin)
    if target.name != "opencode_cli.py":
        raise PatchError(
            f"CAO module {OPENCODE_PROVIDER_MODULE} resolved to unexpected path {target}"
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
    """Patch the Herdr, terminal-service, and OpenCode sources in this interpreter."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)
    try:
        _require_pinned_cao()
        herdr_target = installed_herdr_backend()
        terminal_service_target = installed_terminal_service()
        opencode_target = installed_opencode_provider()
        changed = patch_runtime(herdr_target, terminal_service_target, opencode_target)
    except PatchError as exc:
        print(f"patch_cao_opencode_herdr: {exc}", file=sys.stderr)
        return 1

    state = "patched" if changed else "already patched"
    print(
        f"CAO Herdr/OpenCode terminal delivery {state}: "
        f"{herdr_target}, {terminal_service_target}, {opencode_target}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

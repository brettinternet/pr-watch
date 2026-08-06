#!/usr/bin/env python3
"""Patch CAO 2.4.1 Herdr delivery for OpenCode's raw-input protocol."""

from __future__ import annotations

import argparse
import importlib.metadata
import importlib.util
import sys
from pathlib import Path

CAO_PACKAGE = "cli-agent-orchestrator"
CAO_VERSION = "2.4.1"
HERDR_MODULE = "cli_agent_orchestrator.backends.herdr_backend"
OPENCODE_MODULE = "cli_agent_orchestrator.providers.opencode_cli"

# Keep these matches deliberately narrow. The patch must fail closed when CAO
# changes any implementation detail, rather than silently editing a similar
# implementation. V3 adds an atomic Herdr pane-run path for OpenCode while
# preserving the v2 sidecar-aware resolver and every other provider path.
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
OPENCODE_BRANCH = (
    '        if self.get_pane_current_command(session_name, window_name) == "opencode":\n'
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

# V4 is a paired runtime patch: Herdr remains at its V3 source shape, while
# OpenCode waits for Herdr to report the foreground opencode process before
# publishing an initialized provider. These anchors include the surrounding
# source so a CAO source drift or mixed patch state fails closed.
EXPECTED_OPENCODE_IMPORTS = "import logging\nimport re\nimport shlex\n"
PATCHED_OPENCODE_IMPORTS = "import asyncio\n" + EXPECTED_OPENCODE_IMPORTS
EXPECTED_OPENCODE_INITIALIZE = (
    "        if not await wait_until_status(\n"
    "            self.terminal_id,\n"
    "            {TerminalStatus.IDLE, TerminalStatus.COMPLETED},\n"
    "            timeout=120.0,\n"
    "        ):\n"
    '            raise TimeoutError("OpenCode CLI initialization timed out after 120 seconds")\n'
    "\n"
    "        self._initialized = True\n"
    "        return True\n"
)
PATCHED_OPENCODE_INITIALIZE = (
    "        if not await wait_until_status(\n"
    "            self.terminal_id,\n"
    "            {TerminalStatus.IDLE, TerminalStatus.COMPLETED},\n"
    "            timeout=120.0,\n"
    "        ):\n"
    '            raise TimeoutError("OpenCode CLI initialization timed out after 120 seconds")\n'
    "\n"
    "        readiness_deadline = asyncio.get_running_loop().time() + 5.0\n"
    "        while get_backend().get_pane_current_command(\n"
    "            self.session_name, self.window_name\n"
    '        ) != "opencode":\n'
    "            if asyncio.get_running_loop().time() >= readiness_deadline:\n"
    '                raise TimeoutError("OpenCode process readiness timed out after 5 seconds")\n'
    "            await asyncio.sleep(0.1)\n"
    "\n"
    "        self._initialized = True\n"
    "        return True\n"
)


class PatchError(RuntimeError):
    """Raised when the installed CAO source is absent or not recognized."""


def _read_source(target: Path | str) -> tuple[Path, str]:
    path = Path(target)
    try:
        with path.open("r", encoding="utf-8", newline="") as source_file:
            return path, source_file.read()
    except (OSError, UnicodeError) as exc:
        raise PatchError(f"cannot read CAO source {path}: {exc}") from exc


def _write_source(path: Path, source: str) -> None:
    try:
        with path.open("w", encoding="utf-8", newline="") as target_file:
            target_file.write(source)
    except OSError as exc:
        raise PatchError(f"cannot write CAO source {path}: {exc}") from exc


def _classify_herdr_source(source: str) -> str | None:
    expected_condition_count = source.count(EXPECTED_CONDITION)
    patched_condition_count = source.count(PATCHED_CONDITION)
    expected_resolver_count = source.count(EXPECTED_RESOLVER)
    patched_resolver_count = source.count(PATCHED_RESOLVER)
    expected_send_keys_anchor_count = source.count(EXPECTED_SEND_KEYS_ANCHOR)
    patched_send_keys_anchor_count = source.count(PATCHED_SEND_KEYS_ANCHOR)
    opencode_branch_count = source.count(OPENCODE_BRANCH)

    if (
        expected_condition_count == 1
        and patched_condition_count == 0
        and expected_resolver_count == 1
        and patched_resolver_count == 0
        and expected_send_keys_anchor_count == 1
        and patched_send_keys_anchor_count == 0
        and opencode_branch_count == 0
    ):
        return "canonical"
    if (
        expected_condition_count == 0
        and patched_condition_count == 1
        and expected_resolver_count == 1
        and patched_resolver_count == 0
        and expected_send_keys_anchor_count == 1
        and patched_send_keys_anchor_count == 0
        and opencode_branch_count == 0
    ):
        return "v1"
    if (
        expected_condition_count == 0
        and patched_condition_count == 1
        and expected_resolver_count == 0
        and patched_resolver_count == 1
        and expected_send_keys_anchor_count == 1
        and patched_send_keys_anchor_count == 0
        and opencode_branch_count == 0
    ):
        return "v2"
    if (
        expected_condition_count == 0
        and patched_condition_count == 1
        and expected_resolver_count == 0
        and patched_resolver_count == 1
        and expected_send_keys_anchor_count == 0
        and patched_send_keys_anchor_count == 1
        and opencode_branch_count == 1
    ):
        return "v3"
    return None


def _classify_opencode_source(source: str) -> str | None:
    expected_imports_count = source.count(EXPECTED_OPENCODE_IMPORTS)
    patched_imports_count = source.count(PATCHED_OPENCODE_IMPORTS)
    expected_initialize_count = source.count(EXPECTED_OPENCODE_INITIALIZE)
    patched_initialize_count = source.count(PATCHED_OPENCODE_INITIALIZE)

    if (
        expected_imports_count == 1
        and patched_imports_count == 0
        and expected_initialize_count == 1
        and patched_initialize_count == 0
    ):
        return "canonical"
    if (
        expected_imports_count == 1
        and patched_imports_count == 1
        and expected_initialize_count == 0
        and patched_initialize_count == 1
    ):
        return "v4"
    return None


def _patch_herdr_source(source: str, state: str) -> str:
    patched_source = source
    if state == "canonical":
        patched_source = patched_source.replace(EXPECTED_CONDITION, PATCHED_CONDITION, 1)
    if state in {"canonical", "v1"}:
        patched_source = patched_source.replace(EXPECTED_RESOLVER, PATCHED_RESOLVER, 1)
    if state in {"canonical", "v1", "v2"}:
        patched_source = patched_source.replace(
            EXPECTED_SEND_KEYS_ANCHOR, PATCHED_SEND_KEYS_ANCHOR, 1
        )
    return patched_source


def _patch_opencode_source(source: str) -> str:
    return source.replace(EXPECTED_OPENCODE_IMPORTS, PATCHED_OPENCODE_IMPORTS, 1).replace(
        EXPECTED_OPENCODE_INITIALIZE, PATCHED_OPENCODE_INITIALIZE, 1
    )


def patch_herdr_backend(target: Path | str) -> bool:
    """Patch a Herdr backend source through the V3 state.

    This low-level helper is retained for focused backend tests. The normal
    entrypoint uses :func:`patch_runtime` so both pinned CAO source files are
    validated before either file is written.
    """
    path, source = _read_source(target)
    state = _classify_herdr_source(source)
    if state is None:
        raise PatchError(
            f"unsupported or mixed CAO Herdr source in {path}: expected canonical, v1, v2, or v3"
        )
    if state == "v3":
        return False
    _write_source(path, _patch_herdr_source(source, state))
    return True


def patch_runtime(herdr_target: Path | str, opencode_target: Path | str) -> bool:
    """Upgrade the paired CAO sources to V4 after validating both completely."""
    herdr_path, herdr_source = _read_source(herdr_target)
    opencode_path, opencode_source = _read_source(opencode_target)
    herdr_state = _classify_herdr_source(herdr_source)
    opencode_state = _classify_opencode_source(opencode_source)

    # A V4 runtime is specifically V3 Herdr plus V4 OpenCode. Any other
    # combination, including a valid file paired with an unknown one, is a
    # mixed/unknown state and must not write either source.
    if herdr_state is None or opencode_state is None:
        raise PatchError(
            f"unsupported or mixed CAO runtime sources in {herdr_path} and {opencode_path}: "
            "expected canonical, v1, v2, v3, or v4"
        )
    if opencode_state == "v4":
        if herdr_state != "v3":
            raise PatchError(
                f"unsupported or mixed CAO runtime sources in {herdr_path} and {opencode_path}: "
                "expected canonical, v1, v2, v3, or v4"
            )
        return False

    patched_herdr = _patch_herdr_source(herdr_source, herdr_state)
    patched_opencode = _patch_opencode_source(opencode_source)

    # Both files have already been read and classified above. Only now touch
    # either path, preventing a malformed companion from leaving V3 behind.
    if patched_herdr != herdr_source:
        _write_source(herdr_path, patched_herdr)
    if patched_opencode != opencode_source:
        _write_source(opencode_path, patched_opencode)
    return patched_herdr != herdr_source or patched_opencode != opencode_source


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


def installed_opencode_cli() -> Path:
    """Locate the OpenCode provider belonging to this Python installation."""
    try:
        spec = importlib.util.find_spec(OPENCODE_MODULE)
    except (ImportError, AttributeError, ValueError) as exc:
        raise PatchError(f"cannot locate installed CAO module {OPENCODE_MODULE}: {exc}") from exc
    if spec is None or spec.origin in (None, "built-in"):
        raise PatchError(f"cannot locate installed CAO module {OPENCODE_MODULE}")
    target = Path(spec.origin)
    if target.name != "opencode_cli.py":
        raise PatchError(f"CAO module {OPENCODE_MODULE} resolved to unexpected path {target}")
    return target


def _require_pinned_cao() -> None:
    try:
        version = importlib.metadata.version(CAO_PACKAGE)
    except importlib.metadata.PackageNotFoundError as exc:
        raise PatchError(f"installed package {CAO_PACKAGE!r} was not found") from exc
    if version != CAO_VERSION:
        raise PatchError(f"unsupported {CAO_PACKAGE} version {version!r}; expected {CAO_VERSION}")


def main(argv: list[str] | None = None) -> int:
    """Patch the Herdr and OpenCode sources used by this interpreter."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)
    try:
        _require_pinned_cao()
        herdr_target = installed_herdr_backend()
        opencode_target = installed_opencode_cli()
        changed = patch_runtime(herdr_target, opencode_target)
    except PatchError as exc:
        print(f"patch_cao_opencode_herdr: {exc}", file=sys.stderr)
        return 1

    state = "patched" if changed else "already patched"
    print(f"CAO Herdr/OpenCode runtime {state}: {herdr_target}, {opencode_target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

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

# Keep these matches deliberately narrow.  The patch must fail closed when CAO
# changes any implementation detail, rather than silently editing a similar
# implementation.  V3 adds an atomic Herdr pane-run path for OpenCode while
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


class PatchError(RuntimeError):
    """Raised when the installed CAO source is absent or not recognized."""


def patch_herdr_backend(target: Path | str) -> bool:
    """Patch *target* and return whether its source changed.

    The operation recognizes canonical CAO 2.4.1 source, the v1 and v2
    intermediate patches, and the final v3 source.  Every other source shape
    is rejected without writing the file.
    """
    path = Path(target)
    try:
        with path.open("r", encoding="utf-8", newline="") as source_file:
            source = source_file.read()
    except (OSError, UnicodeError) as exc:
        raise PatchError(f"cannot read CAO Herdr backend {path}: {exc}") from exc

    expected_condition_count = source.count(EXPECTED_CONDITION)
    patched_condition_count = source.count(PATCHED_CONDITION)
    expected_resolver_count = source.count(EXPECTED_RESOLVER)
    patched_resolver_count = source.count(PATCHED_RESOLVER)
    expected_send_keys_anchor_count = source.count(EXPECTED_SEND_KEYS_ANCHOR)
    patched_send_keys_anchor_count = source.count(PATCHED_SEND_KEYS_ANCHOR)
    opencode_branch_count = source.count(OPENCODE_BRANCH)

    is_canonical = (
        expected_condition_count == 1
        and patched_condition_count == 0
        and expected_resolver_count == 1
        and patched_resolver_count == 0
        and expected_send_keys_anchor_count == 1
        and patched_send_keys_anchor_count == 0
        and opencode_branch_count == 0
    )
    is_v1 = (
        expected_condition_count == 0
        and patched_condition_count == 1
        and expected_resolver_count == 1
        and patched_resolver_count == 0
        and expected_send_keys_anchor_count == 1
        and patched_send_keys_anchor_count == 0
        and opencode_branch_count == 0
    )
    is_v2 = (
        expected_condition_count == 0
        and patched_condition_count == 1
        and expected_resolver_count == 0
        and patched_resolver_count == 1
        and expected_send_keys_anchor_count == 1
        and patched_send_keys_anchor_count == 0
        and opencode_branch_count == 0
    )
    is_v3 = (
        expected_condition_count == 0
        and patched_condition_count == 1
        and expected_resolver_count == 0
        and patched_resolver_count == 1
        and expected_send_keys_anchor_count == 0
        and patched_send_keys_anchor_count == 1
        and opencode_branch_count == 1
    )

    if is_v3:
        return False
    if not (is_canonical or is_v1 or is_v2):
        raise PatchError(
            f"unsupported or mixed CAO Herdr source in {path}: expected canonical, v1, v2, or v3"
        )

    patched_source = source
    if is_canonical:
        patched_source = patched_source.replace(EXPECTED_CONDITION, PATCHED_CONDITION, 1)
    patched_source = patched_source.replace(EXPECTED_RESOLVER, PATCHED_RESOLVER, 1)
    patched_source = patched_source.replace(
        EXPECTED_SEND_KEYS_ANCHOR, PATCHED_SEND_KEYS_ANCHOR, 1
    )
    try:
        with path.open("w", encoding="utf-8", newline="") as target_file:
            target_file.write(patched_source)
    except OSError as exc:
        raise PatchError(f"cannot write CAO Herdr backend {path}: {exc}") from exc
    return True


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


def _require_pinned_cao() -> None:
    try:
        version = importlib.metadata.version(CAO_PACKAGE)
    except importlib.metadata.PackageNotFoundError as exc:
        raise PatchError(f"installed package {CAO_PACKAGE!r} was not found") from exc
    if version != CAO_VERSION:
        raise PatchError(f"unsupported {CAO_PACKAGE} version {version!r}; expected {CAO_VERSION}")


def main(argv: list[str] | None = None) -> int:
    """Patch the Herdr backend used by this interpreter."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)
    try:
        _require_pinned_cao()
        target = installed_herdr_backend()
        changed = patch_herdr_backend(target)
    except PatchError as exc:
        print(f"patch_cao_opencode_herdr: {exc}", file=sys.stderr)
        return 1

    state = "patched" if changed else "already patched"
    print(f"CAO Herdr backend {state}: {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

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

# Keep this match deliberately narrow.  The patch must fail closed when CAO
# changes this condition, rather than silently editing a similar implementation.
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


class PatchError(RuntimeError):
    """Raised when the installed CAO source is absent or not recognized."""


def patch_herdr_backend(target: Path | str) -> bool:
    """Patch *target* and return whether its source changed.

    The operation recognizes only the exact CAO 2.4.1 condition above.  A
    source file that is already patched is accepted for idempotence; every
    other source shape is rejected without writing the file.
    """
    path = Path(target)
    try:
        with path.open("r", encoding="utf-8", newline="") as source_file:
            source = source_file.read()
    except (OSError, UnicodeError) as exc:
        raise PatchError(f"cannot read CAO Herdr backend {path}: {exc}") from exc

    expected_count = source.count(EXPECTED_CONDITION)
    patched_count = source.count(PATCHED_CONDITION)
    if patched_count:
        if patched_count != 1 or expected_count:
            raise PatchError(f"unexpected mixed or duplicate patch markers in {path}")
        return False
    if expected_count != 1:
        raise PatchError(
            f"unsupported CAO Herdr source in {path}: expected one exact 2.4.1 condition"
        )

    patched_source = source.replace(EXPECTED_CONDITION, PATCHED_CONDITION, 1)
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

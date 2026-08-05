#!/usr/bin/env python3
"""Show PR Watch terminal status with structured provider failures overlaid."""

from __future__ import annotations

import sys

from reap_sessions import pr_watch_terminals
from session_failures import load as load_failure


def main() -> int:
    try:
        terminals = list(pr_watch_terminals())
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if not terminals:
        print("No PR Watch CAO terminals.")
        return 0
    for session_name, terminal in terminals:
        terminal_id = str(terminal["id"])
        failure = load_failure(terminal_id)
        if failure:
            print(f"{session_name}/{terminal_id}: error (provider) — {failure['detail']}")
        else:
            print(f"{session_name}/{terminal_id}: {terminal.get('status') or 'unknown'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

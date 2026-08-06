#!/usr/bin/env python3
"""Release eviction pins for one pull request's babysitter checkouts."""
from __future__ import annotations

import sys
from pathlib import Path

import git_mirror
from cao_env import work_directory_name
from review_safety import SafetyError, canonicalize_pr_url


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] != "--pr":
        print("Usage: scripts/release-checkout.sh --pr URL", file=sys.stderr)
        return 2
    try:
        pr_url = canonicalize_pr_url(argv[1])
    except SafetyError as error:
        print(error, file=sys.stderr)
        return 2
    base = work_directory_name(pr_url, "")
    released = 0
    try:
        checkouts = tuple(git_mirror.checkouts_root().iterdir())
    except OSError:
        checkouts = ()
    for checkout in checkouts:
        if checkout.name != base and not checkout.name.startswith(base + "-"):
            continue
        marker = checkout / git_mirror.PIN_MARKER_NAME
        try:
            marker.unlink()
        except FileNotFoundError:
            continue
        print(f"released: {checkout.name}")
        released += 1
    if not released:
        print(f"No pinned checkout for {pr_url}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

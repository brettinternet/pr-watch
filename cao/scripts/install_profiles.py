#!/usr/bin/env python3
"""Install every PR Watch CAO profile for the configured provider."""

from __future__ import annotations

import os
import sys

from cao_env import PROFILE_NAMES, install_agent_profile, map_provider


def main(argv: list[str]) -> int:
    provider = argv[0] if argv else os.environ.get("PR_WATCH_PROVIDER") or "opencode"
    try:
        cao_provider = map_provider(provider)
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 2
    for profile_name in PROFILE_NAMES:
        install_agent_profile(profile_name, cao_provider)
        print(profile_name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

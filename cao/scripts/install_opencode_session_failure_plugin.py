#!/usr/bin/env python3
"""Install PR Watch's structured OpenCode failure reporter."""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path

from cao_env import cao_root

PLUGIN_NAME = "pr-watch-session-failure.js"


def install(config_dir: Path) -> Path:
    source = cao_root() / "plugins" / "opencode_session_failure.js"
    target = config_dir / "plugins" / PLUGIN_NAME
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    shutil.copyfile(source, target)
    target.chmod(0o600)
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config-dir", type=Path, default=Path.home() / ".aws" / "opencode")
    parsed = parser.parse_args(argv)
    print(install(parsed.config_dir).resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

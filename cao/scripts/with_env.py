from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Mapping, NoReturn

CAO_ROOT = Path(__file__).resolve().parent.parent
RUNTIME_TASKFILE = CAO_ROOT / "RuntimeTaskfile.yaml"
SCRUBBED_KEYS = {"PUSHOVER_TOKEN", "PUSHOVER_USER_KEY", "CAO_SERVER_PORT"}


def sanitized_environment(source: Mapping[str, str]) -> dict[str, str]:
    """Return the CAO runtime environment without inherited PR Watch config."""
    environment = {
        key: value
        for key, value in source.items()
        if not key.startswith("PR_WATCH_") and key not in SCRUBBED_KEYS
    }
    environment["CAO_HOME_DIR"] = str(CAO_ROOT / ".cao")
    return environment


def runtime_command(task_name: str, cli_args: list[str]) -> list[str]:
    return ["task", "--exit-code", "--taskfile", str(RUNTIME_TASKFILE), task_name, "--", *cli_args]


def main(argv: list[str]) -> NoReturn:
    if len(argv) < 2:
        raise SystemExit("Usage: with-env.sh TASK [ARG ...]")

    command = runtime_command(argv[1], argv[2:])
    os.execvpe(command[0], command, sanitized_environment(os.environ))


if __name__ == "__main__":
    main(sys.argv)

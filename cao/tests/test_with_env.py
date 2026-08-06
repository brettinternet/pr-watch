from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = ROOT / ".env"
RUNTIME_TASKFILE = ROOT / "RuntimeTaskfile.yaml"

import sys

sys.path.insert(0, str(ROOT / "scripts"))

import with_env  # noqa: E402


class WithEnvTests(unittest.TestCase):
    def test_sanitized_environment_removes_inherited_cao_configuration(self) -> None:
        environment = with_env.sanitized_environment(
            {
                "KEEP": "value",
                "PR_WATCH_REPOSITORY": "root/repository",
                "PR_WATCH_FUTURE": "must-not-leak",
                "PUSHOVER_TOKEN": "root-token",
                "PUSHOVER_USER_KEY": "root-user",
                "CAO_SERVER_PORT": "7777",
                "CAO_HOME_DIR": "/wrong/home",
            }
        )

        self.assertEqual(environment["KEEP"], "value")
        self.assertFalse(any(key.startswith("PR_WATCH_") for key in environment))
        self.assertNotIn("PUSHOVER_TOKEN", environment)
        self.assertNotIn("PUSHOVER_USER_KEY", environment)
        self.assertNotIn("CAO_SERVER_PORT", environment)
        self.assertEqual(environment["CAO_HOME_DIR"], str(ROOT / ".cao"))

    def test_runtime_command_preserves_task_and_cli_arguments(self) -> None:
        self.assertEqual(
            with_env.runtime_command("review:once", ["--repo", "owner/repository", "--", "--literal"]),
            [
                "task",
                "--exit-code",
                "--taskfile",
                str(RUNTIME_TASKFILE),
                "review:once",
                "--",
                "--repo",
                "owner/repository",
                "--",
                "--literal",
            ],
        )

    def test_runtime_taskfile_parses_dotenv_without_executing_values(self) -> None:
        sentinel = ROOT / ".with-env-sentinel"
        previous = ENV_FILE.read_bytes() if ENV_FILE.exists() else None
        try:
            ENV_FILE.write_text(
                'PR_WATCH_REVIEW_INSTRUCTIONS="$(touch ' + str(sentinel) + ')"\n', encoding="utf-8"
            )
            result = subprocess.run(
                ["task", "--taskfile", str(RUNTIME_TASKFILE), "create-env-file"],
                cwd=ROOT,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(sentinel.exists())
        finally:
            sentinel.unlink(missing_ok=True)
            if previous is None:
                ENV_FILE.unlink(missing_ok=True)
            else:
                ENV_FILE.write_bytes(previous)

    def test_runtime_taskfile_rejects_malformed_dotenv_before_running_tasks(self) -> None:
        previous = ENV_FILE.read_bytes() if ENV_FILE.exists() else None
        try:
            ENV_FILE.write_text('BROKEN="unterminated\n', encoding="utf-8")
            result = subprocess.run(
                ["task", "--taskfile", str(RUNTIME_TASKFILE), "create-env-file"],
                cwd=ROOT,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
        finally:
            if previous is None:
                ENV_FILE.unlink(missing_ok=True)
            else:
                ENV_FILE.write_bytes(previous)


if __name__ == "__main__":
    unittest.main()

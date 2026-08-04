from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = ROOT / ".env"
LOADER = ROOT / "scripts" / "with-env.sh"


class WithEnvTests(unittest.TestCase):
    def run_loader(self, dotenv: str | None, **environment: str) -> subprocess.CompletedProcess[str]:
        previous = ENV_FILE.read_bytes() if ENV_FILE.exists() else None
        try:
            if dotenv is None:
                ENV_FILE.unlink(missing_ok=True)
            else:
                ENV_FILE.write_text(dotenv)
            child_environment = os.environ.copy()
            child_environment.update(environment)
            return subprocess.run(
                [
                    str(LOADER),
                    sys.executable,
                    "-c",
                    "import os; assert os.environ.get('PR_WATCH_REPOSITORY') is None; assert os.environ.get('PR_WATCH_REQUIRED_CHECKS') is None",
                ],
                cwd=ROOT,
                env=child_environment,
                capture_output=True,
                text=True,
                check=False,
            )
        finally:
            if previous is None:
                ENV_FILE.unlink(missing_ok=True)
            else:
                ENV_FILE.write_bytes(previous)

    def test_inherited_root_scope_is_cleared_when_cao_scope_is_absent(self) -> None:
        result = self.run_loader(
            None,
            PR_WATCH_REPOSITORY="root/repository",
            PR_WATCH_REQUIRED_CHECKS="false",
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_dotenv_values_are_data_not_shell_code(self) -> None:
        sentinel = ROOT / ".with-env-sentinel"
        sentinel.unlink(missing_ok=True)
        value = f"literal spaces; $(touch {sentinel}); $HOME"
        try:
            previous = ENV_FILE.read_bytes() if ENV_FILE.exists() else None
            try:
                ENV_FILE.write_text(f"PR_WATCH_INSTRUCTIONS={value}\n")
                result = subprocess.run(
                    [
                        str(LOADER),
                        sys.executable,
                        "-c",
                        "import os; assert os.environ['PR_WATCH_INSTRUCTIONS'] == __import__('sys').argv[1]",
                        value,
                    ],
                    cwd=ROOT,
                    env={**os.environ, "PR_WATCH_REPOSITORY": "root/repository"},
                    capture_output=True,
                    text=True,
                    check=False,
                )
            finally:
                if previous is None:
                    ENV_FILE.unlink(missing_ok=True)
                else:
                    ENV_FILE.write_bytes(previous)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(sentinel.exists())
        finally:
            sentinel.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()

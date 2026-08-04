from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = ROOT / ".env"
LOADER = ROOT / "scripts" / "with-env.sh"
sys.path.insert(0, str(ROOT / "scripts"))

import with_env  # noqa: E402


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
        expected = f"literal spaces; $(touch {sentinel}); metachar"
        dotenv_value = expected
        try:
            previous = ENV_FILE.read_bytes() if ENV_FILE.exists() else None
            try:
                ENV_FILE.write_text(f"PR_WATCH_INSTRUCTIONS={dotenv_value}\n")
                result = subprocess.run(
                    [
                        str(LOADER),
                        sys.executable,
                        "-c",
                        "import os; assert os.environ['PR_WATCH_INSTRUCTIONS'] == __import__('sys').argv[1]",
                        expected,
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

    def test_inline_comments_quotes_escapes_and_export_match_dotenv(self) -> None:
        parsed = with_env.parse_dotenv(
            r'''PLAIN=before # comment
HASH="quoted # kept"
SINGLE='single # kept'
ESCAPED="quote \" slash \\ end"
export EXPORTED=works
EXPANDED=$PLAIN
BRACED=${PLAIN}
'''
        )
        self.assertEqual(parsed["PLAIN"], "before")
        self.assertEqual(parsed["HASH"], "quoted # kept")
        self.assertEqual(parsed["SINGLE"], "single # kept")
        self.assertEqual(parsed["ESCAPED"], 'quote " slash \\ end')
        self.assertEqual(parsed["EXPORTED"], "works")
        self.assertEqual(parsed["EXPANDED"], "before")
        self.assertEqual(parsed["BRACED"], "before")

    def test_multiline_quoted_instruction_preserves_newline(self) -> None:
        parsed = with_env.parse_dotenv('PR_WATCH_INSTRUCTIONS="first line\nsecond line"\n')
        self.assertEqual(parsed["PR_WATCH_INSTRUCTIONS"], "first line\nsecond line")

    def test_malformed_dotenv_assignment_is_rejected(self) -> None:
        with self.assertRaisesRegex(with_env.DotenvError, "invalid assignment on line 1"):
            with_env.parse_dotenv("BROKEN\n")
        with self.assertRaisesRegex(with_env.DotenvError, "unterminated quote on line 1"):
            with_env.parse_dotenv('BROKEN="unterminated\n')

    def test_installer_requires_complete_exact_version(self) -> None:
        task = shutil.which("task")
        if task is None:
            self.skipTest("task is not available")
        with tempfile.TemporaryDirectory() as directory:
            bin_dir = Path(directory) / "bin"
            bin_dir.mkdir()
            marker = Path(directory) / "installed"
            (bin_dir / "cao-server").write_text("#!/bin/sh\nexit 0\n")
            (bin_dir / "uv").write_text('#!/bin/sh\n: > "$MARKER"\n')
            for executable in (bin_dir / "cao-server", bin_dir / "uv"):
                executable.chmod(0o755)
            for version, installed in (
                ("2.4.1", False),
                ("2.4.1rc1", True),
                ("2.4.1.post1", True),
                ("2.4.1.1", True),
            ):
                marker.unlink(missing_ok=True)
                (bin_dir / "cao").write_text(f"#!/bin/sh\nprintf 'cao, version {version}\\n'\n")
                (bin_dir / "cao").chmod(0o755)
                result = subprocess.run(
                    [task, "--taskfile", "Taskfile.yaml", "install"],
                    cwd=ROOT,
                    env={
                        **os.environ,
                        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                        "MARKER": str(marker),
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(marker.exists(), installed, version)


if __name__ == "__main__":
    unittest.main()

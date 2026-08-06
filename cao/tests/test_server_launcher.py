from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "scripts" / "server.sh"


class ServerLauncherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.health = self.root / "healthy"
        self.launch = self.root / "launch"
        self.launch_environment = self.root / "launch-environment"
        self.events = self.root / "events"
        self._executable("curl", "#!/bin/sh\ntest -f \"$FAKE_HEALTH\"\n")
        self._executable(
            "cao-server",
            "#!/bin/sh\nprintf 'cao-server\\n' >> \"$FAKE_EVENTS\"\nprintf '%s\\n' \"$*\" > \"$FAKE_LAUNCH\"\nprintf '%s|%s\\n' \"${CAO_TERMINAL_BACKEND-}\" \"${CAO_HERDR_SESSION-}\" > \"$FAKE_LAUNCH_ENVIRONMENT\"\ntouch \"$FAKE_HEALTH\"\nexec sleep 30\n",
        )
        self._executable(
            "python",
            "#!/bin/sh\nprintf 'patcher:%s\\n' \"$*\" >> \"$FAKE_EVENTS\"\nexit \"${FAKE_PATCH_EXIT:-0}\"\n",
        )
        self._executable("herdr", "#!/bin/sh\nexit 0\n")
        self._executable("trash", "#!/bin/sh\nexec /bin/rm -f \"$@\"\n")
        self.environment = {
            "PATH": str(self.bin) + os.pathsep + "/usr/bin:/bin",
            "CAO_HOME_DIR": str(self.root / "cao-home"),
            "CAO_SERVER_PORT": "19983",
            "FAKE_HEALTH": str(self.health),
            "FAKE_LAUNCH": str(self.launch),
            "FAKE_LAUNCH_ENVIRONMENT": str(self.launch_environment),
            "FAKE_EVENTS": str(self.events),
        }

    def tearDown(self) -> None:
        self.run_server("stop")
        self.temporary.cleanup()

    def _executable(self, name: str, content: str) -> None:
        path = self.bin / name
        path.write_text(content, encoding="utf-8")
        path.chmod(0o755)

    def run_server(self, action: str, **overrides: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(SERVER), action],
            env={**self.environment, **overrides},
            text=True,
            capture_output=True,
            check=False,
        )

    def test_default_uses_herdr_and_one_shared_session(self) -> None:
        result = self.run_server("start")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.launch.read_text(encoding="utf-8"), "--port 19983 --terminal herdr\n")
        self.assertEqual(self.launch_environment.read_text(encoding="utf-8"), "herdr|pr-watch\n")
        self.assertEqual(
            (self.root / "cao-home" / "server-terminal-config").read_text(encoding="utf-8"),
            "backend=herdr\nherdr_session=pr-watch\n",
        )

    def test_patches_runtime_before_creating_server(self) -> None:
        result = self.run_server("start")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.events.read_text(encoding="utf-8").splitlines(),
            [f"patcher:{ROOT / 'scripts' / 'patch_cao_opencode_herdr.py'}", "cao-server"],
        )

    def test_patch_failure_prevents_server_creation(self) -> None:
        result = self.run_server("start", FAKE_PATCH_EXIT="7")

        self.assertEqual(result.returncode, 1)
        self.assertIn("runtime patch failed", result.stderr)
        self.assertFalse(self.launch.exists())
        self.assertFalse(self.health.exists())
        self.assertEqual(
            self.events.read_text(encoding="utf-8").splitlines(),
            [f"patcher:{ROOT / 'scripts' / 'patch_cao_opencode_herdr.py'}"],
        )

    def test_missing_runtime_python_prevents_server_creation(self) -> None:
        (self.bin / "python").unlink()

        result = self.run_server("start")

        self.assertEqual(result.returncode, 1)
        self.assertIn("Python interpreter not found beside cao-server", result.stderr)
        self.assertFalse(self.launch.exists())

    def test_tmux_clears_the_herdr_session(self) -> None:
        result = self.run_server(
            "start",
            PR_WATCH_TERMINAL_BACKEND="tmux",
            PR_WATCH_HERDR_SESSION="different-session",
            CAO_HERDR_SESSION="inherited-session",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.launch.read_text(encoding="utf-8"), "--port 19983 --terminal tmux\n")
        self.assertEqual(self.launch_environment.read_text(encoding="utf-8"), "tmux|\n")

    def test_changed_backend_restarts_the_project_server(self) -> None:
        self.assertEqual(self.run_server("start", PR_WATCH_TERMINAL_BACKEND="tmux").returncode, 0)

        result = self.run_server("start", PR_WATCH_TERMINAL_BACKEND="herdr", PR_WATCH_HERDR_SESSION="grouped")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Restarting CAO server", result.stdout)
        self.assertEqual(self.launch.read_text(encoding="utf-8"), "--port 19983 --terminal herdr\n")
        self.assertEqual(self.launch_environment.read_text(encoding="utf-8"), "herdr|grouped\n")

    def test_rejects_an_unknown_terminal_backend(self) -> None:
        result = self.run_server("start", PR_WATCH_TERMINAL_BACKEND="screen")

        self.assertEqual(result.returncode, 2)
        self.assertIn("must be herdr or tmux", result.stderr)

    def test_herdr_backend_requires_the_herdr_executable(self) -> None:
        (self.bin / "herdr").unlink()

        result = self.run_server("start")

        self.assertEqual(result.returncode, 1)
        self.assertIn("requires a working herdr executable", result.stderr)

    def test_herdr_backend_rejects_a_nonfunctional_herdr_executable(self) -> None:
        self._executable("herdr", "#!/bin/sh\nexit 1\n")

        result = self.run_server("start")

        self.assertEqual(result.returncode, 1)
        self.assertIn("requires a working herdr executable", result.stderr)


if __name__ == "__main__":
    unittest.main()

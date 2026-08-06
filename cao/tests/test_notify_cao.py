from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
NOTIFY = ROOT / "scripts" / "notify.sh"


class NotifyTests(unittest.TestCase):
    def run_notify(self, args: list[str], environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(NOTIFY), *args],
            env=environment,
            check=False,
            capture_output=True,
            text=True,
        )

    def test_hook_receives_permission_request_with_dashboard(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            capture = root / "hook.txt"
            hook = root / "hook.sh"
            hook.write_text(
                "#!/usr/bin/env bash\nprintf '%s|%s|%s|%s\\n' \"$PR_WATCH_EVENT\" \"$PR_WATCH_PR_URL\" \"$PR_WATCH_SESSION_NAME\" \"$PR_WATCH_DASHBOARD_URL\" > \"$CAPTURE\"\n",
                encoding="utf-8",
            )
            hook.chmod(0o755)
            environment = {**os.environ, "CAPTURE": str(capture)}
            result = self.run_notify(
                [
                    "--event",
                    "permission-required",
                    "--pr",
                    "https://github.com/acme/widgets/pull/7",
                    "--methods",
                    "hook",
                    "--hook",
                    str(hook),
                    "--dashboard-url",
                    "http://localhost:9889",
                    "--session-name",
                    "review-acme-widgets-7-head-seven",
                ],
                environment,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                capture.read_text(encoding="utf-8"),
                "permission-required|https://github.com/acme/widgets/pull/7|review-acme-widgets-7-head-seven|http://localhost:9889\n",
            )


    def test_hook_receives_delivery_failure_fields(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            capture = root / "hook.txt"
            hook = root / "hook.sh"
            hook.write_text(
                "#!/usr/bin/env bash\nprintf '%s|%s|%s|%s|%s\n' \"$PR_WATCH_EVENT\" \"$PR_WATCH_PR_URL\" \"$PR_WATCH_HEAD_OID\" \"$PR_WATCH_SESSION_NAME\" \"$PR_WATCH_DASHBOARD_URL\" > \"$CAPTURE\"\n",
                encoding="utf-8",
            )
            hook.chmod(0o755)
            state_dir = root / "state"
            environment = {**os.environ, "CAPTURE": str(capture)}
            result = self.run_notify(
                [
                    "--event",
                    "delivery-failed",
                    "--pr",
                    "https://github.com/acme/widgets/pull/7",
                    "--head-oid",
                    "head-seven",
                    "--state-dir",
                    str(state_dir),
                    "--methods",
                    "hook",
                    "--hook",
                    str(hook),
                    "--dashboard-url",
                    "http://localhost:9889",
                    "--session-name",
                    "review-acme-widgets-7-head-seven",
                ],
                environment,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                capture.read_text(encoding="utf-8"),
                "delivery-failed|https://github.com/acme/widgets/pull/7|head-seven|review-acme-widgets-7-head-seven|http://localhost:9889\n",
            )
            self.assertFalse((state_dir / "events.jsonl").exists())

    def test_pushover_and_macos_methods_both_run(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            commands = root / "bin"
            commands.mkdir()
            curl_capture = root / "curl.txt"
            osascript_capture = root / "osascript.txt"
            curl = commands / "curl"
            curl.write_text("#!/usr/bin/env bash\nprintf '%s\\n' \"$@\" > \"$CURL_CAPTURE\"\n", encoding="utf-8")
            curl.chmod(0o755)
            osascript = commands / "osascript"
            osascript.write_text("#!/usr/bin/env bash\nprintf '%s\\n' \"$@\" > \"$OSASCRIPT_CAPTURE\"\ncat >> \"$OSASCRIPT_CAPTURE\"\n", encoding="utf-8")
            osascript.chmod(0o755)
            environment = {
                **os.environ,
                "PATH": f"{commands}{os.pathsep}{os.environ['PATH']}",
                "PUSHOVER_TOKEN": "token",
                "PUSHOVER_USER_KEY": "user",
                "CURL_CAPTURE": str(curl_capture),
                "OSASCRIPT_CAPTURE": str(osascript_capture),
            }
            result = self.run_notify(
                [
                    "--event",
                    "permission-required",
                    "--pr",
                    "https://github.com/acme/widgets/pull/7",
                    "--methods",
                    "pushover,macos",
                    "--dashboard-url",
                    "http://localhost:9889",
                    "--session-name",
                    "review-acme-widgets-7-head-seven",
                ],
                environment,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("message=permission-required: https://github.com/acme/widgets/pull/7", curl_capture.read_text(encoding="utf-8"))
            self.assertIn("Session: review-acme-widgets-7-head-seven", osascript_capture.read_text(encoding="utf-8"))
            self.assertIn("Open dashboard: http://localhost:9889", osascript_capture.read_text(encoding="utf-8"))

    def test_require_method_reports_unconfigured_notifications(self) -> None:
        result = self.run_notify(
            [
                "--event",
                "permission-required",
                "--pr",
                "https://github.com/acme/widgets/pull/7",
                "--require-method",
            ],
            {key: value for key, value in os.environ.items() if key not in {"PR_WATCH_HOOK", "PUSHOVER_TOKEN", "PUSHOVER_USER_KEY", "PR_WATCH_NOTIFICATION_METHODS"}},
        )
        self.assertEqual(result.returncode, 3)

    def test_successful_method_prevents_partial_delivery_retry(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            commands = root / "bin"
            commands.mkdir()
            capture = root / "curl.txt"
            curl = commands / "curl"
            curl.write_text("#!/usr/bin/env bash\nprintf '%s\\n' \"$@\" > \"$CURL_CAPTURE\"\n", encoding="utf-8")
            curl.chmod(0o755)
            osascript = commands / "osascript"
            osascript.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
            osascript.chmod(0o755)
            environment = {
                **os.environ,
                "PATH": f"{commands}{os.pathsep}{os.environ['PATH']}",
                "PUSHOVER_TOKEN": "token",
                "PUSHOVER_USER_KEY": "user",
                "CURL_CAPTURE": str(capture),
            }
            result = self.run_notify(
                [
                    "--event",
                    "permission-required",
                    "--pr",
                    "https://github.com/acme/widgets/pull/7",
                    "--methods",
                    "pushover,macos",
                ],
                environment,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(capture.exists())


if __name__ == "__main__":
    unittest.main()

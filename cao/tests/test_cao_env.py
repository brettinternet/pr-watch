from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import cao_env  # noqa: E402


class CaoEnvironmentTests(unittest.TestCase):
    def test_paths_are_rooted_at_cao_directory(self) -> None:
        expected_root = ROOT
        self.assertEqual(cao_env.cao_root(), expected_root)

        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(cao_env.cao_home(), expected_root / ".cao")
            self.assertEqual(cao_env.control_dir(), expected_root / ".pr-watch" / "control")
            self.assertEqual(cao_env.default_state_dir("review-requests"), expected_root / ".pr-watch" / "review-requests")
            self.assertEqual(cao_env.default_state_dir("owned-prs"), expected_root / ".pr-watch" / "owned-prs")

    def test_environment_overrides_are_respected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "cao-home"
            control = Path(directory) / "control"
            with mock.patch.dict(
                os.environ,
                {"CAO_HOME_DIR": str(home), "PR_WATCH_CONTROL_DIR": str(control)},
                clear=True,
            ):
                self.assertEqual(cao_env.cao_home(), home)
                self.assertEqual(cao_env.control_dir(), control)

    def test_notification_methods_resolve_and_validate_prerequisites(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            hook = root / "custom-hook.sh"
            hook.write_text("#!/bin/sh\n", encoding="utf-8")
            hook.chmod(0o755)
            self.assertEqual(
                cao_env.resolve_notification_hook(str(hook), env={}, root=root),
                str(hook),
            )
            self.assertEqual(
                cao_env.resolve_notification_methods(env={"PUSHOVER_TOKEN": "token", "PUSHOVER_USER_KEY": "user"}, root=root),
                ("pushover",),
            )
            self.assertEqual(
                cao_env.resolve_notification_methods(
                    env={"PR_WATCH_HOOK": str(hook), "PUSHOVER_TOKEN": "token", "PUSHOVER_USER_KEY": "user"}, root=root
                ),
                ("hook",),
            )
            self.assertEqual(
                cao_env.resolve_notification_methods("pushover,macos", env={"PUSHOVER_TOKEN": "token", "PUSHOVER_USER_KEY": "user"}, root=root),
                ("pushover", "macos"),
            )
            with self.assertRaisesRegex(ValueError, "requires PR_WATCH_HOOK"):
                cao_env.resolve_notification_methods("hook", env={}, root=root)
            with self.assertRaisesRegex(ValueError, "Set both PUSHOVER_TOKEN"):
                cao_env.resolve_notification_methods("pushover", env={"PUSHOVER_TOKEN": "token"}, root=root)
            with self.assertRaisesRegex(ValueError, "Unsupported notification method"):
                cao_env.resolve_notification_methods("email", env={}, root=root)

    def test_unknown_state_kind_and_provider_fail_closed(self) -> None:
        with self.assertRaises(ValueError):
            cao_env.default_state_dir("other")
        self.assertEqual(cao_env.map_provider("claude"), "claude_code")
        self.assertEqual(cao_env.map_provider("codex"), "codex")
        self.assertEqual(cao_env.map_provider("mock"), "mock_cli")
        with self.assertRaises(ValueError):
            cao_env.map_provider("omp")
    def test_opencode_maps_to_cao_provider(self) -> None:
        self.assertEqual(cao_env.map_provider("opencode"), "opencode_cli")

    def test_work_session_name_identifies_pr_and_revision(self) -> None:
        self.assertEqual(
            cao_env.work_session_name(
                "review", "https://github.com/acme/widgets/pull/7", "a1b2c3d4e5f6g7h8"
            ),
            "review-acme-widgets-7-a1b2c3d4e5f6",
        )
        self.assertEqual(
            cao_env.work_session_name(
                "babysit", "https://github.com/acme/widgets/pull/7", ""
            ),
            "babysit-acme-widgets-7",
        )
        self.assertNotEqual(
            cao_env.work_session_name("review", "https://github.com/acme/widgets/pull/7", "!!!!"),
            cao_env.work_session_name("review", "https://github.com/acme/widgets/pull/7", ""),
        )

    def test_work_directory_name_matches_session_revision(self) -> None:
        pr_url = "https://github.com/acme/widgets/pull/7"
        self.assertEqual(cao_env.work_directory_name(pr_url, "a1b2c3d4e5f6g7h8"), "acme-widgets-7-a1b2c3d4e5f6")
        self.assertEqual(cao_env.work_directory_name(pr_url, ""), "acme-widgets-7")
        self.assertTrue(cao_env.work_directory_name(pr_url, "!!!!").endswith(cao_env.work_session_name("review", pr_url, "!!!!").rsplit("-", 1)[1]))


    def test_cao_command_injects_project_home_and_preserves_kwargs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "cao-home"
            with mock.patch.dict(os.environ, {"CAO_HOME_DIR": str(home)}, clear=True), mock.patch(
                "cao_env.subprocess.run"
            ) as run:
                cao_env.cao_command(["session", "list"], env={"EXTRA": "yes"}, capture_output=True, text=True)

            run.assert_called_once()
            command, = run.call_args.args
            kwargs = run.call_args.kwargs
            self.assertEqual(command, ["cao", "session", "list"])
            self.assertEqual(kwargs["env"]["CAO_HOME_DIR"], str(home))
            self.assertEqual(kwargs["env"]["CAO_API_PORT"], "9889")
            self.assertEqual(kwargs["env"]["EXTRA"], "yes")
            self.assertTrue(kwargs["capture_output"])
            self.assertTrue(kwargs["text"])

    def test_cao_command_maps_server_port_to_api_port(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"CAO_SERVER_PORT": "19999"},
            clear=True,
        ), mock.patch("cao_env.subprocess.run") as run:
            cao_env.cao_command(["session", "list"])

        self.assertEqual(run.call_args.kwargs["env"]["CAO_API_PORT"], "19999")

    def test_cao_server_command_is_not_prefixed(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch("cao_env.subprocess.run") as run:
            cao_env.cao_command(["cao-server", "--port", "9889"])

        self.assertEqual(run.call_args.args[0], ["cao-server", "--port", "9889"])

    def test_install_agent_profile_materializes_optional_model_and_effort(self) -> None:
        installed_profiles: list[str] = []
        installed_commands: list[list[str]] = []

        def capture(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            installed_commands.append(command)
            installed_profiles.append(Path(command[1]).read_text(encoding="utf-8"))
            return subprocess.CompletedProcess(command, 0, "", "")

        with mock.patch.object(cao_env, "cao_command", side_effect=capture):
            cao_env.install_agent_profile(
                "pr-watch-reviewer", "opencode_cli", "anthropic/claude-sonnet-4-6", "high"
            )
            cao_env.install_agent_profile("pr-watch-babysitter", "opencode_cli")

        self.assertIn('model: "anthropic/claude-sonnet-4-6"', installed_profiles[0])
        self.assertIn('variant: "high"', installed_profiles[0])
        self.assertNotIn("model:", installed_profiles[1])
        self.assertNotIn("variant:", installed_profiles[1])
        self.assertTrue(all(["--provider", "opencode_cli"] == command[-2:] for command in installed_commands))

    def test_install_agent_profile_rejects_effort_without_opencode_model(self) -> None:
        with self.assertRaisesRegex(ValueError, "explicit model"):
            cao_env.install_agent_profile("pr-watch-reviewer", "opencode_cli", effort="high")
        with self.assertRaisesRegex(ValueError, "opencode provider"):
            cao_env.install_agent_profile("pr-watch-reviewer", "claude_code", "sonnet", "high")

    def test_install_agent_profile_reports_command_failure(self) -> None:
        with mock.patch.object(cao_env, "cao_command", side_effect=FileNotFoundError("cao")):
            with self.assertRaisesRegex(RuntimeError, "Unable to install CAO profile pr-watch-reviewer"):
                cao_env.install_agent_profile("pr-watch-reviewer", "opencode_cli")

    def test_parse_session_name_is_safe(self) -> None:
        self.assertEqual(
            cao_env.parse_session_name("Starting\nSession created: review-123\n"),
            "review-123",
        )
        self.assertEqual(cao_env.parse_session_name("Session created:\n"), "")
        self.assertEqual(cao_env.parse_session_name("Session creation failed"), "")


if __name__ == "__main__":
    unittest.main()

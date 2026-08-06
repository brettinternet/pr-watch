from __future__ import annotations

import hashlib
import shlex
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import dispatch_babysit  # noqa: E402
import dispatch_review  # noqa: E402
import git_mirror  # noqa: E402
import pr_context  # noqa: E402
import instruction_policy  # noqa: E402
import watch_owned_prs  # noqa: E402
import watch_review_requests  # noqa: E402


PR = "https://github.com/acme/widgets/pull/7"


class DispatchCaoTests(unittest.TestCase):
    def setUp(self) -> None:
        self.real_write_pr_context = dispatch_review.write_pr_context
        self.real_write_numbered_diff = dispatch_review.write_numbered_diff
        self._checkout = mock.patch.object(
            dispatch_review,
            "materialize_worktree",
            side_effect=lambda _pr_url, _head_oid, workdir: workdir / "repo",
        )
        self._context = mock.patch.object(dispatch_review, "write_pr_context")
        self._diff = mock.patch.object(dispatch_review, "write_numbered_diff", side_effect=lambda _pr_url, workdir: workdir / "context" / "diff.txt")
        self._mirror_root = mock.patch.object(git_mirror, "cao_root", side_effect=lambda: dispatch_review.cao_root())
        self._checkout.start()
        self._context.start()
        self._diff.start()
        self._babysit_checkout = mock.patch.object(
            dispatch_babysit,
            "materialize_babysit_worktree",
            side_effect=lambda _pr_url, _head_oid, workdir: workdir / "repo",
        )
        self._babysit_context = mock.patch.object(dispatch_babysit, "write_pr_context")
        self.babysit_checkout = self._babysit_checkout.start()
        self._babysit_context.start()
        self._mirror_root.start()

    def tearDown(self) -> None:
        self._babysit_context.stop()
        self._babysit_checkout.stop()
        self._mirror_root.stop()
        self._diff.stop()
        self._context.stop()
        self._checkout.stop()
    def test_provider_validation_rejects_omp(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            values, code = dispatch_review.parse_args(["--provider", "omp"])
            self.assertIsNone(values)
            self.assertEqual(code, 2)
            values, code = dispatch_babysit.parse_args(["--provider", "omp"])
            self.assertIsNone(values)
            self.assertEqual(code, 2)
    def test_dispatch_defaults_and_help_use_opencode(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            review_values, review_code = dispatch_review.parse_args([])
            babysit_values, babysit_code = dispatch_babysit.parse_args([])
        self.assertEqual(review_code, 0)
        self.assertEqual(babysit_code, 0)
        assert review_values is not None
        assert babysit_values is not None
        self.assertEqual(review_values["provider"], "opencode")
        self.assertEqual(review_values["model"], "")
        self.assertEqual(babysit_values["provider"], "opencode")
        self.assertEqual(babysit_values["model"], "")
        self.assertIn("default: opencode", dispatch_review.USAGE)
        self.assertIn("default: provider active model", dispatch_review.USAGE)
        self.assertIn("default: opencode", dispatch_babysit.USAGE)
        self.assertIn("default: provider active model", dispatch_babysit.USAGE)

    def test_model_configuration_accepts_environment_and_cli_override(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "PR_WATCH_REVIEW_MODEL": "openai/gpt-5.4",
                "PR_WATCH_REVIEW_EFFORT": "medium",
                "PR_WATCH_REVIEW_ESCALATION_MODEL": "anthropic/claude-opus-4-6",
                "PR_WATCH_REVIEW_ESCALATION_EFFORT": "max",
                "PR_WATCH_BABYSIT_MODEL": "anthropic/claude-sonnet-4-6",
                "PR_WATCH_BABYSIT_EFFORT": "high",
                "PR_WATCH_BABYSIT_ESCALATION_MODEL": "anthropic/claude-opus-4-6",
                "PR_WATCH_BABYSIT_ESCALATION_EFFORT": "max",
            },
            clear=True,
        ):
            review_values, review_code = dispatch_review.parse_args(
                ["--model", "openai/gpt-5.5", "--effort", "high"]
            )
            babysit_values, babysit_code = dispatch_babysit.parse_args([])

        self.assertEqual(review_code, 0)
        self.assertEqual(babysit_code, 0)
        assert review_values is not None
        assert babysit_values is not None
        self.assertEqual(review_values["model"], "openai/gpt-5.5")
        self.assertEqual(review_values["effort"], "high")
        self.assertEqual(review_values["escalation_model"], "anthropic/claude-opus-4-6")
        self.assertEqual(review_values["escalation_effort"], "max")
        self.assertEqual(babysit_values["model"], "anthropic/claude-sonnet-4-6")
        self.assertEqual(babysit_values["effort"], "high")
        self.assertEqual(babysit_values["escalation_model"], "anthropic/claude-opus-4-6")
        self.assertEqual(babysit_values["escalation_effort"], "max")


    def test_review_launch_uses_fixed_profile_provider_workdir_and_records_session(self) -> None:
        with tempfile.TemporaryDirectory() as fixture, tempfile.TemporaryDirectory() as state:
            fixture_root = Path(fixture)
            with mock.patch.dict(
                os.environ,
                {
                    "PR_WATCH_REPOSITORY": "acme/widgets",
                    "PR_WATCH_REVIEW_MODEL": "openai/gpt-5.4",
                    "CAO_SERVER_PORT": "9988",
                },
                clear=True,
            ), mock.patch.object(dispatch_review, "cao_root", return_value=fixture_root), mock.patch.object(
                dispatch_review, "control_dir", return_value=fixture_root / "control"
            ), mock.patch.object(dispatch_review, "compose_instructions", return_value="review instructions"
            ), mock.patch.object(
                dispatch_review,
                "reserve_dispatch_and_issue_authorization",
                return_value="authorization-token",
            ) as authorize, mock.patch.object(dispatch_review, "bind_gate_session") as bind, mock.patch.object(
                dispatch_review,
                "cao_command",
                return_value=subprocess.CompletedProcess(
                    ["cao"], 0, "Session created: cao-review-session\n", ""
                ),
            ) as launch, mock.patch.object(dispatch_review.subprocess, "run") as notify, mock.patch.object(
                dispatch_review, "install_agent_profile"
            ) as install:
                self.assertEqual(
                    dispatch_review.main(
                        [
                            "--pr",
                            PR,
                            "--repo",
                            "acme/widgets",
                            "--provider",
                            "mock",
                            "--post-mode",
                            "approval",
                            "--escalation-model",
                            "anthropic/claude-opus-4-6",
                            "--head-oid",
                            "head-seven",
                            "--direct-reviewer",
                            "Brett",
                            "--state-dir",
                            state,
                        ]
                    ),
                    0,
                )
            self.assertEqual(
                install.call_args_list,
                [
                    mock.call("pr-watch-reviewer", "mock_cli", "openai/gpt-5.4", ""),
                    mock.call("pr-watch-consultant", "mock_cli", "anthropic/claude-opus-4-6", ""),
                ],
            )
            command = launch.call_args.args[0]
            self.assertEqual(
                command[:13],
                [
                    "launch",
                    "--agents",
                    "pr-watch-reviewer",
                    "--session-name",
                    "review-acme-widgets-7-head-seven",
                    "--provider",
                    "mock_cli",
                    "--headless",
                    "--async",
                    "--auto-approve",
                    "--env",
                    f"PR_WATCH_SESSION_FAILURE_DIR={dispatch_review.failure_dir()}",
                    "--working-directory",
                ],
            )
            self.assertEqual(command[13], str(fixture_root / ".work" / "checkouts" / "acme-widgets-7-head-seven"))
            message = command[-1]
            authorization_file = Path(command[13]).resolve() / "context" / "authorization"
            authorization_file_arg = shlex.quote(str(authorization_file))
            self.assertIn("PR URL: https://github.com/acme/widgets/pull/7", message)
            self.assertIn("Head OID: head-seven", message)
            self.assertNotIn("authorization-token", message)
            self.assertIn(f"Authorization file: --authorization-file {authorization_file_arg}", message)
            self.assertEqual(message.count(f"--authorization-file {authorization_file_arg}"), 3)
            self.assertIn("Post mode: approval", message)
            self.assertIn("review instructions", message)
            self.assertIn(str(fixture_root / "scripts" / "publish-review.sh"), message)
            self.assertIn(str(fixture_root / "scripts" / "request-review-approval.sh"), message)
            self.assertIn(str(Path(state).resolve()), message)
            self.assertIn("Direct reviewer: brett", message)
            self.assertTrue((fixture_root / ".work" / "checkouts" / "acme-widgets-7-head-seven").is_dir())
            self.assertTrue(authorization_file.is_file())
            self.assertEqual(authorization_file.read_text(encoding="utf-8"), "authorization-token\n")
            self.assertEqual(stat.S_IMODE(authorization_file.stat().st_mode), 0o600)

            self.assertIn("Escalation model: anthropic/claude-opus-4-6", message)
            record = json.loads((Path(state) / "dispatches.jsonl").read_text(encoding="utf-8"))
            self.assertEqual(record["session_name"], "cao-review-session")
            self.assertEqual(record["dashboard_url"], "http://localhost:9988")
            self.assertEqual(record["direct_reviewer"], "brett")
            self.assertEqual(record["state_dir"], str(Path(state).resolve()))
            self.assertEqual(record["authorization_digest"], hashlib.sha256(b"authorization-token").hexdigest())
            indexed = json.loads((fixture_root / "control" / "session-dispatches.jsonl").read_text(encoding="utf-8"))
            self.assertEqual(indexed["session_name"], "cao-review-session")
            self.assertTrue(authorize.call_args.kwargs["inline_comments"])
            bind.assert_called_once()
            self.assertEqual(bind.call_args.args[:2], ("authorization-token", "cao-review-session"))
            notify.assert_called_once()

    def test_review_launch_failure_records_stderr_and_does_not_mark_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as fixture, tempfile.TemporaryDirectory() as state:
            with mock.patch.dict(os.environ, {"PR_WATCH_REPOSITORY": "acme/widgets"}, clear=True), mock.patch.object(
                dispatch_review, "cao_root", return_value=Path(fixture)
            ), mock.patch.object(dispatch_review, "compose_instructions", return_value="instructions"), mock.patch.object(
                dispatch_review,
                "reserve_dispatch_and_issue_authorization",
                return_value="authorization-token",
            ), mock.patch.object(
                dispatch_review,
                "cao_command",
                return_value=subprocess.CompletedProcess(["cao"], 1, "", "launch failed"),
            ), mock.patch.object(dispatch_review, "install_agent_profile"), mock.patch.object(dispatch_review.subprocess, "run"):
                self.assertEqual(
                    dispatch_review.main(["--pr", PR, "--repo", "acme/widgets", "--head-oid", "head-seven", "--state-dir", state]),
                    1,
                )
            records = [json.loads(line) for line in (Path(state) / "events.jsonl").read_text().splitlines()]
            self.assertEqual(records[-1]["event"], "failed")
            self.assertEqual(records[-1]["error"], "launch failed")
            self.assertFalse((Path(state) / "dispatches.jsonl").exists())

    def test_authorization_file_write_failure_records_failed_dispatch_without_launching_reviewer(self) -> None:
        with tempfile.TemporaryDirectory() as fixture, tempfile.TemporaryDirectory() as state:
            with mock.patch.dict(os.environ, {"PR_WATCH_REPOSITORY": "acme/widgets"}, clear=True), mock.patch.object(
                dispatch_review, "cao_root", return_value=Path(fixture)
            ), mock.patch.object(dispatch_review, "compose_instructions", return_value="instructions"), mock.patch.object(
                dispatch_review,
                "reserve_dispatch_and_issue_authorization",
                return_value="authorization-token",
            ), mock.patch.object(
                dispatch_review,
                "write_authorization_file",
                side_effect=OSError("permission denied"),
            ), mock.patch.object(dispatch_review, "cao_command") as launch, mock.patch.object(
                dispatch_review, "install_agent_profile"
            ):
                self.assertEqual(
                    dispatch_review.main(["--pr", PR, "--repo", "acme/widgets", "--head-oid", "head-seven", "--state-dir", state]),
                    1,
                )
            launch.assert_not_called()
            records = [json.loads(line) for line in (Path(state) / "events.jsonl").read_text().splitlines()]
            self.assertEqual(records[-1]["event"], "failed")
            self.assertEqual(records[-1]["error"], "Could not write review authorization file: permission denied")

    def test_checkout_failure_records_failed_dispatch_without_launching_reviewer(self) -> None:
        with tempfile.TemporaryDirectory() as fixture, tempfile.TemporaryDirectory() as state:
            fixture_root = Path(fixture)
            with mock.patch.dict(os.environ, {"PR_WATCH_REPOSITORY": "acme/widgets"}, clear=True), mock.patch.object(
                dispatch_review, "cao_root", return_value=fixture_root
            ), mock.patch.object(dispatch_review, "compose_instructions", return_value="instructions"), mock.patch.object(
                dispatch_review, "reserve_dispatch_and_issue_authorization", return_value="authorization-token"
            ), mock.patch.object(dispatch_review, "materialize_worktree", side_effect=RuntimeError("clone failed")), mock.patch.object(
                dispatch_review, "cao_command"
            ) as launch, mock.patch.object(dispatch_review, "install_agent_profile"):
                self.assertEqual(
                    dispatch_review.main(["--pr", PR, "--repo", "acme/widgets", "--head-oid", "head-seven", "--state-dir", state]),
                    1,
                )
            launch.assert_not_called()
            records = [json.loads(line) for line in (Path(state) / "events.jsonl").read_text().splitlines()]
            self.assertEqual(records[-1]["error"], "clone failed")

    def test_diff_evidence_failure_records_failed_dispatch_without_launching_reviewer(self) -> None:
        with tempfile.TemporaryDirectory() as fixture, tempfile.TemporaryDirectory() as state:
            fixture_root = Path(fixture)
            with mock.patch.dict(os.environ, {"PR_WATCH_REPOSITORY": "acme/widgets"}, clear=True), mock.patch.object(
                dispatch_review, "cao_root", return_value=fixture_root
            ), mock.patch.object(dispatch_review, "compose_instructions", return_value="instructions"), mock.patch.object(
                dispatch_review, "reserve_dispatch_and_issue_authorization", return_value="authorization-token"
            ), mock.patch.object(dispatch_review, "write_numbered_diff", side_effect=dispatch_review.SafetyError("bad diff response")), mock.patch.object(
                dispatch_review, "cao_command"
            ) as launch, mock.patch.object(dispatch_review, "install_agent_profile"):
                self.assertEqual(
                    dispatch_review.main(["--pr", PR, "--repo", "acme/widgets", "--head-oid", "head-seven", "--state-dir", state]),
                    1,
                )
            launch.assert_not_called()
            records = [json.loads(line) for line in (Path(state) / "events.jsonl").read_text().splitlines()]
            self.assertEqual(records[-1]["error"], "bad diff response")


    def test_review_context_writes_intent_and_threads_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            intent = subprocess.CompletedProcess([], 0, '{"title":"Intent","body":"Body","closingIssuesReferences":[]}', "")
            threads = subprocess.CompletedProcess([], 0, '{"data":{"repository":{"pullRequest":{"reviewThreads":{"nodes":[]}}}}}', "")
            with mock.patch.object(pr_context, "run_checked", side_effect=[intent, threads]) as run:
                self.real_write_pr_context(PR, workdir)
            self.assertEqual(json.loads((workdir / "context" / "intent.json").read_text()), {"title": "Intent", "body": "Body", "closingIssuesReferences": []})
            self.assertEqual(json.loads((workdir / "context" / "threads.json").read_text()), {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": []}}}}})
            self.assertEqual(run.call_args_list[0].args[0], ["gh", "pr", "view", PR, "--json", "title,body,closingIssuesReferences"])

    def test_numbered_diff_contains_renderable_and_binary_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            pr_context,
            "changed_files",
            return_value=[
                {"filename": "src/example.py", "patch": "@@ -1 +1,2 @@\n-old\n+new\n+next\n"},
                {"filename": "image.png"},
            ],
        ):
            diff_file = self.real_write_numbered_diff(PR, Path(directory))
            rendered = diff_file.read_text(encoding="utf-8")
        self.assertIn("## File: 'src/example.py'", rendered)
        self.assertIn("__new hunk__\n1 +new\n2 +next", rendered)
        self.assertIn("__old hunk__\n-old", rendered)
        self.assertIn("## File: 'image.png'\nChanged but not renderable as a text patch.", rendered)

    def test_review_message_forwards_pushover_method_to_approval_and_notify(self) -> None:
        with tempfile.TemporaryDirectory() as fixture, tempfile.TemporaryDirectory() as state:
            fixture_root = Path(fixture)
            environment = {
                "PR_WATCH_REPOSITORY": "acme/widgets",
                "PUSHOVER_TOKEN": "token",
                "PUSHOVER_USER_KEY": "user",
            }
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                dispatch_review, "cao_root", return_value=fixture_root
            ), mock.patch.object(dispatch_review, "compose_instructions", return_value="instructions"), mock.patch.object(
                dispatch_review, "reserve_dispatch_and_issue_authorization", return_value="authorization-token"
            ), mock.patch.object(dispatch_review, "bind_gate_session"), mock.patch.object(
                dispatch_review,
                "cao_command",
                return_value=subprocess.CompletedProcess(["cao"], 0, "Session created: review-session\n", ""),
            ) as launch, mock.patch.object(dispatch_review, "install_agent_profile") as install, mock.patch.object(dispatch_review.subprocess, "run"):
                self.assertEqual(
                    dispatch_review.main(
                        [
                            "--pr",
                            PR,
                            "--repo",
                            "acme/widgets",
                            "--provider",
                            "mock",
                            "--post-mode",
                            "approval",
                            "--head-oid",
                            "head-seven",
                            "--state-dir",
                            state,
                        ]
                    ),
                    0,
                )
            message = launch.call_args.args[0][-1]
            self.assertIn('--methods "pushover"', message)
            self.assertIn("request-review-approval.sh", message)
            self.assertIn("notify.sh --event reviewed", message)
            self.assertIn("Escalation model: none", message)
            install.assert_called_once_with("pr-watch-reviewer", "mock_cli", "", "")
    def test_babysit_dispatch_writes_context_and_pinned_checkout_into_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as fixture, tempfile.TemporaryDirectory() as state:
            fixture_root = Path(fixture)
            with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
                dispatch_babysit, "cao_root", return_value=fixture_root
            ), mock.patch.object(git_mirror, "cao_root", return_value=fixture_root), mock.patch.object(
                dispatch_babysit, "compose_instructions", return_value="babysit instructions"
            ), mock.patch.object(
                dispatch_babysit,
                "cao_command",
                return_value=subprocess.CompletedProcess(["cao"], 0, "Session created: babysit-session\n", ""),
            ) as launch, mock.patch.object(dispatch_babysit, "install_agent_profile") as install, mock.patch.object(
                dispatch_babysit.subprocess, "run"
            ):
                self.assertEqual(
                    dispatch_babysit.main(
                        [
                            "--pr",
                            PR,
                            "--all-repositories",
                            "--reviewer",
                            "@octocat",
                            "--provider",
                            "claude",
                            "--escalation-model",
                            "anthropic/claude-opus-4-6",
                            "--head-oid",
                            "head-seven",
                            "--state-dir",
                            state,
                        ]
                    ),
                    0,
                )
            self.assertEqual(
                install.call_args_list,
                [
                    mock.call("pr-watch-babysitter", "claude_code", "", ""),
                    mock.call("pr-watch-consultant", "claude_code", "anthropic/claude-opus-4-6", ""),
                ],
            )
            command = launch.call_args.args[0]
            self.assertEqual(
                command[0:13],
                [
                    "launch",
                    "--agents",
                    "pr-watch-babysitter",
                    "--session-name",
                    "babysit-acme-widgets-7-head-seven",
                    "--provider",
                    "claude_code",
                    "--headless",
                    "--async",
                    "--auto-approve",
                    "--env",
                    f"PR_WATCH_SESSION_FAILURE_DIR={dispatch_babysit.failure_dir()}",
                    "--working-directory",
                ],
            )
            self.assertEqual(command[13], str(fixture_root / ".work" / "checkouts" / "acme-widgets-7-head-seven"))
            self.assertIn("Reviewer: octocat", command[-1])
            self.assertIn("babysit instructions", command[-1])
            self.assertIn("--event babysit-ready", command[-1])
            self.assertIn("--event babysit-blocked", command[-1])
            self.assertNotIn("babysit-ready|babysit-blocked", command[-1])
            self.assertIn(str(fixture_root / "scripts" / "notify.sh"), command[-1])
            self.assertIn("Repository checkout:", command[-1])
            self.assertIn("PR intent:", command[-1])
            self.assertIn("Review threads:", command[-1])
            self.assertIn("--pin-checkout", command[-1])
            self.assertEqual(self.babysit_checkout.call_args.args[:2], (PR, "head-seven"))
            self.assertIn("Escalation model: anthropic/claude-opus-4-6", command[-1])
            record = json.loads((Path(state) / "dispatches.jsonl").read_text(encoding="utf-8"))
            self.assertEqual(record["session_name"], "babysit-session")
    def test_babysit_message_forwards_explicit_hook_to_final_notify(self) -> None:
        with tempfile.TemporaryDirectory() as fixture, tempfile.TemporaryDirectory() as state:
            fixture_root = Path(fixture)
            hook = fixture_root / 'hook"$(touch marker).sh'
            hook.write_text("#!/bin/sh\n", encoding="utf-8")
            hook.chmod(0o755)
            with mock.patch.dict(os.environ, {"PR_WATCH_NOTIFICATION_METHODS": "hook"}, clear=True), mock.patch.object(
                dispatch_babysit, "cao_root", return_value=fixture_root
            ), mock.patch.object(dispatch_babysit, "compose_instructions", return_value="instructions"), mock.patch.object(
                dispatch_babysit,
                "cao_command",
                return_value=subprocess.CompletedProcess(["cao"], 0, "Session created: babysit-session\n", ""),
            ) as launch, mock.patch.object(dispatch_babysit, "install_agent_profile") as install, mock.patch.object(dispatch_babysit.subprocess, "run"):
                self.assertEqual(
                    dispatch_babysit.main(
                        [
                            "--pr",
                            PR,
                            "--all-repositories",
                            "--provider",
                            "mock",
                            "--hook",
                            str(hook),
                            "--head-oid",
                            "head-seven",
                            "--state-dir",
                            state,
                        ]
                    ),
                    0,
                )
            message = launch.call_args.args[0][-1]
            self.assertIn(f"--hook {shlex.quote(str(hook))}", message)
            self.assertIn('--methods "hook"', message)
            self.assertIn("Escalation model: none", message)
            install.assert_called_once_with("pr-watch-babysitter", "mock_cli", "", "")

    def test_babysit_checkout_failure_records_failed_dispatch_without_launching(self) -> None:
        self.babysit_checkout.side_effect = RuntimeError("checkout failed")
        with tempfile.TemporaryDirectory() as fixture, tempfile.TemporaryDirectory() as state:
            with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
                dispatch_babysit, "cao_root", return_value=Path(fixture)
            ), mock.patch.object(dispatch_babysit, "install_agent_profile"), mock.patch.object(
                dispatch_babysit, "cao_command"
            ) as launch:
                self.assertEqual(
                    dispatch_babysit.main(["--pr", PR, "--all-repositories", "--head-oid", "head-seven", "--state-dir", state]),
                    1,
                )
            launch.assert_not_called()
            records = [json.loads(line) for line in (Path(state) / "events.jsonl").read_text().splitlines()]
            self.assertEqual(records[-1]["event"], "failed")
            self.assertEqual(records[-1]["error"], "checkout failed")

    def test_babysit_dispatch_rejects_out_of_scope_pr_and_emergency_latch(self) -> None:
        with tempfile.TemporaryDirectory() as state, tempfile.TemporaryDirectory() as control:
            with mock.patch.dict(os.environ, {"PR_WATCH_CONTROL_DIR": control}, clear=True), mock.patch.object(
                dispatch_babysit, "cao_command"
            ) as launch:
                self.assertEqual(
                    dispatch_babysit.main(
                        ["--pr", PR, "--repo", "other/widgets", "--head-oid", "head-seven", "--state-dir", state]
                    ),
                    77,
                )
            launch.assert_not_called()
            Path(control, "emergency-stop.json").write_text('{"activated_at":"now"}', encoding="utf-8")
            with mock.patch.dict(
                os.environ, {"PR_WATCH_CONTROL_DIR": control}, clear=True
            ), mock.patch.object(dispatch_babysit, "cao_command") as launch:
                self.assertEqual(
                    dispatch_babysit.main(
                        ["--pr", PR, "--repo", "acme/widgets", "--head-oid", "head-seven", "--state-dir", state]
                    ),
                    77,
                )
            launch.assert_not_called()

    def test_babysit_watcher_and_dispatcher_share_policy_hash_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as fixture, tempfile.TemporaryDirectory() as state, tempfile.TemporaryDirectory() as inputs:
            fixture_root = Path(fixture)
            input_root = Path(inputs)
            voice = input_root / "voice.md"
            voice.write_text("Voice.", encoding="utf-8")
            task = input_root / "task.md"
            task.write_text("Shared task.", encoding="utf-8")
            hook = input_root / "hook.sh"
            hook.write_text("#!/bin/sh\n", encoding="utf-8")
            hook.chmod(0o755)
            with mock.patch.dict(os.environ, {}, clear=True):
                watcher_config = watch_owned_prs.parse_args(
                    [
                        "--all-repositories",
                        "--reviewer",
                        "@octocat",
                        "--instructions",
                        "Task.",
                        "--instructions-file",
                        str(task),
                        "--provider",
                        "mock",
                        "--model",
                        "openai/gpt-5.4",
                        "--effort",
                        "high",
                        "--escalation-model",
                        "anthropic/claude-opus-4-6",
                        "--escalation-effort",
                        "max",
                        "--voice-instructions",
                        "Override.",
                        "--voice-instructions-file",
                        str(voice),
                        "--hook",
                        str(hook),
                        "--state-dir",
                        state,
                    ]
                )
            watcher = watch_owned_prs.OwnedPRWatcher(watcher_config)
            expected = instruction_policy.policy_hash(
                profile="pr-watch-babysitter",
                instructions=(
                    "Shared task.\n\nTask.\n\nVoice.\n\n"
                    "Additional voice instructions (take precedence over shared voice instructions):\n"
                    "Override."
                ),
                provider="mock",
                model="openai/gpt-5.4",
                effort="high",
                escalation_model="anthropic/claude-opus-4-6",
                escalation_effort="max",
                reviewer="octocat",
                post_mode="",
                inline_comments="",
                notification_hook=str(hook),
                notification_methods="hook",
            )
            self.assertEqual(watcher.policy_hash, expected)
            with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
                dispatch_babysit, "cao_root", return_value=fixture_root
            ), mock.patch.object(
                dispatch_babysit, "cao_command", return_value=subprocess.CompletedProcess([], 0, "Session created: babysit-session\n", "")
            ), mock.patch.object(dispatch_babysit, "install_agent_profile"), mock.patch.object(dispatch_babysit.subprocess, "run"):
                self.assertEqual(
                    dispatch_babysit.main(
                        [
                            "--pr",
                            PR,
                            "--all-repositories",
                            "--reviewer",
                            "@octocat",
                            "--instructions",
                            "Task.",
                            "--provider",
                            "mock",
                            "--model",
                            "openai/gpt-5.4",
                            "--effort",
                            "high",
                            "--escalation-model",
                            "anthropic/claude-opus-4-6",
                            "--escalation-effort",
                            "max",
                            "--instructions-file",
                            str(task),
                            "--voice-instructions",
                            "Override.",
                            "--voice-instructions-file",
                            str(voice),
                            "--head-oid",
                            "head-seven",
                            "--hook",
                            str(hook),
                            "--state-dir",
                            state,
                        ]
                    ),
                    0,
                )
            record = json.loads((Path(state) / "dispatches.jsonl").read_text(encoding="utf-8"))
            self.assertEqual(record["policy_hash"], expected)

            self.assertEqual(record["dashboard_url"], "http://localhost:9889")


    def test_review_watcher_and_dispatcher_share_policy_hash_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as fixture, tempfile.TemporaryDirectory() as state, tempfile.TemporaryDirectory() as inputs:
            fixture_root = Path(fixture)
            input_root = Path(inputs)
            voice = input_root / "voice.md"
            voice.write_text("Voice.", encoding="utf-8")
            task = input_root / "task.md"
            task.write_text("Shared task.", encoding="utf-8")
            hook = input_root / "hook.sh"
            hook.write_text("#!/bin/sh\n", encoding="utf-8")
            hook.chmod(0o755)
            environment = {"PR_WATCH_REVIEW_INLINE_COMMENTS": "false"}
            with mock.patch.dict(os.environ, environment, clear=True):
                watcher_config = watch_review_requests.parse_args(
                    [
                        "--repo",
                        "acme/widgets",
                        "--review-requested",
                        "octocat",
                        "--instructions",
                        "Task.",
                        "--instructions-file",
                        str(task),
                        "--voice-instructions",
                        "Override.",
                        "--voice-instructions-file",
                        str(voice),
                        "--provider",
                        "mock",
                        "--model",
                        "anthropic/claude-sonnet-4-6",
                        "--effort",
                        "high",
                        "--escalation-model",
                        "anthropic/claude-opus-4-6",
                        "--escalation-effort",
                        "max",
                        "--post-mode",
                        "approval",
                        "--hook",
                        str(hook),
                        "--state-dir",
                        state,
                    ]
                )
            assert watcher_config is not None
            watcher = watch_review_requests.ReviewRequestWatcher(watcher_config)
            watcher.set_policy_hash("octocat")
            expected = instruction_policy.policy_hash(
                profile="pr-watch-reviewer",
                instructions=(
                    "Shared task.\n\nTask.\n\nVoice.\n\n"
                    "Additional voice instructions (take precedence over shared voice instructions):\n"
                    "Override."
                ),
                provider="mock",
                reviewer="octocat",
                model="anthropic/claude-sonnet-4-6",
                effort="high",
                escalation_model="anthropic/claude-opus-4-6",
                escalation_effort="max",
                post_mode="approval",
                inline_comments="false",
                notification_hook=str(hook),
                notification_methods="hook",
            )
            self.assertEqual(watcher.policy_hash, expected)
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                dispatch_review, "cao_root", return_value=fixture_root
            ), mock.patch.object(
                dispatch_review, "reserve_dispatch_and_issue_authorization", return_value="authorization-token"
            ), mock.patch.object(dispatch_review, "bind_gate_session"), mock.patch.object(
                dispatch_review, "cao_command", return_value=subprocess.CompletedProcess([], 0, "Session created: review-session\n", "")
            ), mock.patch.object(dispatch_review, "install_agent_profile"), mock.patch.object(dispatch_review.subprocess, "run"):
                self.assertEqual(
                    dispatch_review.main(
                        [
                            "--pr",
                            PR,
                            "--repo",
                            "acme/widgets",
                            "--instructions",
                            "Task.",
                            "--instructions-file",
                            str(task),
                            "--voice-instructions",
                            "Override.",
                            "--voice-instructions-file",
                            str(voice),
                            "--provider",
                            "mock",
                            "--model",
                            "anthropic/claude-sonnet-4-6",
                            "--effort",
                            "high",
                            "--escalation-model",
                            "anthropic/claude-opus-4-6",
                            "--escalation-effort",
                            "max",
                            "--post-mode",
                            "approval",
                            "--hook",
                            str(hook),
                            "--head-oid",
                            "head-seven",
                            "--direct-reviewer",
                            "octocat",
                            "--state-dir",
                            state,
                        ]
                    ),
                    0,
                )
            record = json.loads((Path(state) / "dispatches.jsonl").read_text(encoding="utf-8"))
            self.assertEqual(record["policy_hash"], expected)

if __name__ == "__main__":
    unittest.main()

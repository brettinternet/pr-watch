from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import watch_owned_prs  # noqa: E402
import watch_review_requests  # noqa: E402


class WatchersCaoTests(unittest.TestCase):
    def test_review_watcher_rejects_omp_and_mail(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True), contextlib.redirect_stderr(io.StringIO()):
            for argv in (
                ["--repo", "acme/widgets", "--provider", "omp"],
                ["--repo", "acme/widgets", "--post-mode", "mail"],
            ):
                with self.subTest(argv=argv), self.assertRaises(SystemExit) as error:
                    watch_review_requests.parse_args(argv)
                self.assertEqual(error.exception.code, 2)

    def test_owned_watcher_rejects_omp_and_uses_cao_state_root(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as error:
                watch_owned_prs.parse_args(["--all-repositories", "--provider", "omp"])
            self.assertEqual(error.exception.code, 2)
        with mock.patch.dict(os.environ, {}, clear=True):
            config = watch_owned_prs.parse_args(["--all-repositories"])
        self.assertEqual(Path(str(config["state_dir"])), ROOT / ".pr-watch" / "owned-prs")
        self.assertNotIn("target", config)
    def test_watchers_default_and_help_use_opencode(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            review = watch_review_requests.parse_args(["--repo", "acme/widgets"])
            babysit = watch_owned_prs.parse_args(["--all-repositories"])
        assert review is not None
        assert babysit is not None
        self.assertEqual(review["provider"], "opencode")
        self.assertEqual(babysit["provider"], "opencode")
        self.assertIn("default: opencode", watch_review_requests.USAGE)
        self.assertIn("default: opencode", watch_owned_prs.USAGE)

    def test_watchers_merge_instruction_sources_and_voice_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_file = root / "task.md"
            task_file.write_text("Shared task instructions.\n", encoding="utf-8")
            voice_file = root / "voice.md"
            voice_file.write_text("Shared voice instructions.\n", encoding="utf-8")
            common = {
                "PR_WATCH_VOICE_INSTRUCTIONS": "Inline voice instructions.",
                "PR_WATCH_VOICE_INSTRUCTIONS_FILE": str(voice_file),
            }
            with mock.patch.dict(
                os.environ,
                common
                | {
                    "PR_WATCH_REVIEW_INSTRUCTIONS": "Inline task instructions.",
                    "PR_WATCH_REVIEW_INSTRUCTIONS_FILE": str(task_file),
                },
                clear=True,
            ):
                review = watch_review_requests.parse_args(["--repo", "acme/widgets"])
            with mock.patch.dict(
                os.environ,
                common
                | {
                    "PR_WATCH_BABYSIT_INSTRUCTIONS": "Inline task instructions.",
                    "PR_WATCH_BABYSIT_INSTRUCTIONS_FILE": str(task_file),
                },
                clear=True,
            ):
                babysit = watch_owned_prs.parse_args(["--all-repositories"])

        expected_task = "Shared task instructions.\n\nInline task instructions."
        expected_voice = (
            "Shared voice instructions.\n\n"
            "Additional voice instructions (take precedence over shared voice instructions):\n"
            "Inline voice instructions."
        )
        assert review is not None
        self.assertEqual(review["instructions"], expected_task)
        self.assertEqual(review["voice_instructions"], expected_voice)
        self.assertEqual(review["voice_instructions_inline"], "Inline voice instructions.")
        self.assertEqual(babysit["instructions"], expected_task)
        self.assertEqual(babysit["voice_instructions"], expected_voice)
        self.assertEqual(babysit["voice_instructions_inline"], "Inline voice instructions.")


    def test_watchers_select_pushover_method_when_credentials_are_paired(self) -> None:
        environment = {
            "PR_WATCH_REPOSITORY": "acme/widgets",
            "PUSHOVER_TOKEN": "token",
            "PUSHOVER_USER_KEY": "user",
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            review = watch_review_requests.parse_args(["--repo", "acme/widgets"])
            babysit = watch_owned_prs.parse_args(["--repo", "acme/widgets"])
        assert review is not None
        assert babysit is not None
        self.assertEqual(review["hook"], "")
        self.assertEqual(babysit["hook"], "")
        self.assertEqual(review["notification_methods"], "pushover")
        self.assertEqual(babysit["notification_methods"], "pushover")

    def test_review_search_args_and_dedup_identity_match_root_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as state:
            with mock.patch.dict(os.environ, {}, clear=True):
                config = watch_review_requests.parse_args(
                    ["--repo", "acme/widgets", "--search-query", 'author:JaremAndersen draft:false label:"needs review"', "--state-dir", state]
                )
            assert config is not None
            watcher = watch_review_requests.ReviewRequestWatcher(config)
            args = watcher.search_args()
            self.assertEqual(args[-4:], ["--", "author:JaremAndersen", "draft:false", "label:needs review"])
            self.assertEqual(watcher.identity_key("https://github.com/acme/widgets/pull/7", "head-seven").count("\t"), 2)
            watcher.state_file.write_text(
                watcher.identity_key("https://github.com/acme/widgets/pull/7", "head-seven") + "\n",
                encoding="utf-8",
            )
            self.assertTrue(watcher.already_dispatched("https://github.com/acme/widgets/pull/7", "head-seven"))

    def test_event_delivery_failure_overrides_only_matching_dispatch_history(self) -> None:
        pr_url = "https://github.com/acme/widgets/pull/7"
        revision = "head-seven"
        with tempfile.TemporaryDirectory() as state:
            with mock.patch.dict(os.environ, {}, clear=True):
                config = watch_review_requests.parse_args(["--repo", "acme/widgets", "--state-dir", state])
            assert config is not None
            watcher = watch_review_requests.ReviewRequestWatcher(config)
            watcher.state_file.write_text(watcher.identity_key(pr_url, revision) + "\n", encoding="utf-8")
            (Path(state) / "dispatches.jsonl").write_text(
                json.dumps(
                    {
                        "event": "dispatched",
                        "pr_url": pr_url,
                        "head_oid": revision,
                        "policy_hash": watcher.policy_hash,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            self.assertTrue(watcher.already_dispatched(pr_url, revision))

            watcher.events_file.write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "event": "delivery-failed",
                                "pr_url": "https://github.com/acme/widgets/pull/8",
                                "head_oid": revision,
                                "policy_hash": watcher.policy_hash,
                            }
                        ),
                        json.dumps(
                            {
                                "event": "delivery-failed",
                                "pr_url": pr_url,
                                "head_oid": "other-head",
                                "policy_hash": watcher.policy_hash,
                            }
                        ),
                        json.dumps(
                            {
                                "event": "delivery-failed",
                                "pr_url": pr_url,
                                "head_oid": revision,
                                "policy_hash": "other-policy",
                            }
                        ),
                        "not-json",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            self.assertTrue(watcher.already_dispatched(pr_url, revision))

            with watcher.events_file.open("a", encoding="utf-8") as stream:
                stream.write(
                    json.dumps(
                        {
                            "event": "delivery-failed",
                            "pr_url": pr_url,
                            "head_oid": revision,
                            "policy_hash": watcher.policy_hash,
                            "session_name": "review-session",
                            "error": "REVIEW.json was not delivered",
                        }
                    )
                    + "\n"
                )
            self.assertFalse(watcher.already_dispatched(pr_url, revision))

            with watcher.events_file.open("a", encoding="utf-8") as stream:
                stream.write(
                    json.dumps(
                        {
                            "event": "dispatched",
                            "pr_url": pr_url,
                            "head_oid": revision,
                            "policy_hash": watcher.policy_hash,
                        }
                    )
                    + "\n"
                )
            self.assertTrue(watcher.already_dispatched(pr_url, revision))

    def test_review_dispatch_uses_cao_script_path(self) -> None:
        pr_url = "https://github.com/acme/widgets/pull/7"
        with tempfile.TemporaryDirectory() as state, tempfile.TemporaryDirectory() as fixture:
            with mock.patch.dict(os.environ, {}, clear=True):
                config = watch_review_requests.parse_args(
                    [
                        "--repo",
                        "acme/widgets",
                        "--no-review-requested",
                        "--no-required-checks",
                        "--state-dir",
                        state,
                    ]
                )
            assert config is not None
            watcher = watch_review_requests.ReviewRequestWatcher(config)
            responses = [
                subprocess.CompletedProcess([], 0, pr_url + "\n", ""),
                subprocess.CompletedProcess([], 0, json.dumps({"login": "octocat"}), ""),
                subprocess.CompletedProcess([], 0, "head-seven\n", ""),
                subprocess.CompletedProcess([], 0, json.dumps({"headRefOid": "head-seven", "reviews": []}), ""),
                subprocess.CompletedProcess([], 0, "", ""),
            ]
            inherited_instructions = {
                "PR_WATCH_REVIEW_INSTRUCTIONS": "inherited inline instructions",
                "PR_WATCH_REVIEW_INSTRUCTIONS_FILE": "inherited-task.md",
                "PR_WATCH_VOICE_INSTRUCTIONS": "inherited voice instructions",
                "PR_WATCH_VOICE_INSTRUCTIONS_FILE": "inherited-voice.md",
                "PR_WATCH_REVIEW_MODEL": "openai/gpt-5.6-terra",
                "PR_WATCH_REVIEW_EFFORT": "high",
                "PR_WATCH_REVIEW_ESCALATION_MODEL": "openai/gpt-5.6-terra",
                "PR_WATCH_REVIEW_ESCALATION_EFFORT": "max",
            }
            with mock.patch.dict(os.environ, inherited_instructions), mock.patch.object(
                watch_review_requests, "cao_root", return_value=Path(fixture)
            ), mock.patch.object(watcher, "run_command", side_effect=responses) as run:
                self.assertEqual(watcher.run(), 0)
            dispatch_command = run.call_args_list[-1].args[0]
            self.assertEqual(dispatch_command[0], str(Path(fixture) / "scripts" / "dispatch-review.sh"))
            self.assertNotIn("--target", dispatch_command)
            dispatch_environment = run.call_args_list[-1].kwargs["env"]
            for name in (
                "PR_WATCH_REVIEW_INSTRUCTIONS",
                "PR_WATCH_REVIEW_INSTRUCTIONS_FILE",
                "PR_WATCH_VOICE_INSTRUCTIONS",
                "PR_WATCH_VOICE_INSTRUCTIONS_FILE",
                "PR_WATCH_REVIEW_MODEL",
                "PR_WATCH_REVIEW_EFFORT",
                "PR_WATCH_REVIEW_ESCALATION_MODEL",
                "PR_WATCH_REVIEW_ESCALATION_EFFORT",
            ):
                self.assertNotIn(name, dispatch_environment)
            events = [json.loads(line) for line in (Path(state) / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(events[0]["event"], "discovered")

    def test_owned_dispatch_clears_merged_instruction_environment(self) -> None:
        pr_url = "https://github.com/acme/widgets/pull/7"
        details = {
            "state": "OPEN",
            "author": {"login": "octocat"},
            "headRepository": {"nameWithOwner": "acme/widgets"},
            "headRefName": "feature",
            "headRefOid": "head-seven",
        }
        with tempfile.TemporaryDirectory() as state, tempfile.TemporaryDirectory() as fixture:
            with mock.patch.dict(os.environ, {}, clear=True):
                config = watch_owned_prs.parse_args(["--all-repositories", "--state-dir", state])
            watcher = watch_owned_prs.OwnedPRWatcher(config)
            responses = [
                subprocess.CompletedProcess([], 0, "octocat\n", ""),
                subprocess.CompletedProcess([], 0, pr_url + "\n", ""),
                subprocess.CompletedProcess([], 0, json.dumps(details), ""),
                subprocess.CompletedProcess([], 0, "", ""),
            ]
            inherited_instructions = {
                "PR_WATCH_BABYSIT_INSTRUCTIONS": "inherited inline instructions",
                "PR_WATCH_BABYSIT_INSTRUCTIONS_FILE": "inherited-task.md",
                "PR_WATCH_VOICE_INSTRUCTIONS": "inherited voice instructions",
                "PR_WATCH_VOICE_INSTRUCTIONS_FILE": "inherited-voice.md",
                "PR_WATCH_BABYSIT_MODEL": "openai/gpt-5.6-terra",
                "PR_WATCH_BABYSIT_EFFORT": "high",
                "PR_WATCH_BABYSIT_ESCALATION_MODEL": "openai/gpt-5.6-terra",
                "PR_WATCH_BABYSIT_ESCALATION_EFFORT": "max",
            }
            with mock.patch.dict(os.environ, inherited_instructions), mock.patch.object(
                watch_owned_prs, "cao_root", return_value=Path(fixture)
            ), mock.patch.object(watcher, "run_command", side_effect=responses) as run:
                self.assertTrue(watcher.dispatch_once())
            dispatch_environment = run.call_args_list[-1].kwargs["env"]
            for name in (
                "PR_WATCH_BABYSIT_INSTRUCTIONS",
                "PR_WATCH_BABYSIT_INSTRUCTIONS_FILE",
                "PR_WATCH_VOICE_INSTRUCTIONS",
                "PR_WATCH_VOICE_INSTRUCTIONS_FILE",
                "PR_WATCH_BABYSIT_MODEL",
                "PR_WATCH_BABYSIT_EFFORT",
                "PR_WATCH_BABYSIT_ESCALATION_MODEL",
                "PR_WATCH_BABYSIT_ESCALATION_EFFORT",
            ):
                self.assertNotIn(name, dispatch_environment)
            self.assertIn("--all-repositories", run.call_args_list[-1].args[0])

    def test_record_event_only_writes_local_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as state:
            config: dict[str, object] = {
                "repository": "acme/widgets",
                "organization": "",
                "user": "",
                "state_dir": state,
                "instructions": "review",
                "provider": "codex",
                "post_mode": "auto",
            }
            watcher = watch_review_requests.ReviewRequestWatcher(config)
            with mock.patch.object(watcher, "run_command") as run:
                watcher.state_dir.mkdir(parents=True, exist_ok=True)
                watcher.record_event("discovered", "https://github.com/acme/widgets/pull/7", "head-seven")
            run.assert_not_called()
            record = json.loads((Path(state) / "events.jsonl").read_text(encoding="utf-8"))
            self.assertEqual(record["event"], "discovered")


    def test_watch_loop_rejects_global_scope_for_both_modes(self) -> None:
        loop = ROOT / "scripts" / "watch-loop.sh"
        for mode in ("review", "babysit"):
            with self.subTest(mode=mode):
                result = subprocess.run(
                    [str(loop), mode, "--minutes", "1", "--all-repositories"],
                    capture_output=True,
                    text=True,
                    timeout=2,
                    check=False,
                )
                self.assertEqual(result.returncode, 2)
                self.assertIn("--all-repositories", result.stderr)

if __name__ == "__main__":
    unittest.main()

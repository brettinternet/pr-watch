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


    def test_watchers_select_pushover_hook_when_credentials_are_paired(self) -> None:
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
        expected = str(ROOT / "scripts" / "pushover-hook.sh")
        self.assertEqual(review["hook"], expected)
        self.assertEqual(babysit["hook"], expected)

    def test_review_search_args_and_dedup_identity_match_root_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as state:
            with mock.patch.dict(os.environ, {}, clear=True):
                config = watch_review_requests.parse_args(
                    ["--repo", "acme/widgets", "--search-query", "draft:false", "--state-dir", state]
                )
            assert config is not None
            watcher = watch_review_requests.ReviewRequestWatcher(config)
            args = watcher.search_args()
            self.assertEqual(args[-2:], ["--", "draft:false"])
            self.assertEqual(watcher.identity_key("https://github.com/acme/widgets/pull/7", "head-seven").count("\t"), 2)
            watcher.state_file.write_text(
                watcher.identity_key("https://github.com/acme/widgets/pull/7", "head-seven") + "\n",
                encoding="utf-8",
            )
            self.assertTrue(watcher.already_dispatched("https://github.com/acme/widgets/pull/7", "head-seven"))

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
            with mock.patch.object(watch_review_requests, "cao_root", return_value=Path(fixture)), mock.patch.object(
                watcher, "run_command", side_effect=responses
            ) as run:
                self.assertEqual(watcher.run(), 0)
            dispatch_command = run.call_args_list[-1].args[0]
            self.assertEqual(dispatch_command[0], str(Path(fixture) / "scripts" / "dispatch-review.sh"))
            self.assertNotIn("--target", dispatch_command)
            events = [json.loads(line) for line in (Path(state) / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(events[0]["event"], "discovered")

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

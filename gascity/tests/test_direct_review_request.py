from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import watch_review_requests  # noqa: E402


class DirectReviewRequestTests(unittest.TestCase):
    def watcher(self, review_requested: str = "@me") -> watch_review_requests.ReviewRequestWatcher:
        return watch_review_requests.ReviewRequestWatcher(
            {
                "repository": "acme/widgets",
                "organization": "",
                "user": "",
                "state_dir": ".pr-watch",
                "instructions": "review",
                "provider": "codex",
                "target": "reviewer-codex",
                "post_mode": "auto",
                "review_requested": review_requested,
            }
        )

    def test_at_me_resolves_authenticated_login(self) -> None:
        watcher = self.watcher()
        response = subprocess.CompletedProcess([], 0, '{"login":"Brett"}', "")
        with mock.patch.object(watcher, "run_command", return_value=response) as run_command:
            self.assertEqual(watcher.direct_reviewer_login(), (True, "Brett", ""))
        run_command.assert_called_once_with(["gh", "api", "user"], capture=True)

    def test_at_me_rejects_invalid_authenticated_login(self) -> None:
        watcher = self.watcher()
        for body in ('{"login":null}', '{"login":123}', 'not-json'):
            response = subprocess.CompletedProcess([], 0, body, "")
            with self.subTest(body=body), mock.patch.object(
                watcher, "run_command", return_value=response
            ):
                ok, login, error = watcher.direct_reviewer_login()
                self.assertFalse(ok)
                self.assertEqual(login, "")
                self.assertTrue(error)

    def test_non_at_me_does_not_enable_direct_user_enforcement(self) -> None:
        watcher = self.watcher("acme/developers")
        with mock.patch.object(watcher, "run_command") as run_command:
            self.assertEqual(watcher.direct_reviewer_login(), (True, "", ""))
        run_command.assert_not_called()

    def test_team_only_request_does_not_match_authenticated_user(self) -> None:
        watcher = self.watcher()
        response = subprocess.CompletedProcess(
            [], 0, '{"users":[],"teams":[{"slug":"developers"}]}', ""
        )
        with mock.patch.object(watcher, "run_command", return_value=response) as run_command:
            self.assertEqual(
                watcher.directly_requested("https://github.com/Acme/Widgets/pull/7", "brett"),
                (True, False, ""),
            )
        run_command.assert_called_once_with(
            ["gh", "api", "repos/acme/widgets/pulls/7/requested_reviewers"], capture=True
        )

    def test_direct_user_match_is_case_insensitive(self) -> None:
        watcher = self.watcher()
        response = subprocess.CompletedProcess(
            [], 0, '{"users":[{"login":"Brett"}],"teams":[]}', ""
        )
        with mock.patch.object(watcher, "run_command", return_value=response):
            self.assertEqual(
                watcher.directly_requested("https://github.com/acme/widgets/pull/7", "brett"),
                (True, True, ""),
            )

    def test_requested_reviewer_probe_fails_closed(self) -> None:
        watcher = self.watcher()
        cases = [
            subprocess.CompletedProcess([], 1, "", "forbidden"),
            subprocess.CompletedProcess([], 0, '{"teams":[]}', ""),
            subprocess.CompletedProcess([], 0, "not-json", ""),
            subprocess.CompletedProcess([], 0, '{"users":[{"login":123}]}', ""),
        ]
        for response in cases:
            with self.subTest(response=response), mock.patch.object(
                watcher, "run_command", return_value=response
            ):
                ok, requested, error = watcher.directly_requested(
                    "https://github.com/acme/widgets/pull/7", "brett"
                )
                self.assertFalse(ok)
                self.assertFalse(requested)
                self.assertTrue(error)

    def test_current_head_review_matches_authenticated_viewer_only(self) -> None:
        watcher = self.watcher("acme/developers")
        cases = [
            ('{"headRefOid":"head-seven","reviews":[{"author":{"login":"brett"},"commit":{"oid":"head-seven"}}]}', True),
            ('{"headRefOid":"head-seven","reviews":[{"author":{"login":"brett"},"commit":{"oid":"old-head"}}]}', False),
            ('{"headRefOid":"head-seven","reviews":[{"author":{"login":"other"},"commit":{"oid":"head-seven"}}]}', False),
        ]
        for body, expected in cases:
            with self.subTest(body=body), mock.patch.object(
                watcher,
                "run_command",
                return_value=subprocess.CompletedProcess([], 0, body, ""),
            ):
                self.assertEqual(
                    watcher.current_head_review("https://github.com/acme/widgets/pull/7", "brett")[2],
                    expected,
                )

    def test_current_head_review_fails_closed_on_github_read_failure(self) -> None:
        watcher = self.watcher("acme/developers")
        cases = [
            subprocess.CompletedProcess([], 1, "", "forbidden"),
            subprocess.CompletedProcess(
                [], 0, '{"headRefOid":"head-seven","reviews":[{"author":{"login":"brett"}}]}', ""
            ),
            subprocess.CompletedProcess(
                [], 0, '{"headRefOid":"head-seven","reviews":[{"author":{"login":"brett"},"commit":null,"commitOid":"head-seven"}]}', ""
            ),
        ]
        for response in cases:
            with self.subTest(response=response), mock.patch.object(
                watcher, "run_command", return_value=response
            ):
                ok, head_oid, reviewed, error = watcher.current_head_review(
                    "https://github.com/acme/widgets/pull/7", "brett"
                )
            self.assertFalse(ok)
            self.assertEqual((head_oid, reviewed), ("", False))
            self.assertTrue(error)

    def dispatch_watcher(self, state_dir: str) -> watch_review_requests.ReviewRequestWatcher:
        return watch_review_requests.ReviewRequestWatcher(
            {
                "repository": "acme/widgets",
                "organization": "",
                "user": "",
                "all_repositories": False,
                "review_requested": "@me",
                "required_checks": False,
                "search_query": "",
                "instructions": "review",
                "provider": "codex",
                "target": "reviewer-codex",
                "post_mode": "mail",
                "state_dir": state_dir,
                "limit": 30,
                "max_dispatches": 1,
                "timeout": 0,
                "jitter": 0,
                "hook": "",
            }
        )

    def test_team_only_candidate_is_skipped_before_inspection(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            watcher = self.dispatch_watcher(state_dir)
            with mock.patch.object(
                watcher,
                "gh_text",
                side_effect=[(True, "https://github.com/acme/widgets/pull/7", "")],
            ), mock.patch.object(
                watcher, "direct_reviewer_login", return_value=(True, "brett", "")
            ), mock.patch.object(
                watcher, "directly_requested", return_value=(True, False, "")
            ), mock.patch.object(watcher, "record_event"), mock.patch.object(
                watcher, "write_heartbeat"
            ), mock.patch.object(watcher, "run_command") as run_command:
                self.assertTrue(watcher.dispatch_once())
            run_command.assert_not_called()

    def test_existing_viewer_review_skips_with_empty_local_state(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            watcher = self.dispatch_watcher(state_dir)
            with mock.patch.object(
                watcher,
                "gh_text",
                side_effect=[
                    (True, "https://github.com/acme/widgets/pull/7", ""),
                    (True, "head-seven", ""),
                ],
            ), mock.patch.object(
                watcher, "direct_reviewer_login", return_value=(True, "brett", "")
            ), mock.patch.object(
                watcher, "directly_requested", return_value=(True, True, "")
            ), mock.patch.object(
                watcher,
                "run_command",
                return_value=subprocess.CompletedProcess(
                    [],
                    0,
                    '{"headRefOid":"head-seven","reviews":[{"author":{"login":"brett"},"commit":{"oid":"head-seven"}}]}',
                    "",
                ),
            ), mock.patch.object(watcher, "record_event") as record_event, mock.patch.object(
                watcher, "write_heartbeat"
            ):
                self.assertTrue(watcher.dispatch_once())
            self.assertIn("Authenticated user already reviewed the current head", record_event.call_args.args)

    def test_older_head_review_does_not_skip_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            watcher = self.dispatch_watcher(state_dir)
            dispatch_result = subprocess.CompletedProcess([], 0, "", "")
            with mock.patch.object(
                watcher,
                "gh_text",
                side_effect=[
                    (True, "https://github.com/acme/widgets/pull/7", ""),
                    (True, "head-seven", ""),
                ],
            ), mock.patch.object(
                watcher, "direct_reviewer_login", return_value=(True, "brett", "")
            ), mock.patch.object(
                watcher, "directly_requested", return_value=(True, True, "")
            ), mock.patch.object(
                watcher,
                "run_command",
                side_effect=[
                    subprocess.CompletedProcess(
                        [],
                        0,
                        '{"headRefOid":"head-seven","reviews":[{"author":{"login":"brett"},"commit":{"oid":"old-head"}}]}',
                        "",
                    ),
                    dispatch_result,
                ],
            ), mock.patch.object(watcher, "record_event"), mock.patch.object(
                watcher, "write_heartbeat"
            ), mock.patch.object(watcher, "mark_dispatched") as mark_dispatched:
                self.assertTrue(watcher.dispatch_once())
            mark_dispatched.assert_called_once_with(
                "https://github.com/acme/widgets/pull/7", "head-seven"
            )

    def test_local_dispatch_identity_still_skips_before_github_review_probe(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            watcher = self.dispatch_watcher(state_dir)
            pr_url = "https://github.com/acme/widgets/pull/7"
            Path(state_dir, "dispatched-prs").write_text(
                watcher.identity_key(pr_url, "head-seven") + "\n"
            )
            with mock.patch.object(
                watcher,
                "gh_text",
                side_effect=[(True, pr_url, ""), (True, "head-seven", "")],
            ), mock.patch.object(
                watcher, "direct_reviewer_login", return_value=(True, "brett", "")
            ), mock.patch.object(
                watcher, "directly_requested", return_value=(True, True, "")
            ), mock.patch.object(watcher, "run_command") as run_command, mock.patch.object(
                watcher, "write_heartbeat"
            ):
                self.assertTrue(watcher.dispatch_once())
            run_command.assert_not_called()

    def test_direct_request_is_rechecked_immediately_before_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            watcher = self.dispatch_watcher(state_dir)
            with mock.patch.object(
                watcher,
                "gh_text",
                side_effect=[
                    (True, "https://github.com/acme/widgets/pull/7", ""),
                    (True, "head-seven", ""),
                ],
            ), mock.patch.object(
                watcher, "direct_reviewer_login", return_value=(True, "brett", "")
            ), mock.patch.object(
                watcher,
                "directly_requested",
                side_effect=[(True, True, ""), (True, False, "")],
            ) as directly_requested, mock.patch.object(watcher, "record_event"), mock.patch.object(
                watcher, "write_heartbeat"
            ), mock.patch.object(watcher, "run_command") as run_command:
                self.assertTrue(watcher.dispatch_once())
            self.assertEqual(directly_requested.call_count, 2)
            run_command.assert_not_called()

    def test_direct_reviewer_is_forwarded_to_bound_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir:
            watcher = self.dispatch_watcher(state_dir)
            dispatch_result = subprocess.CompletedProcess([], 0, "", "")
            with mock.patch.object(
                watcher,
                "gh_text",
                side_effect=[
                    (True, "https://github.com/acme/widgets/pull/7", ""),
                    (True, "head-seven", ""),
                ],
            ), mock.patch.object(
                watcher, "direct_reviewer_login", return_value=(True, "brett", "")
            ), mock.patch.object(
                watcher, "directly_requested", return_value=(True, True, "")
            ), mock.patch.object(watcher, "record_event"), mock.patch.object(
                watcher, "write_heartbeat"
            ), mock.patch.object(
                watcher,
                "run_command",
                side_effect=[
                    subprocess.CompletedProcess(
                        [],
                        0,
                        '{"headRefOid":"head-seven","reviews":[]}',
                        "",
                    ),
                    dispatch_result,
                ],
            ) as run_command, mock.patch.object(
                watcher, "mark_dispatched"
            ):
                self.assertTrue(watcher.dispatch_once())
            command = run_command.call_args.args[0]
            self.assertIn("--direct-reviewer", command)
            self.assertEqual(command[command.index("--direct-reviewer") + 1], "brett")
            self.assertEqual(command[command.index("--post-mode") + 1], "mail")


if __name__ == "__main__":
    unittest.main()

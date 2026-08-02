from __future__ import annotations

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

import publish_review  # noqa: E402
import review_safety  # noqa: E402


PR = "https://github.com/Acme/Widgets/pull/007"
CANONICAL = "https://github.com/acme/widgets/pull/7"


class ReviewSafetyTests(unittest.TestCase):
    def env(self, city: str, **values: str) -> dict[str, str]:
        return {"GC_CITY": city, **values}

    def test_url_and_scope_validation(self) -> None:
        self.assertEqual(review_safety.canonicalize_pr_url(PR), CANONICAL)
        for value in ("http://github.com/a/b/pull/1", "https://github.com/a/b/pull/1/", "https://github.com/a/b/issues/1"):
            with self.assertRaises(review_safety.SafetyError):
                review_safety.canonicalize_pr_url(value)
        with tempfile.TemporaryDirectory() as city:
            self.assertEqual(review_safety.resolve_scope(CANONICAL, env=self.env(city, PR_WATCH_REPOSITORY="acme/widgets")), "repository:acme/widgets")
            with self.assertRaises(review_safety.SafetyError):
                review_safety.resolve_scope(CANONICAL, env=self.env(city))
            with self.assertRaises(review_safety.SafetyError):
                review_safety.resolve_scope(CANONICAL, env=self.env(city, PR_WATCH_REPOSITORY="acme/widgets", PR_WATCH_USER="acme"))
            self.assertEqual(review_safety.resolve_scope(CANONICAL, all_repositories=True, env=self.env(city)), "all")
            with self.assertRaises(review_safety.SafetyError):
                review_safety.resolve_scope(CANONICAL, all_repositories=True, env=self.env(city, PR_WATCH_USER="acme"))

    def test_emergency_and_rate_window_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            environment = self.env(city, PR_WATCH_REPOSITORY="acme/widgets")
            marker = review_safety.emergency_marker(environment)
            marker.parent.mkdir(parents=True)
            marker.touch()
            with self.assertRaises(review_safety.SafetyError):
                review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", now=100, env=environment)
            marker.unlink()
            token = review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", now=100, env=environment)
            self.assertTrue(token)
            for timestamp in (100, 99, 3699):
                with self.assertRaises(review_safety.RateLimitError):
                    review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", now=timestamp, env=environment)
            self.assertTrue(review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", now=3700, env=environment))

    def test_single_use_pr_binding_and_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            environment = self.env(city, PR_WATCH_REPOSITORY="acme/widgets")
            token = review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", now=100, env=environment)
            self.assertEqual(review_safety.consume_authorization(token, CANONICAL, now=101, env=environment), "repository:acme/widgets")
            with self.assertRaises(review_safety.SafetyError):
                review_safety.consume_authorization(token, CANONICAL, now=102, env=environment)
            expired = review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", now=3700, env=environment)
            with self.assertRaises(review_safety.SafetyError):
                review_safety.consume_authorization(expired, "https://github.com/acme/widgets/pull/8", now=3701, env=environment)
            auth_file = Path(city) / ".gc/pr-watch-control/review-authorizations.json"
            data = json.loads(auth_file.read_text())
            data[expired]["expires_at"] = 1
            auth_file.write_text(json.dumps(data))
            with self.assertRaises(review_safety.SafetyError):
                review_safety.consume_authorization(expired, CANONICAL, now=3702, env=environment)

    def test_publication_requires_scope_to_remain_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            scoped = self.env(city, PR_WATCH_REPOSITORY="acme/widgets")
            token = review_safety.reserve_dispatch_and_issue_authorization(
                CANONICAL, "repository:acme/widgets", now=100, env=scoped
            )
            with self.assertRaises(review_safety.SafetyError):
                review_safety.consume_authorization(token, CANONICAL, now=101, env=self.env(city))

        with tempfile.TemporaryDirectory() as city:
            global_env = self.env(city)
            token = review_safety.reserve_dispatch_and_issue_authorization(
                CANONICAL, "all", now=100, env=global_env
            )
            changed = self.env(city, PR_WATCH_USER="someone-else")
            with self.assertRaises(review_safety.SafetyError):
                review_safety.consume_authorization(token, CANONICAL, now=101, env=changed)

    def test_publication_loads_persistent_dotenv_scope(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            scoped = self.env(city, PR_WATCH_REPOSITORY="acme/widgets")
            token = review_safety.reserve_dispatch_and_issue_authorization(
                CANONICAL, "repository:acme/widgets", now=100, env=scoped
            )
            Path(city, ".env").write_text("PR_WATCH_REPOSITORY=acme/widgets\n")
            self.assertEqual(
                review_safety.consume_authorization(token, CANONICAL, now=101, env=self.env(city)),
                "repository:acme/widgets",
            )

    def test_persistent_dotenv_overrides_inherited_process_scope(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            inherited = self.env(city, PR_WATCH_REPOSITORY="acme/widgets")
            token = review_safety.reserve_dispatch_and_issue_authorization(
                CANONICAL, "repository:acme/widgets", now=100, env=inherited
            )
            Path(city, ".env").write_text("PR_WATCH_REPOSITORY=evil/widgets\n")
            with self.assertRaises(review_safety.SafetyError):
                review_safety.consume_authorization(token, CANONICAL, now=101, env=inherited)

    def test_publish_forwards_flags_without_real_gh(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            environment = self.env(city, PR_WATCH_REPOSITORY="acme/widgets")
            token = review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", now=100, env=environment)
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(review_safety.time, "time", return_value=101), mock.patch.object(publish_review.subprocess, "run") as run:
                run.return_value.returncode = 0
                self.assertEqual(publish_review.main(["--authorization", token, "--pr", PR, "--", "--comment", "hello"]), 0)
                run.assert_called_once_with(["gh", "pr", "review", CANONICAL, "--comment", "hello"], check=False)
            with self.assertRaises(review_safety.SafetyError):
                publish_review.parse_args(["--bad", "x", "--"])

    def test_publish_rejects_request_changes_without_consuming_authorization(self) -> None:
        for flag in ("--request-changes", "-r"):
            with self.subTest(flag=flag), tempfile.TemporaryDirectory() as city:
                environment = self.env(city, PR_WATCH_REPOSITORY="acme/widgets")
                token = review_safety.reserve_dispatch_and_issue_authorization(
                    CANONICAL, "repository:acme/widgets", now=100, env=environment
                )
                with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                    publish_review.subprocess, "run"
                ) as run:
                    self.assertEqual(
                        publish_review.main(
                            ["--authorization", token, "--pr", PR, "--", flag, "--body", "no"]
                        ),
                        review_safety.SAFETY_EXIT_CODE,
                    )
                run.assert_not_called()
                self.assertFalse(review_safety.read_authorization(token, env=environment)["consumed"])

    def test_publish_allows_request_changes_text_as_a_body_value(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            environment = self.env(city, PR_WATCH_REPOSITORY="acme/widgets")
            token = review_safety.reserve_dispatch_and_issue_authorization(
                CANONICAL, "repository:acme/widgets", now=100, env=environment
            )
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                review_safety.time, "time", return_value=101
            ), mock.patch.object(publish_review.subprocess, "run") as run:
                run.return_value.returncode = 0
                self.assertEqual(
                    publish_review.main(
                        [
                            "--authorization",
                            token,
                            "--pr",
                            PR,
                            "--",
                            "--comment",
                            "--body",
                            "-r",
                        ]
                    ),
                    0,
                )
            run.assert_called_once_with(
                ["gh", "pr", "review", CANONICAL, "--comment", "--body", "-r"], check=False
            )

    def test_publish_rejects_unknown_or_legacy_stored_post_mode(self) -> None:
        for post_mode in ("human_gate", "unknown", None):
            with self.subTest(post_mode=post_mode), tempfile.TemporaryDirectory() as city:
                environment = self.env(city, PR_WATCH_REPOSITORY="acme/widgets")
                token = review_safety.reserve_dispatch_and_issue_authorization(
                    CANONICAL, "repository:acme/widgets", now=100, env=environment
                )
                auth_file = Path(city) / ".gc/pr-watch-control/review-authorizations.json"
                records = json.loads(auth_file.read_text())
                records[token]["post_mode"] = post_mode
                auth_file.write_text(json.dumps(records))
                with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                    publish_review.subprocess, "run"
                ) as run:
                    self.assertEqual(
                        publish_review.main(
                            ["--authorization", token, "--pr", PR, "--", "--comment"]
                        ),
                        review_safety.SAFETY_EXIT_CODE,
                    )
                run.assert_not_called()
                self.assertFalse(review_safety.read_authorization(token, env=environment)["consumed"])

    def test_authorization_binds_direct_reviewer(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            environment = self.env(city, PR_WATCH_REPOSITORY="acme/widgets")
            token = review_safety.reserve_dispatch_and_issue_authorization(
                CANONICAL,
                "repository:acme/widgets",
                direct_reviewer="Brett",
                now=100,
                env=environment,
            )
            with self.assertRaises(review_safety.SafetyError):
                review_safety.consume_authorization(
                    token, CANONICAL, direct_reviewer="someone-else", now=101, env=environment
                )

    def test_publish_rechecks_bound_direct_reviewer(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            environment = self.env(city, PR_WATCH_REPOSITORY="acme/widgets")
            token = review_safety.reserve_dispatch_and_issue_authorization(
                CANONICAL,
                "repository:acme/widgets",
                direct_reviewer="brett",
                now=100,
                env=environment,
            )
            api_result = subprocess.CompletedProcess(
                [], 0, '{"users":[{"login":"Brett"}],"teams":[]}', ""
            )
            review_result = subprocess.CompletedProcess([], 0, "", "")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                review_safety.time, "time", return_value=101
            ), mock.patch.object(
                publish_review.subprocess, "run", side_effect=[api_result, review_result]
            ) as run:
                self.assertEqual(
                    publish_review.main(
                        [
                            "--authorization",
                            token,
                            "--pr",
                            PR,
                            "--direct-reviewer",
                            "brett",
                            "--",
                            "--comment",
                            "hello",
                        ]
                    ),
                    0,
                )
            self.assertEqual(run.call_count, 2)
            self.assertEqual(
                run.call_args_list[0].args[0],
                ["gh", "api", "repos/acme/widgets/pulls/7/requested_reviewers"],
            )
            self.assertEqual(
                run.call_args_list[1].args[0],
                ["gh", "pr", "review", CANONICAL, "--comment", "hello"],
            )

    def test_publish_rejects_removed_direct_request(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            environment = self.env(city, PR_WATCH_REPOSITORY="acme/widgets")
            token = review_safety.reserve_dispatch_and_issue_authorization(
                CANONICAL,
                "repository:acme/widgets",
                direct_reviewer="brett",
                now=100,
                env=environment,
            )
            api_result = subprocess.CompletedProcess(
                [], 0, '{"users":[],"teams":[{"slug":"developers"}]}', ""
            )
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                review_safety.time, "time", return_value=101
            ), mock.patch.object(publish_review.subprocess, "run", return_value=api_result) as run:
                self.assertEqual(
                    publish_review.main(
                        [
                            "--authorization",
                            token,
                            "--pr",
                            PR,
                            "--direct-reviewer",
                            "brett",
                            "--",
                            "--comment",
                            "hello",
                        ]
                    ),
                    review_safety.SAFETY_EXIT_CODE,
                )
            run.assert_called_once()


if __name__ == "__main__":
    unittest.main()

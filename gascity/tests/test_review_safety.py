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

    def test_canonical_review_sorts_comments_and_binds_every_anchor(self) -> None:
        review = {
            "event": "COMMENT",
            "body": "Inline findings.\n",
            "commit_id": "head-seven",
            "comments": [
                {"path": "z.py", "line": 9, "side": "RIGHT", "body": "Second\n"},
                {"path": "a.py", "line": 3, "side": "LEFT", "body": "First"},
            ],
        }
        canonical = review_safety.canonical_review(review)
        self.assertEqual(canonical["body"], "Inline findings.")
        self.assertEqual(canonical["comments"][0]["path"], "a.py")
        self.assertNotEqual(
            review_safety.review_digest(canonical),
            review_safety.review_digest({**canonical, "comments": [{**canonical["comments"][0], "line": 4}, canonical["comments"][1]]}),
        )
        with self.assertRaises(review_safety.SafetyError):
            review_safety.canonical_review({**review, "comments": [{"path": "../escape.py", "line": 1, "side": "RIGHT", "body": "No"}]})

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

    def test_publish_posts_head_pinned_inline_review_file(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            environment = self.env(city, PR_WATCH_REPOSITORY="acme/widgets")
            token = review_safety.reserve_dispatch_and_issue_authorization(
                CANONICAL, "repository:acme/widgets", head_oid="head-seven", now=100, env=environment
            )
            draft = Path(city) / "review.json"
            draft.write_text(json.dumps({"event": "COMMENT", "body": "Inline findings.", "commit_id": "head-seven", "comments": [{"path": "src/auth.py", "line": 42, "side": "RIGHT", "body": "Could this preserve the authorization boundary?"}]}))
            head = subprocess.CompletedProcess([], 0, '{"headRefOid":"head-seven","state":"OPEN"}', "")
            posted = subprocess.CompletedProcess([], 0, "", "")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(review_safety.time, "time", return_value=101), mock.patch.object(publish_review.subprocess, "run", side_effect=[head, posted]) as run:
                self.assertEqual(publish_review.main(["--authorization", token, "--pr", PR, "--review-file", str(draft)]), 0)
            self.assertEqual(run.call_args_list[1].args[0], ["gh", "api", "--method", "POST", "repos/acme/widgets/pulls/7/reviews", "--input", "-"])
            self.assertEqual(json.loads(run.call_args_list[1].kwargs["input"])["comments"][0]["path"], "src/auth.py")

    def test_publish_restores_token_after_github_client_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            environment = self.env(city, PR_WATCH_REPOSITORY="acme/widgets")
            token = review_safety.reserve_dispatch_and_issue_authorization(
                CANONICAL, "repository:acme/widgets", head_oid="head-seven", now=100, env=environment
            )
            draft = Path(city) / "review.json"
            draft.write_text(json.dumps({"event": "COMMENT", "body": "Inline findings.", "commit_id": "head-seven", "comments": [{"path": "src/auth.py", "line": 42, "side": "RIGHT", "body": "Could this preserve the authorization boundary?"}]}))
            head = subprocess.CompletedProcess([], 0, '{"headRefOid":"head-seven","state":"OPEN"}', "")
            rejected = subprocess.CompletedProcess([], 1, "", "gh: Unprocessable Entity (HTTP 422)\n")
            posted = subprocess.CompletedProcess([], 0, "", "")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                review_safety.time, "time", return_value=101
            ), mock.patch.object(
                publish_review.subprocess, "run", side_effect=[head, rejected, head, posted]
            ):
                self.assertEqual(publish_review.main(["--authorization", token, "--pr", PR, "--review-file", str(draft)]), 1)
                self.assertFalse(review_safety.read_authorization(token, env=environment)["consumed"])
                self.assertEqual(publish_review.main(["--authorization", token, "--pr", PR, "--review-file", str(draft)]), 0)
            with self.assertRaises(review_safety.SafetyError):
                review_safety.read_authorization(token, env=environment)

    def test_publish_keeps_token_consumed_after_ambiguous_failure(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            environment = self.env(city, PR_WATCH_REPOSITORY="acme/widgets")
            token = review_safety.reserve_dispatch_and_issue_authorization(
                CANONICAL, "repository:acme/widgets", head_oid="head-seven", now=100, env=environment
            )
            draft = Path(city) / "review.json"
            draft.write_text(json.dumps({"event": "COMMENT", "body": "Inline findings.", "commit_id": "head-seven", "comments": [{"path": "src/auth.py", "line": 42, "side": "RIGHT", "body": "Could this preserve the authorization boundary?"}]}))
            head = subprocess.CompletedProcess([], 0, '{"headRefOid":"head-seven","state":"OPEN"}', "")
            failed = subprocess.CompletedProcess([], 1, "", "gh: internal server error (HTTP 500)\n")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                review_safety.time, "time", return_value=101
            ), mock.patch.object(publish_review.subprocess, "run", side_effect=[head, failed]):
                self.assertEqual(publish_review.main(["--authorization", token, "--pr", PR, "--review-file", str(draft)]), 1)
            with self.assertRaises(review_safety.SafetyError):
                review_safety.read_authorization(token, env=environment)

    def test_publish_keeps_token_consumed_after_success_with_http_status_text(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            environment = self.env(city, PR_WATCH_REPOSITORY="acme/widgets")
            token = review_safety.reserve_dispatch_and_issue_authorization(
                CANONICAL, "repository:acme/widgets", head_oid="head-seven", now=100, env=environment
            )
            draft = Path(city) / "review.json"
            draft.write_text(json.dumps({"event": "COMMENT", "body": "Inline findings.", "commit_id": "head-seven", "comments": [{"path": "src/auth.py", "line": 42, "side": "RIGHT", "body": "Could this preserve the authorization boundary?"}]}))
            head = subprocess.CompletedProcess([], 0, '{"headRefOid":"head-seven","state":"OPEN"}', "")
            posted = subprocess.CompletedProcess([], 0, "", "warning mentions HTTP 422\n")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                review_safety.time, "time", return_value=101
            ), mock.patch.object(publish_review.subprocess, "run", side_effect=[head, posted]):
                self.assertEqual(publish_review.main(["--authorization", token, "--pr", PR, "--review-file", str(draft)]), 0)
            with self.assertRaises(review_safety.SafetyError):
                review_safety.read_authorization(token, env=environment)

    def test_publish_rechecks_direct_reviewer_for_review_file(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            environment = self.env(city, PR_WATCH_REPOSITORY="acme/widgets")
            token = review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", direct_reviewer="brett", head_oid="head-seven", now=100, env=environment)
            draft = Path(city) / "review.json"
            draft.write_text(json.dumps({"event": "COMMENT", "body": "Inline findings.", "commit_id": "head-seven", "comments": []}))
            requested = subprocess.CompletedProcess([], 0, '{"users":[{"login":"brett"}],"teams":[]}', "")
            head = subprocess.CompletedProcess([], 0, '{"headRefOid":"head-seven","state":"OPEN"}', "")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(review_safety.time, "time", return_value=101), mock.patch.object(publish_review.subprocess, "run", side_effect=[requested, head, subprocess.CompletedProcess([], 0, "", "")]) as run:
                self.assertEqual(publish_review.main(["--authorization", token, "--pr", PR, "--direct-reviewer", "brett", "--review-file", str(draft)]), 0)
            self.assertEqual(run.call_args_list[0].args[0], ["gh", "api", "repos/acme/widgets/pulls/7/requested_reviewers"])

    def test_publish_rejects_removed_direct_reviewer_for_review_file(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            environment = self.env(city, PR_WATCH_REPOSITORY="acme/widgets")
            token = review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", direct_reviewer="brett", head_oid="head-seven", now=100, env=environment)
            draft = Path(city) / "review.json"
            draft.write_text(json.dumps({"event": "COMMENT", "body": "Inline findings.", "commit_id": "head-seven", "comments": []}))
            removed = subprocess.CompletedProcess([], 0, '{"users":[],"teams":[]}', "")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(publish_review.subprocess, "run", return_value=removed) as run:
                self.assertEqual(publish_review.main(["--authorization", token, "--pr", PR, "--direct-reviewer", "brett", "--review-file", str(draft)]), review_safety.SAFETY_EXIT_CODE)
            run.assert_called_once()

    def test_publish_rejects_request_changes_review_file_without_consuming_authorization(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            environment = self.env(city, PR_WATCH_REPOSITORY="acme/widgets")
            token = review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", head_oid="head-seven", now=100, env=environment)
            draft = Path(city) / "review.json"
            draft.write_text(json.dumps({"event": "REQUEST_CHANGES", "body": "no", "commit_id": "head-seven", "comments": []}))
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(publish_review.subprocess, "run") as run:
                self.assertEqual(publish_review.main(["--authorization", token, "--pr", PR, "--review-file", str(draft)]), review_safety.SAFETY_EXIT_CODE)
            run.assert_not_called()
            self.assertFalse(review_safety.read_authorization(token, env=environment)["consumed"])


    def test_publish_rejects_unknown_stored_post_mode(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            environment = self.env(city, PR_WATCH_REPOSITORY="acme/widgets")
            token = review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", head_oid="head-seven", now=100, env=environment)
            auth_file = Path(city) / ".gc/pr-watch-control/review-authorizations.json"
            records = json.loads(auth_file.read_text())
            records[token]["post_mode"] = "unknown"
            auth_file.write_text(json.dumps(records))
            draft = Path(city) / "review.json"
            draft.write_text(json.dumps({"event": "COMMENT", "body": "Inline findings.", "commit_id": "head-seven", "comments": []}))
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(publish_review.subprocess, "run") as run:
                self.assertEqual(publish_review.main(["--authorization", token, "--pr", PR, "--review-file", str(draft)]), review_safety.SAFETY_EXIT_CODE)
            run.assert_not_called()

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




if __name__ == "__main__":
    unittest.main()

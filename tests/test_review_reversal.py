from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import revert_review  # noqa: E402

PR = "https://github.com/Acme/Widgets/pull/007"


class ReviewReversalTests(unittest.TestCase):
    def completed(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], returncode, stdout, stderr)

    def test_rejects_invalid_review_id_before_github_calls(self) -> None:
        with mock.patch.object(revert_review.subprocess, "run") as run:
            self.assertEqual(revert_review.main(["--pr", PR, "--review-id", "0"]), 2)
            self.assertEqual(revert_review.main(["--pr", PR, "--review-id", "nope"]), 2)
        run.assert_not_called()

    def test_rejects_duplicate_options_before_github_calls(self) -> None:
        with mock.patch.object(revert_review.subprocess, "run") as run:
            self.assertEqual(
                revert_review.main(
                    [
                        "--pr",
                        PR,
                        "--review-id",
                        "456",
                        "--reason",
                        "Automated review retracted.",
                        "--reason",
                        "Automated review retracted.",
                    ]
                ),
                2,
            )
        run.assert_not_called()

    def test_selects_latest_active_review_by_authenticated_user(self) -> None:
        viewer = self.completed(stdout='{"login":"brett"}')
        pages = self.completed(
            stdout=json.dumps(
                [
                    [{"id": 10, "user": {"login": "other"}, "state": "APPROVED"}],
                    [
                        {"id": 11, "user": {"login": "brett"}, "state": "DISMISSED"},
                        {"id": 12, "user": {"login": "brett"}, "state": "COMMENTED"},
                    ],
                ]
            )
        )
        review = self.completed(stdout=json.dumps({"id": 12, "user": {"login": "brett"}, "state": "COMMENTED"}))
        comments = self.completed(stdout="[]")
        dismissed = self.completed(stdout=json.dumps({"id": 12, "state": "DISMISSED"}))
        verified = self.completed(stdout=json.dumps({"id": 12, "user": {"login": "brett"}, "state": "DISMISSED"}))
        with mock.patch.object(revert_review.subprocess, "run", side_effect=[viewer, pages, review, comments, dismissed, verified]) as run:
            self.assertEqual(revert_review.main(["--pr", PR]), 0)
        self.assertEqual(run.call_args_list[1].args[0], ["gh", "api", "--paginate", "--slurp", "repos/acme/widgets/pulls/7/reviews"])
        self.assertEqual(run.call_args_list[2].args[0], ["gh", "api", "repos/acme/widgets/pulls/7/reviews/12"])

    def test_refuses_automatic_selection_without_an_active_authenticated_review(self) -> None:
        viewer = self.completed(stdout='{"login":"brett"}')
        pages = self.completed(stdout=json.dumps([[{"id": 11, "user": {"login": "brett"}, "state": "DISMISSED"}]]))
        with mock.patch.object(revert_review.subprocess, "run", side_effect=[viewer, pages]) as run:
            self.assertEqual(revert_review.main(["--pr", PR]), 1)
        self.assertEqual(len(run.call_args_list), 2)

    def test_refuses_review_by_another_user_before_writes(self) -> None:
        viewer = self.completed(stdout='{"login":"brett"}')
        review = self.completed(stdout=json.dumps({"id": 456, "user": {"login": "other"}, "state": "APPROVED"}))
        with mock.patch.object(revert_review.subprocess, "run", side_effect=[viewer, review]) as run:
            self.assertEqual(revert_review.main(["--pr", PR, "--review-id", "456"]), 1)
        self.assertEqual(
            [call.args[0] for call in run.call_args_list],
            [
                ["gh", "api", "user"],
                ["gh", "api", "repos/acme/widgets/pulls/7/reviews/456"],
            ],
        )

    def test_deletes_inline_comments_then_dismisses_submitted_review(self) -> None:
        viewer = self.completed(stdout='{"login":"brett"}')
        review = self.completed(stdout=json.dumps({"id": 456, "user": {"login": "brett"}, "state": "COMMENTED"}))
        comments = self.completed(stdout='[[{"id":11}],[{"id":12}]]')
        deleted = self.completed()
        dismissed = self.completed(stdout=json.dumps({"id": 456, "state": "DISMISSED"}))
        verified = self.completed(stdout=json.dumps({"id": 456, "user": {"login": "brett"}, "state": "DISMISSED"}))
        with mock.patch.object(revert_review.subprocess, "run", side_effect=[viewer, review, comments, deleted, deleted, dismissed, verified]) as run:
            self.assertEqual(
                revert_review.main(["--pr", PR, "--review-id", "456", "--reason", "Automation error"]),
                0,
            )
        self.assertEqual(
            run.call_args_list[2].args[0],
            ["gh", "api", "--paginate", "--slurp", "repos/acme/widgets/pulls/7/reviews/456/comments"],
        )
        self.assertEqual(run.call_args_list[3].args[0], ["gh", "api", "--method", "DELETE", "repos/acme/widgets/pulls/comments/11"])
        self.assertEqual(run.call_args_list[4].args[0], ["gh", "api", "--method", "DELETE", "repos/acme/widgets/pulls/comments/12"])
        self.assertEqual(
            run.call_args_list[5].args[0],
            [
                "gh",
                "api",
                "--method",
                "PUT",
                "repos/acme/widgets/pulls/7/reviews/456/dismissals",
                "-f",
                "message=Automation error",
                "-f",
                "event=DISMISS",
            ],
        )

    def test_stops_after_inline_comment_deletion_failure_without_dismissing(self) -> None:
        viewer = self.completed(stdout='{"login":"brett"}')
        review = self.completed(stdout=json.dumps({"id": 456, "user": {"login": "brett"}, "state": "APPROVED"}))
        comments = self.completed(stdout='[[{"id":11}],[{"id":12}]]')
        deleted = self.completed()
        failed = self.completed(returncode=1, stderr="cannot delete")
        with mock.patch.object(revert_review.subprocess, "run", side_effect=[viewer, review, comments, deleted, failed]) as run:
            self.assertEqual(revert_review.main(["--pr", PR, "--review-id", "456"]), 1)
        self.assertEqual(len(run.call_args_list), 5)

    def test_deletes_pending_review_and_verifies_its_absence(self) -> None:
        viewer = self.completed(stdout='{"login":"brett"}')
        review = self.completed(stdout=json.dumps({"id": 456, "user": {"login": "brett"}, "state": "PENDING"}))
        deleted = self.completed()
        missing = self.completed(returncode=1, stderr="HTTP 404: Not Found")
        with mock.patch.object(revert_review.subprocess, "run", side_effect=[viewer, review, deleted, missing]) as run:
            self.assertEqual(revert_review.main(["--pr", PR, "--review-id", "456"]), 0)
        self.assertEqual(run.call_args_list[2].args[0], ["gh", "api", "--method", "DELETE", "repos/acme/widgets/pulls/7/reviews/456"])


if __name__ == "__main__":
    unittest.main()

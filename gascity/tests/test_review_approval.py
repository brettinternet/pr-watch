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
import request_review_approval  # noqa: E402
import review_safety  # noqa: E402

PR = "https://github.com/acme/widgets/pull/7"
HEAD = "head-seven"
REVIEW = {
    "event": "COMMENT",
    "body": "Inline findings.",
    "commit_id": HEAD,
    "comments": [{"path": "src/auth.py", "line": 42, "side": "RIGHT", "body": "Could this preserve authorization?"}],
}


class ReviewApprovalTests(unittest.TestCase):
    def environment(self, city: str) -> dict[str, str]:
        return {"GC_CITY": city, "PR_WATCH_REPOSITORY": "acme/widgets"}

    def gate(self, city: str) -> str:
        return review_safety.reserve_dispatch_and_issue_authorization(PR, "repository:acme/widgets", post_mode="mail", head_oid=HEAD, now=100, env=self.environment(city))

    def send_result(self) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 0, json.dumps({"message": {"id": "message-1", "thread_id": "thread-1"}}), "")

    def approved_thread(self) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 0, json.dumps({"thread_id": "thread-1", "messages": [{"id": "message-1"}, {"id": "message-2", "from": "human", "reply_to": "message-1", "body": "approve"}]}), "")

    def test_request_persists_full_inline_review_digest(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            environment = self.environment(city)
            token = self.gate(city)
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(request_review_approval.subprocess, "run", return_value=self.send_result()):
                request_review_approval.send_request(PR, HEAD, REVIEW, token=token)
            record = review_safety.gate_record(token, env=environment)
            self.assertEqual(record["review"]["comments"][0]["path"], "src/auth.py")
            self.assertNotEqual(record["review_digest"], review_safety.review_digest({**REVIEW, "comments": [{**REVIEW["comments"][0], "line": 43}]}))

    def test_mail_publication_posts_only_stored_review(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            environment = self.environment(city)
            token = self.gate(city)
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(request_review_approval.subprocess, "run", return_value=self.send_result()):
                request_review_approval.send_request(PR, HEAD, REVIEW, token=token)
            head = subprocess.CompletedProcess([], 0, json.dumps({"headRefOid": HEAD, "state": "OPEN"}), "")
            posted = subprocess.CompletedProcess([], 0, "", "")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(publish_review.subprocess, "run", side_effect=[head, self.approved_thread(), posted]) as run:
                self.assertEqual(publish_review.main(["--authorization", token, "--pr", PR]), 0)
            self.assertEqual(run.call_args_list[-1].args[0], ["gh", "api", "--method", "POST", "repos/acme/widgets/pulls/7/reviews", "--input", "-"])
            self.assertEqual(json.loads(run.call_args_list[-1].kwargs["input"]), review_safety.canonical_review(REVIEW))

    def test_mail_publication_restores_approved_draft_after_github_client_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            environment = self.environment(city)
            token = self.gate(city)
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(request_review_approval.subprocess, "run", return_value=self.send_result()):
                request_review_approval.send_request(PR, HEAD, REVIEW, token=token)
            head = subprocess.CompletedProcess([], 0, json.dumps({"headRefOid": HEAD, "state": "OPEN"}), "")
            rejected = subprocess.CompletedProcess([], 1, "", "gh: Unprocessable Entity (HTTP 422)\n")
            posted = subprocess.CompletedProcess([], 0, "", "")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                publish_review.subprocess, "run", side_effect=[head, self.approved_thread(), rejected, head, self.approved_thread(), posted]
            ):
                self.assertEqual(publish_review.main(["--authorization", token, "--pr", PR]), 1)
                self.assertFalse(review_safety.gate_record(token, env=environment)["consumed"])
                self.assertEqual(publish_review.main(["--authorization", token, "--pr", PR]), 0)
            with self.assertRaises(review_safety.SafetyError):
                review_safety.gate_record(token, env=environment)

    def test_mail_publication_rejects_tampered_comment_digest(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            environment = self.environment(city)
            token = self.gate(city)
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(request_review_approval.subprocess, "run", return_value=self.send_result()):
                request_review_approval.send_request(PR, HEAD, REVIEW, token=token)
            path = Path(city) / ".gc/pr-watch-control/review-authorizations.json"
            records = json.loads(path.read_text())
            records[token]["review"]["comments"][0]["line"] = 43
            path.write_text(json.dumps(records))
            head = subprocess.CompletedProcess([], 0, json.dumps({"headRefOid": HEAD, "state": "OPEN"}), "")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(publish_review.subprocess, "run", return_value=head) as run:
                self.assertEqual(publish_review.main(["--authorization", token, "--pr", PR]), review_safety.SAFETY_EXIT_CODE)
            run.assert_called_once()


if __name__ == "__main__":
    unittest.main()

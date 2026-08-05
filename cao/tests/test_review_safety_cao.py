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

PR = "https://github.com/Acme/Widgets/pull/007"
CANONICAL = "https://github.com/acme/widgets/pull/7"
HEAD = "head-seven"
REVIEW = {
    "event": "COMMENT",
    "body": "Inline findings.",
    "commit_id": HEAD,
    "comments": [{"path": "src/auth.py", "line": 42, "side": "RIGHT", "body": "Check this boundary."}],
}


class ReviewSafetyCaoTests(unittest.TestCase):
    def setUp(self) -> None:
        self._cao_fixture = tempfile.TemporaryDirectory()
        self.cao_fixture_root = Path(self._cao_fixture.name)
        self.cao_dotenv = self.cao_fixture_root / ".env"
        self.cao_dotenv.write_text("PR_WATCH_REPOSITORY=acme/widgets\n", encoding="utf-8")
        self._cao_root_patch = mock.patch.object(review_safety, "cao_root", return_value=self.cao_fixture_root)
        self._cao_root_patch.start()

    def tearDown(self) -> None:
        self._cao_root_patch.stop()
        self._cao_fixture.cleanup()
    def env(self, control: str, state: str | None = None, **values: str) -> dict[str, str]:
        result = {"PR_WATCH_CONTROL_DIR": control, **values}
        if state is not None:
            result["PR_WATCH_STATE_DIR"] = state
        return result

    def gate(
        self,
        control: str,
        *,
        post_mode: str = "approval",
        head: str = HEAD,
        direct_reviewer: str = "",
        **values: str,
    ) -> str:
        return review_safety.reserve_dispatch_and_issue_authorization(
            CANONICAL,
            "repository:acme/widgets",
            direct_reviewer=direct_reviewer,
            post_mode=post_mode,
            head_oid=head,
            now=100,
            env=self.env(control, PR_WATCH_REPOSITORY="acme/widgets", **values),
        )

    def request(
        self,
        control: str,
        state: str,
        token: str,
        review: object = REVIEW,
        direct_reviewer: str = "",
    ) -> dict[str, str]:
        environment = self.env(control, state, PR_WATCH_REPOSITORY="acme/widgets")
        with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
            request_review_approval.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, "", ""),
        ):
            return request_review_approval.send_request(
                CANONICAL,
                HEAD,
                review,
                token=token,
                direct_reviewer=direct_reviewer,
            )

    def test_approval_authorization_has_no_expiry_and_activation_is_single_use(self) -> None:
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as state:
            environment = self.env(directory, PR_WATCH_REPOSITORY="acme/widgets")
            token = self.gate(directory)
            review_safety.bind_gate_session(token, "cao-review-acme-widgets-7-head-seven", env=environment)
            record = review_safety.read_authorization(token, env=environment)
            self.assertIsNone(record["expires_at"])
            self.assertTrue(record["inline_comments"])
            self.assertEqual(record["session_name"], "cao-review-acme-widgets-7-head-seven")
            self.request(directory, state, token)
            auto = review_safety.activate_gate_authorization(
                token,
                CANONICAL,
                head_oid=HEAD,
                review=REVIEW,
                now=100,
                env=environment,
            )
            self.assertTrue(review_safety.read_authorization(auto, env=environment)["inline_comments"])
            self.assertEqual(review_safety.consume_authorization(auto, CANONICAL, now=101, env=environment), "repository:acme/widgets")
            with self.assertRaisesRegex(review_safety.SafetyError, "already-consumed"):
                review_safety.read_authorization(token, env=environment)
            with self.assertRaisesRegex(review_safety.SafetyError, "already-consumed"):
                review_safety.consume_authorization(auto, CANONICAL, now=102, env=environment)

    def test_hourly_budget_and_emergency_latch_are_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            environment = self.env(directory, PR_WATCH_REPOSITORY="acme/widgets")
            marker = review_safety.emergency_marker(environment)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(json.dumps({"activated_at": "2026-08-04T16:00:00Z"}), encoding="utf-8")
            self.assertTrue(review_safety.emergency_active(environment))
            with self.assertRaisesRegex(review_safety.SafetyError, "Emergency stop"):
                review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", now=100, env=environment)
            marker.unlink()
            review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", now=100, env=environment)
            with self.assertRaises(review_safety.RateLimitError):
                review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", now=3_699, env=environment)
            review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", now=3_700, env=environment)
    def test_malformed_or_non_object_budget_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            environment = self.env(directory, PR_WATCH_REPOSITORY="acme/widgets")
            budget = Path(directory) / "review-dispatch-budget.json"
            budget.write_text("{not-json", encoding="utf-8")
            with self.assertRaisesRegex(review_safety.SafetyError, "budget"):
                review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", now=100, env=environment)
            self.assertEqual(budget.read_text(encoding="utf-8"), "{not-json")
            budget.write_text("[]", encoding="utf-8")
            with self.assertRaisesRegex(review_safety.SafetyError, "budget"):
                review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", now=100, env=environment)
            self.assertEqual(budget.read_text(encoding="utf-8"), "[]")
            for invalid in ({}, {"last_reserved_at": None}, {"last_reserved_at": float("nan")}, {"last_reserved_at": float("-inf")}):
                budget.write_text(json.dumps(invalid), encoding="utf-8")
                with self.assertRaisesRegex(review_safety.SafetyError, "timestamp"):
                    review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", now=100, env=environment)


    def test_inline_policy_rejects_unanchored_findings(self) -> None:
        unanchored_approval = {
            "event": "APPROVE",
            "body": "Two non-blocking things worth a look.",
            "commit_id": HEAD,
            "comments": [],
        }
        unanchored_comment = {**unanchored_approval, "event": "COMMENT"}
        with self.assertRaisesRegex(review_safety.SafetyError, "approval reviews must have an empty body"):
            review_safety.canonical_review(unanchored_approval, inline_comments=True)
        with self.assertRaisesRegex(review_safety.SafetyError, "comment reviews require inline comments"):
            review_safety.canonical_review(unanchored_comment, inline_comments=True)
        self.assertEqual(
            review_safety.canonical_review(unanchored_comment, inline_comments=False),
            unanchored_comment,
        )

    def test_approval_request_rejects_unanchored_inline_draft(self) -> None:
        review = {
            "event": "APPROVE",
            "body": "Two non-blocking things worth a look.",
            "commit_id": HEAD,
            "comments": [],
        }
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as state:
            token = self.gate(directory)
            with self.assertRaisesRegex(review_safety.SafetyError, "approval reviews must have an empty body"):
                self.request(directory, state, token, review)

    def test_auto_publish_rejects_unanchored_inline_draft(self) -> None:
        review = {"event": "COMMENT", "body": "A finding.", "commit_id": HEAD, "comments": []}
        with tempfile.TemporaryDirectory() as directory:
            environment = self.env(directory, PR_WATCH_REPOSITORY="acme/widgets")
            token = self.gate(directory, post_mode="auto")
            draft = Path(directory) / "review.json"
            draft.write_text(json.dumps(review), encoding="utf-8")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(publish_review.subprocess, "run") as run:
                self.assertEqual(
                    publish_review.main(["--authorization", token, "--pr", PR, "--review-file", str(draft)]),
                    review_safety.SAFETY_EXIT_CODE,
                )
            run.assert_not_called()

    def test_scope_is_rechecked_at_publication(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            scoped = self.env(directory, PR_WATCH_REPOSITORY="acme/widgets")
            token = review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", now=100, env=scoped)
            self.assertTrue(self.cao_dotenv.is_file())
            self.assertEqual(self.cao_dotenv.read_text(encoding="utf-8"), "PR_WATCH_REPOSITORY=acme/widgets\n")
            self.cao_dotenv.write_text("PR_WATCH_REPOSITORY=evil/widgets\n", encoding="utf-8")
            changed = self.env(directory)
            with self.assertRaisesRegex(review_safety.SafetyError, "configured repository scope"):
                review_safety.consume_authorization(token, CANONICAL, now=101, env=changed)

    def test_request_stages_revisions_and_is_idempotent_for_same_draft(self) -> None:
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as state:
            token = self.gate(directory)
            first = self.request(directory, state, token)
            second = self.request(directory, state, token)
            self.assertEqual(first["reused"], "false")
            self.assertEqual(second["reused"], "true")
            different = {**REVIEW, "comments": [{**REVIEW["comments"][0], "line": 43}]}
            revised = self.request(directory, state, token, different)
            self.assertEqual(revised["revision"], "2")
            events = (Path(state) / "events.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(events), 2)
            record = json.loads((Path(directory) / "review-authorizations.json").read_text(encoding="utf-8"))[token]
            self.assertEqual(record["review"], review_safety.canonical_review(different))
            self.assertEqual([item["digest"] for item in record["review_revisions"]], [review_safety.review_digest(REVIEW), review_safety.review_digest(different)])
            environment = self.env(directory, PR_WATCH_REPOSITORY="acme/widgets")
            fresh = review_safety.activate_gate_authorization(token, CANONICAL, head_oid=HEAD, review=REVIEW, env=environment)
            self.assertEqual(review_safety.read_authorization(fresh, env=environment)["review"], review_safety.canonical_review(REVIEW))

    def test_activation_requires_review_head_digest_and_direct_reviewer_bindings(self) -> None:
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as state:
            token = self.gate(directory, direct_reviewer="Brett")
            self.request(directory, state, token, direct_reviewer="brett")
            environment = self.env(directory, PR_WATCH_REPOSITORY="acme/widgets")
            with self.assertRaisesRegex(review_safety.SafetyError, "different PR head"):
                review_safety.activate_gate_authorization(token, CANONICAL, head_oid="other", review=REVIEW, direct_reviewer="brett", env=environment)
            with self.assertRaisesRegex(review_safety.SafetyError, "different direct reviewer"):
                review_safety.activate_gate_authorization(token, CANONICAL, head_oid=HEAD, review=REVIEW, direct_reviewer="someone", env=environment)
            tampered = {**REVIEW, "body": "tampered"}
            with self.assertRaisesRegex(review_safety.SafetyError, "authorized review draft"):
                review_safety.activate_gate_authorization(token, CANONICAL, head_oid=HEAD, review=tampered, direct_reviewer="brett", env=environment)
            fresh = review_safety.activate_gate_authorization(token, CANONICAL, head_oid=HEAD, review=REVIEW, direct_reviewer="brett", now=101, env=environment)
            self.assertEqual(review_safety.read_authorization(fresh, env=environment)["post_mode"], "auto")
            with self.assertRaises(review_safety.SafetyError):
                review_safety.gate_record(token, env=environment)

    def test_terminate_gate_closes_approval_and_blocks_re_request(self) -> None:
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as state:
            token = self.gate(directory)
            self.request(directory, state, token)
            environment = self.env(directory, state, PR_WATCH_REPOSITORY="acme/widgets")
            review_safety.terminate_gate(token, reason="declined", now=101, env=environment)
            raw = json.loads((Path(directory) / "review-authorizations.json").read_text(encoding="utf-8"))
            self.assertTrue(raw[token]["consumed"])
            self.assertEqual(raw[token]["terminal_reason"], "declined")
            with mock.patch.dict(os.environ, environment, clear=True):
                with self.assertRaisesRegex(review_safety.SafetyError, "already-consumed"):
                    request_review_approval.send_request(CANONICAL, HEAD, REVIEW, token=token)
    def test_auto_publication_posts_pinned_review_and_consumes_token(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            environment = self.env(directory, PR_WATCH_REPOSITORY="acme/widgets")
            token = self.gate(directory, post_mode="auto", head=HEAD)
            draft = Path(directory) / "review.json"
            draft.write_text(json.dumps(REVIEW), encoding="utf-8")
            head = subprocess.CompletedProcess([], 0, json.dumps({"headRefOid": HEAD, "state": "OPEN"}), "")
            posted = subprocess.CompletedProcess([], 0, "", "")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(review_safety.time, "time", return_value=101), mock.patch.object(
                publish_review.subprocess, "run", side_effect=[head, posted]
            ) as run:
                self.assertEqual(
                    publish_review.main(["--authorization", token, "--pr", PR, "--review-file", str(draft)]),
                    0,
                )
            self.assertEqual(run.call_args_list[-1].args[0], ["gh", "api", "--method", "POST", "repos/acme/widgets/pulls/7/reviews", "--input", "-"])
            self.assertEqual(json.loads(run.call_args_list[-1].kwargs["input"]), review_safety.canonical_review(REVIEW))
            with self.assertRaises(review_safety.SafetyError):
                review_safety.read_authorization(token, env=environment)

    def test_publish_restores_token_after_github_client_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            environment = self.env(directory, PR_WATCH_REPOSITORY="acme/widgets")
            token = self.gate(directory, post_mode="auto", head=HEAD)
            draft = Path(directory) / "review.json"
            draft.write_text(json.dumps(REVIEW), encoding="utf-8")
            head = subprocess.CompletedProcess([], 0, json.dumps({"headRefOid": HEAD, "state": "OPEN"}), "")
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
        with tempfile.TemporaryDirectory() as directory:
            environment = self.env(directory, PR_WATCH_REPOSITORY="acme/widgets")
            token = self.gate(directory, post_mode="auto", head=HEAD)
            draft = Path(directory) / "review.json"
            draft.write_text(json.dumps(REVIEW), encoding="utf-8")
            head = subprocess.CompletedProcess([], 0, json.dumps({"headRefOid": HEAD, "state": "OPEN"}), "")
            failed = subprocess.CompletedProcess([], 1, "", "gh: internal server error (HTTP 500)\n")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                review_safety.time, "time", return_value=101
            ), mock.patch.object(publish_review.subprocess, "run", side_effect=[head, failed]):
                self.assertEqual(publish_review.main(["--authorization", token, "--pr", PR, "--review-file", str(draft)]), 1)
            with self.assertRaises(review_safety.SafetyError):
                review_safety.read_authorization(token, env=environment)

    def test_publish_keeps_token_consumed_after_success_with_http_status_text(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            environment = self.env(directory, PR_WATCH_REPOSITORY="acme/widgets")
            token = self.gate(directory, post_mode="auto", head=HEAD)
            draft = Path(directory) / "review.json"
            draft.write_text(json.dumps(REVIEW), encoding="utf-8")
            head = subprocess.CompletedProcess([], 0, json.dumps({"headRefOid": HEAD, "state": "OPEN"}), "")
            posted = subprocess.CompletedProcess([], 0, "", "warning mentions HTTP 422\n")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                review_safety.time, "time", return_value=101
            ), mock.patch.object(publish_review.subprocess, "run", side_effect=[head, posted]):
                self.assertEqual(publish_review.main(["--authorization", token, "--pr", PR, "--review-file", str(draft)]), 0)
            with self.assertRaises(review_safety.SafetyError):
                review_safety.read_authorization(token, env=environment)

    def test_publish_rejects_approval_gate_and_requires_local_cli(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            environment = self.env(directory, PR_WATCH_REPOSITORY="acme/widgets")
            token = self.gate(directory)
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(publish_review.subprocess, "run") as run:
                self.assertEqual(
                    publish_review.main(["--authorization", token, "--pr", PR]),
                    review_safety.SAFETY_EXIT_CODE,
                )
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()

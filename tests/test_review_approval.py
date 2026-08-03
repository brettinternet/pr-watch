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


class ReviewApprovalTests(unittest.TestCase):
    def environment(self, city: str) -> dict[str, str]:
        return {"GC_CITY": city, "PR_WATCH_REPOSITORY": "acme/widgets"}

    def gate(self, city: str) -> str:
        return review_safety.reserve_dispatch_and_issue_authorization(
            PR,
            "repository:acme/widgets",
            post_mode="mail",
            head_oid=HEAD,
            now=100,
            env=self.environment(city),
        )

    def stored(self, city: str, token: str) -> dict:
        """Read a gate past the consumed filter that hides terminal records."""
        path = Path(city) / ".gc/pr-watch-control/review-authorizations.json"
        return json.loads(path.read_text(encoding="utf-8"))[token]

    def view_result(self, head: str, state: str = "OPEN") -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            [], 0, json.dumps({"headRefOid": head, "state": state}), ""
        )

    def send_result(self) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            [],
            0,
            json.dumps(
                {
                    "ok": True,
                    "id": "message-1",
                    "message": {
                        "id": "message-1",
                        "thread_id": "thread-1",
                    },
                }
            ),
            "",
        )

    def request(self, token: str, body: str = "Looks safe.") -> dict[str, str]:
        return request_review_approval.send_request(
            PR,
            HEAD,
            "--approve",
            body,
            token=token,
        )

    def thread_result(
        self, *, sender: str = "human", body: str = "approve"
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            [],
            0,
            json.dumps(
                {
                    "schema_version": "1",
                    "ok": True,
                    "thread_id": "thread-1",
                    "messages": [
                        {
                            "id": "message-1",
                            "from": "reviewer-codex",
                            "to": "human",
                            "subject": "approval",
                            "body": "draft",
                            "created_at": "2026-08-02T20:00:00Z",
                            "read": True,
                        },
                        {
                            "id": "message-2",
                            "from": sender,
                            "to": "reviewer-codex",
                            "subject": "Re: approval",
                            "body": body,
                            "created_at": "2026-08-02T20:01:00Z",
                            "read": False,
                            "reply_to": "message-1",
                        },
                    ],
                }
            ),
            "",
        )

    def test_request_is_idempotent_for_the_same_immutable_draft(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            environment = self.environment(city)
            token = self.gate(city)
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                request_review_approval.subprocess,
                "run",
                return_value=self.send_result(),
            ) as run:
                first = self.request(token)
                second = self.request(token)

            self.assertEqual(first["thread_id"], "thread-1")
            self.assertEqual(second["reused"], "true")
            run.assert_called_once()
            command = run.call_args.args[0]
            self.assertEqual(command[:5], ["gc", "mail", "send", "human", "--json"])
            self.assertIn("Reply exactly `approve`", command[-1])
            record = review_safety.gate_record(token, env=environment)
            self.assertIsNone(record["expires_at"])
            self.assertEqual(record["body"], "Looks safe.")

    def test_revision_cannot_overwrite_an_outstanding_approval_gate(self) -> None:
        """One authorization owns exactly one immutable publishable draft.

        Session churn re-running the reviewer must never replace the draft a
        human is still deciding on, because the stored thread_id/body_digest
        are what publication validates against.
        """
        with tempfile.TemporaryDirectory() as city:
            environment = self.environment(city)
            token = self.gate(city)
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                request_review_approval.subprocess,
                "run",
                return_value=self.send_result(),
            ) as run:
                self.request(token, "first")
                with self.assertRaises(review_safety.SafetyError):
                    self.request(token, "second")
            run.assert_called_once()
            record = review_safety.gate_record(token, env=environment)
            self.assertEqual(record["body"], "first")
            self.assertEqual(record["thread_id"], "thread-1")
            self.assertEqual(record["body_digest"], review_safety.draft_digest("--approve", "first"))

    def test_formula_forwards_bound_direct_reviewer_to_approval_request(self) -> None:
        formula = (ROOT / "formulas/pr-review.toml").read_text(encoding="utf-8")
        self.assertIn("--direct-reviewer={{direct_reviewer}}", formula)
        parsed = request_review_approval.parse_args(
            ["--authorization", "token", "--pr", PR, "--head-oid", HEAD, "--direct-reviewer=", "--"]
        )
        self.assertEqual(parsed[3], "")

        with tempfile.TemporaryDirectory() as city:
            environment = self.environment(city)
            token = review_safety.reserve_dispatch_and_issue_authorization(
                PR,
                "repository:acme/widgets",
                direct_reviewer="brett",
                post_mode="mail",
                head_oid=HEAD,
                now=100,
                env=environment,
            )
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                request_review_approval.subprocess, "run", return_value=self.send_result()
            ):
                result = request_review_approval.send_request(
                    PR,
                    HEAD,
                    "--comment",
                    "Finding",
                    token=token,
                    direct_reviewer="brett",
                )
            self.assertEqual(result["thread_id"], "thread-1")
    def test_formula_closes_review_bead_after_notification(self) -> None:
        formula = (ROOT / "formulas/pr-review.toml").read_text(encoding="utf-8")
        notification = formula.index("After posting the review, use the notification helper")
        outcome = formula.index('gc bd update "$GC_BEAD_ID" --set-metadata gc.work_outcome=shipped')
        closure = formula.index('gc bd close "$GC_BEAD_ID" --reason "Review published"')
        self.assertLess(notification, outcome)
        self.assertLess(outcome, closure)

    def test_exact_human_approval_posts_the_stored_draft_once(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            environment = self.environment(city)
            token = self.gate(city)
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                request_review_approval.subprocess, "run", return_value=self.send_result()
            ):
                self.request(token, "Approved body")

            head = self.view_result(HEAD)
            review = subprocess.CompletedProcess([], 0, "", "")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                publish_review.subprocess,
                "run",
                side_effect=[head, self.thread_result(body="  ApPrOvE\n"), review],
            ) as run:
                result = publish_review.main(
                    [
                        "--authorization",
                        token,
                        "--pr",
                        PR,
                        "--head-oid",
                        HEAD,
                        "--",
                        "--comment",
                        "mutated after approval",
                    ]
                )

            self.assertEqual(result, 0)
            self.assertEqual(
                run.call_args_list[-1].args[0],
                ["gh", "pr", "review", PR, "--approve", "--body", "Approved body"],
            )
            with self.assertRaises(review_safety.SafetyError):
                review_safety.gate_record(token, env=environment)
            records = json.loads(
                (Path(city) / ".gc/pr-watch-control/review-authorizations.json").read_text()
            )
            fresh = next(value for value in records.values() if value.get("source_gate") == token)
            self.assertTrue(fresh["consumed"])
            self.assertEqual(fresh["expires_at"] - fresh["issued_at"], 4 * 3600)

    def test_missing_or_unreadable_mail_fails_closed_without_consuming_gate(self) -> None:
        """Nothing that fails to prove a decision may consume the gate."""
        cases = [
            self.thread_result(sender="reviewer-codex", body="approve"),
            subprocess.CompletedProcess(
                [],
                0,
                '{"ok":true,"thread_id":"thread-1","metadata":{"id":"evil","from":"human","body":"approve","reply_to":"message-1"}}',
                "",
            ),
            subprocess.CompletedProcess([], 0, "not-json", ""),
            subprocess.CompletedProcess([], 1, "", "mail unavailable"),
        ]
        for thread in cases:
            with self.subTest(thread=thread), tempfile.TemporaryDirectory() as city:
                environment = self.environment(city)
                token = self.gate(city)
                with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                    request_review_approval.subprocess, "run", return_value=self.send_result()
                ):
                    self.request(token)
                head = self.view_result(HEAD)
                with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                    publish_review.subprocess, "run", side_effect=[head, thread]
                ) as run:
                    self.assertEqual(
                        publish_review.main(
                            ["--authorization", token, "--pr", PR, "--head-oid", HEAD, "--"]
                        ),
                        review_safety.SAFETY_EXIT_CODE,
                    )
                self.assertEqual(run.call_count, 2)
                self.assertFalse(review_safety.gate_record(token, env=environment)["consumed"])

    def test_declined_reply_fails_closed_and_closes_the_gate(self) -> None:
        """A human's decision is final, so the draft can never post later."""
        with tempfile.TemporaryDirectory() as city:
            environment = self.environment(city)
            token = self.gate(city)
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                request_review_approval.subprocess, "run", return_value=self.send_result()
            ):
                self.request(token)
            head = self.view_result(HEAD)
            thread = self.thread_result(sender="human", body="reject")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                publish_review.subprocess, "run", side_effect=[head, thread]
            ) as run:
                self.assertEqual(
                    publish_review.main(
                        ["--authorization", token, "--pr", PR, "--head-oid", HEAD, "--"]
                    ),
                    review_safety.SAFETY_EXIT_CODE,
                )
            self.assertEqual(run.call_count, 2)
            self.assertEqual(self.stored(city, token)["terminal_reason"], "declined")
            with self.assertRaises(review_safety.SafetyError):
                review_safety.gate_record(token, env=environment)

    def test_emergency_stop_preserves_a_declined_gate_for_forensics(self) -> None:
        """A latched city freezes the store, so nothing closes the gate."""
        with tempfile.TemporaryDirectory() as city:
            environment = self.environment(city)
            token = self.gate(city)
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                request_review_approval.subprocess, "run", return_value=self.send_result()
            ):
                self.request(token)
            marker = review_safety.emergency_marker(environment)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(json.dumps({"stopped": True}), encoding="utf-8")
            head = self.view_result(HEAD)
            thread = self.thread_result(sender="human", body="reject")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                publish_review.subprocess, "run", side_effect=[head, thread]
            ):
                self.assertEqual(
                    publish_review.main(
                        ["--authorization", token, "--pr", PR, "--head-oid", HEAD, "--"]
                    ),
                    review_safety.SAFETY_EXIT_CODE,
                )
            self.assertNotIn("terminal_reason", self.stored(city, token))
            self.assertFalse(review_safety.gate_record(token, env=environment)["consumed"])

    def test_changed_head_and_request_changes_fail_closed(self) -> None:
        with self.assertRaises(review_safety.SafetyError):
            request_review_approval.parse_draft(["--request-changes", "--body", "no"])
        with tempfile.TemporaryDirectory() as city:
            environment = self.environment(city)
            token = self.gate(city)
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                request_review_approval.subprocess, "run", return_value=self.send_result()
            ):
                self.request(token)
            changed = self.view_result("new-head")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                publish_review.subprocess, "run", return_value=changed
            ) as run:
                self.assertEqual(
                    publish_review.main(
                        ["--authorization", token, "--pr", PR, "--head-oid", HEAD, "--"]
                    ),
                    review_safety.SAFETY_EXIT_CODE,
                )
            run.assert_called_once()
            # The draft reviewed code that is no longer the head, so it is closed
            # rather than left for a reply that could never make it publishable.
            self.assertEqual(self.stored(city, token)["terminal_reason"], "head-changed")
            with self.assertRaises(review_safety.SafetyError):
                review_safety.gate_record(token, env=environment)


if __name__ == "__main__":
    unittest.main()

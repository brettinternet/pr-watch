"""Approval replies must survive reviewer-session retirement.

A mail-mode review parks its owning session while a human decides. The
reconciler retires that session (``max_active_sessions = 1`` drains a
singleton once demand reaches zero), and Gas City addresses the human's reply
bead to the retired session's ephemeral ID. Nothing then resumes the logical
reviewer, so the approval is stranded.

These tests pin the durable, session-independent recovery path: the outstanding
gate persisted in ``review-authorizations.json`` is reconciled from the mail
*thread*, which is addressable without any live session.
"""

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

import reconcile_review_approvals  # noqa: E402
import request_review_approval  # noqa: E402
import review_safety  # noqa: E402


PR = "https://github.com/acme/widgets/pull/7"
HEAD = "head-seven"
BODY = "Reserve capacity before open_conversation/2."


class ReviewApprovalReconcileTests(unittest.TestCase):
    def environment(self, city: str) -> dict[str, str]:
        return {"GC_CITY": city, "PR_WATCH_REPOSITORY": "acme/widgets"}

    def outstanding_gate(self, city: str, *, body: str = BODY) -> str:
        """Create the exact state a retired reviewer leaves behind."""
        environment = self.environment(city)
        token = review_safety.reserve_dispatch_and_issue_authorization(
            PR,
            "repository:acme/widgets",
            post_mode="mail",
            head_oid=HEAD,
            now=100,
            env=environment,
        )
        send = subprocess.CompletedProcess(
            [],
            0,
            json.dumps({"ok": True, "message": {"id": "message-1", "thread_id": "thread-1"}}),
            "",
        )
        with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
            request_review_approval.subprocess, "run", return_value=send
        ):
            request_review_approval.send_request(PR, HEAD, "--comment", body, token=token)
        return token

    def thread(self, *, sender: str = "human", body: str = "approve") -> str:
        """A thread whose reply is addressed to a now-closed session."""
        return json.dumps(
            {
                "thread_id": "thread-1",
                "messages": [
                    {
                        "id": "message-1",
                        "from": "reviewer-omp",
                        "to": "human",
                        "body": "GitHub review approval requested",
                        "read": True,
                    },
                    {
                        "id": "message-2",
                        "from": sender,
                        "to": "reviewer-omp",
                        "reply_to": "message-1",
                        "body": body,
                        "read": False,
                    },
                ],
            }
        )

    def view_json(self, head: str = HEAD, state: str = "OPEN") -> str:
        return json.dumps({"headRefOid": head, "state": state})

    def run_reconcile(self, city: str, thread_json: str, view_json: str | None = None) -> tuple[int, list[list[str]]]:
        """Reconcile with mail reads stubbed and `gh` calls captured."""
        environment = self.environment(city)
        commands: list[list[str]] = []

        def fake_run(command, *args, **kwargs):  # type: ignore[no-untyped-def]
            commands.append(list(command))
            if command[:3] == ["gc", "mail", "thread"]:
                return subprocess.CompletedProcess(command, 0, thread_json, "")
            if command[:2] == ["gh", "pr"] and command[2] == "view":
                return subprocess.CompletedProcess(
                    command, 0, view_json or self.view_json(), ""
                )
            if command[:3] == ["gh", "pr", "review"]:
                return subprocess.CompletedProcess(command, 0, "", "")
            return subprocess.CompletedProcess(command, 0, "", "")

        with mock.patch.dict(os.environ, environment, clear=True), mock.patch(
            "subprocess.run", side_effect=fake_run
        ):
            code = reconcile_review_approvals.main([])
        return code, commands

    def posted(self, commands: list[list[str]]) -> list[list[str]]:
        return [command for command in commands if command[:3] == ["gh", "pr", "review"]]

    def stored_record(self, city: str, token: str) -> dict:
        """Read a gate past the consumed filter that hides terminal records."""
        path = review_safety.control_dir(self.environment(city)) / "review-authorizations.json"
        return json.loads(path.read_text(encoding="utf-8"))[token]

    def test_approval_survives_session_retirement_and_posts_the_stored_draft(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            token = self.outstanding_gate(city)
            code, commands = self.run_reconcile(city, self.thread())

            self.assertEqual(code, 0)
            self.assertEqual(
                self.posted(commands),
                [["gh", "pr", "review", PR, "--comment", "--body", BODY]],
            )
            # The gate is spent, so no later run can post it again.
            with self.assertRaises(review_safety.SafetyError):
                review_safety.gate_record(token, env=self.environment(city))

    def test_reconciling_twice_never_posts_a_duplicate_review(self) -> None:
        """Retirement can repeat, so reconciliation must be re-entrant."""
        with tempfile.TemporaryDirectory() as city:
            self.outstanding_gate(city)
            first_code, first = self.run_reconcile(city, self.thread())
            second_code, second = self.run_reconcile(city, self.thread())

            self.assertEqual(first_code, 0)
            self.assertEqual(second_code, 0)
            self.assertEqual(len(self.posted(first)), 1)
            self.assertEqual(self.posted(second), [])

    def test_declined_reply_never_posts_and_closes_the_gate(self) -> None:
        """A human's decision is final, so the gate stops being reconciled."""
        with tempfile.TemporaryDirectory() as city:
            token = self.outstanding_gate(city)
            environment = self.environment(city)
            code, commands = self.run_reconcile(city, self.thread(body="looks wrong, revise"))

            self.assertEqual(code, 0)
            self.assertEqual(self.posted(commands), [])
            record = self.stored_record(city, token)
            self.assertTrue(record["consumed"])
            self.assertEqual(record["terminal_reason"], "declined")
            self.assertEqual(record["body"], BODY)
            # A terminal gate is invisible to every later sweep.
            with self.assertRaises(review_safety.SafetyError):
                review_safety.gate_record(token, env=environment)
            _code, later = self.run_reconcile(city, self.thread())
            self.assertEqual(
                [c for c in later if c[:3] == ["gc", "mail", "thread"]], []
            )

    def test_silence_leaves_the_gate_outstanding(self) -> None:
        """No reply is not a decision, so the draft still awaits the human."""
        with tempfile.TemporaryDirectory() as city:
            token = self.outstanding_gate(city)
            unanswered = json.dumps(
                {
                    "thread_id": "thread-1",
                    "messages": [
                        {
                            "id": "message-1",
                            "from": "reviewer-omp",
                            "to": "human",
                            "body": "GitHub review approval requested",
                            "read": True,
                        }
                    ],
                }
            )
            code, commands = self.run_reconcile(city, unanswered)

            self.assertEqual(code, 0)
            self.assertEqual(self.posted(commands), [])
            record = review_safety.gate_record(token, env=self.environment(city))
            self.assertFalse(record.get("consumed"))
            self.assertNotIn("terminal_reason", record)

    def test_reply_that_is_not_from_human_never_posts(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            self.outstanding_gate(city)
            code, commands = self.run_reconcile(city, self.thread(sender="reviewer-omp"))

            self.assertEqual(code, 0)
            self.assertEqual(self.posted(commands), [])

    def test_head_change_after_approval_never_posts_a_stale_draft(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            token = self.outstanding_gate(city)
            environment = self.environment(city)
            code, commands = self.run_reconcile(
                city, self.thread(), self.view_json(head="moved-head")
            )

            self.assertEqual(code, 0)
            self.assertEqual(self.posted(commands), [])
            # The draft is closed rather than posting against a new head, and it
            # never reviewed the new code, so no reply can revive it.
            record = self.stored_record(city, token)
            self.assertTrue(record["consumed"])
            self.assertEqual(record["terminal_reason"], "head-changed")
            self.assertEqual(record["head_oid"], HEAD)
            with self.assertRaises(review_safety.SafetyError):
                review_safety.gate_record(token, env=environment)

    def test_closed_or_merged_pr_closes_the_gate_without_posting(self) -> None:
        """A PR that is no longer open can never want this review."""
        for state in ("CLOSED", "MERGED"):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as city:
                token = self.outstanding_gate(city)
                environment = self.environment(city)
                # No reply at all: the PR's own state ends the wait.
                code, commands = self.run_reconcile(
                    city, self.thread(body="hmm"), self.view_json(state=state)
                )

                self.assertEqual(code, 0)
                self.assertEqual(self.posted(commands), [])
                record = self.stored_record(city, token)
                self.assertTrue(record["consumed"])
                self.assertEqual(record["terminal_reason"], f"pr-{state.lower()}")
                with self.assertRaises(review_safety.SafetyError):
                    review_safety.gate_record(token, env=environment)

    def test_emergency_stop_blocks_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            self.outstanding_gate(city)
            marker = review_safety.emergency_marker(self.environment(city))
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(json.dumps({"stopped": True}), encoding="utf-8")

            code, commands = self.run_reconcile(city, self.thread())

            self.assertNotEqual(code, 0)
            self.assertEqual(self.posted(commands), [])

    def test_gate_without_a_draft_is_skipped(self) -> None:
        """An authorization awaiting its first draft has nothing to reconcile."""
        with tempfile.TemporaryDirectory() as city:
            environment = self.environment(city)
            review_safety.reserve_dispatch_and_issue_authorization(
                PR,
                "repository:acme/widgets",
                post_mode="mail",
                head_oid=HEAD,
                now=100,
                env=environment,
            )
            code, commands = self.run_reconcile(city, self.thread())

            self.assertEqual(code, 0)
            self.assertEqual(self.posted(commands), [])
            self.assertEqual([c for c in commands if c[:3] == ["gc", "mail", "thread"]], [])


if __name__ == "__main__":
    unittest.main()

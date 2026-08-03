"""Controller recovery for reviews published before agent cleanup."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from typing import Any
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import reconcile_review_completions  # noqa: E402


PR = "https://github.com/acme/widgets/pull/7"
HEAD = "head-seven"
REVIEWER = "brett"
TOKEN = "authorization-token"


class ReviewCompletionReconcileTests(unittest.TestCase):
    def environment(self, city: str, state_dir: str) -> dict[str, str]:
        return {
            "GC_CITY": city,
            "PR_WATCH_STATE_DIR": state_dir,
        }

    def write_state(self, city: str, state_dir: str) -> None:
        control = Path(city) / ".gc/pr-watch-control"
        control.mkdir(parents=True)
        (control / "review-authorizations.json").write_text(
            json.dumps(
                {
                    TOKEN: {
                        "pr_url": PR,
                        "direct_reviewer": REVIEWER,
                        "head_oid": HEAD,
                        "consumed": True,
                        "terminal_reason": "",
                    }
                }
            ),
            encoding="utf-8",
        )
        Path(state_dir).mkdir(parents=True)
        (Path(state_dir) / "dispatches.jsonl").write_text(
            json.dumps(
                {
                    "event": "dispatched",
                    "pr_url": PR,
                    "head_oid": HEAD,
                    "direct_reviewer": REVIEWER,
                    "authorization_digest": hashlib.sha256(TOKEN.encode()).hexdigest(),
                    "workflow_id": "pw-root",
                    "state_dir": state_dir,
                    "notification_hook": "",
                }
            )
            + "\n",
            encoding="utf-8",
        )

    def run_reconcile(
        self, city: str, state_dir: str, review: dict[str, Any], notification_exit: int = 0
    ) -> list[list[str]]:
        commands: list[list[str]] = []

        def fake_run(command, *args, **kwargs):  # type: ignore[no-untyped-def]
            commands.append(list(command))
            if command[:3] == ["gh", "pr", "view"]:
                return subprocess.CompletedProcess(command, 0, json.dumps({"reviews": [review]}), "")
            if command[:3] == ["gc", "bd", "list"]:
                return subprocess.CompletedProcess(
                    command,
                    0,
                    json.dumps(
                        [
                            {
                                "id": "pw-review",
                                "status": "open",
                                "metadata": {"gc.step_ref": "pr-review.review"},
                            }
                        ]
                    ),
                    "",
                )
            if command[0].endswith("notify.sh"):
                return subprocess.CompletedProcess(command, notification_exit, "", "")
            return subprocess.CompletedProcess(command, 0, "", "")

        with mock.patch.dict(os.environ, self.environment(city, state_dir), clear=True), mock.patch(
            "subprocess.run", side_effect=fake_run
        ):
            self.assertEqual(reconcile_review_completions.main([]), 0)
        return commands

    def test_matching_bound_review_notifies_and_closes_only_review_step(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            state_dir = str(Path(city) / "review-state")
            self.write_state(city, state_dir)
            commands = self.run_reconcile(
                city,
                state_dir,
                {"author": {"login": REVIEWER.upper()}, "state": "APPROVED", "commit": {"oid": HEAD}},
            )

            self.assertIn(
                [
                    str(Path(city) / "scripts" / "notify.sh"),
                    "--event",
                    "reviewed",
                    "--pr",
                    PR,
                    "--head-oid",
                    HEAD,
                    "--state-dir",
                    state_dir,
                ],
                commands,
                commands,
            )
            self.assertIn(
                ["gc", "bd", "update", "pw-review", "--set-metadata", "gc.work_outcome=shipped"],
                commands,
            )
            self.assertIn(["gc", "bd", "close", "pw-review", "--reason", "Review published"], commands)
            self.assertIn(
                ["gc", "bd", "list", "--all", "--metadata-field", "gc.root_bead_id=pw-root", "--json"],
                commands,
            )
            self.assertNotIn(["gc", "bd", "close", "pw-root", "--reason", "Review published"], commands)

    def test_wrong_head_never_notifies_or_closes(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            state_dir = str(Path(city) / "review-state")
            self.write_state(city, state_dir)
            commands = self.run_reconcile(
                city,
                state_dir,
                {"author": {"login": REVIEWER}, "state": "APPROVED", "commit": {"oid": "newer-head"}},
            )

            self.assertFalse(any(command[:3] == ["gc", "bd", "close"] for command in commands))
            self.assertFalse(any(command[0].endswith("notify.sh") for command in commands))

    def test_unconfirmed_reviewed_event_never_closes_after_notification_failure(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            state_dir = str(Path(city) / "review-state")
            self.write_state(city, state_dir)
            (Path(state_dir) / "events.jsonl").write_text(
                json.dumps({"event": "reviewed", "pr_url": PR, "head_oid": HEAD}) + "\n",
                encoding="utf-8",
            )
            commands = self.run_reconcile(
                city,
                state_dir,
                {"author": {"login": REVIEWER}, "state": "APPROVED", "commit": {"oid": HEAD}},
                notification_exit=9,
            )

            self.assertTrue(any(command[0].endswith("notify.sh") for command in commands))
            self.assertFalse(any(command[:3] == ["gc", "bd", "close"] for command in commands))


if __name__ == "__main__":
    unittest.main()

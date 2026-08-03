"""The dashboard must link a reviewer session to the `review` node.

Run detail resolves a step's session from the durable ``gc.session_id`` stamp.
Gas City only stamps that during `gc hook claim`, which a formula-run review
step never performs, so `pw-uwv` carried just the ambiguous alias
``gc.session_name = reviewer-omp``. The resolver indexes ACTIVE sessions only,
so once every reviewer session retires the alias resolves to nothing and the
node reports ``session_unresolved`` with ``sessionLinkCount: 0``.

Stamping the durable session bead ID from inside the session fixes this: the
resolver links a stamped ID independently of the active-session index, so the
link survives retirement.
"""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import review_safety  # noqa: E402


SESSION = "pw-wisp-eq44"
BEAD = "pw-arc"


class SessionLinkageTests(unittest.TestCase):
    def stamp(self, env: dict[str, str]) -> list[list[str]]:
        commands: list[list[str]] = []

        def fake_run(command, *args, **kwargs):  # type: ignore[no-untyped-def]
            commands.append(list(command))
            return subprocess.CompletedProcess(command, 0, "", "")

        with mock.patch.dict(os.environ, env, clear=True), mock.patch(
            "subprocess.run", side_effect=fake_run
        ):
            review_safety.stamp_session_link()
        return commands

    def test_stamp_writes_the_durable_session_id_and_name(self) -> None:
        commands = self.stamp({"GC_SESSION_ID": SESSION, "GC_SESSION_NAME": "reviewer-omp", "GC_BEAD_ID": BEAD})

        self.assertEqual(len(commands), 1)
        command = commands[0]
        self.assertEqual(command[:4], ["gc", "bd", "update", BEAD])
        self.assertIn(f"gc.session_id={SESSION}", command)
        self.assertIn("gc.session_name=reviewer-omp", command)

    def test_stamp_is_skipped_without_session_identity(self) -> None:
        """Outside a session there is nothing durable to stamp."""
        self.assertEqual(self.stamp({"GC_BEAD_ID": BEAD}), [])

    def test_stamp_is_skipped_without_a_bead(self) -> None:
        self.assertEqual(self.stamp({"GC_SESSION_ID": SESSION}), [])

    def test_stamp_never_fails_the_review_when_the_update_fails(self) -> None:
        """Dashboard linkage is evidence, never a publication gate."""

        def failing(command, *args, **kwargs):  # type: ignore[no-untyped-def]
            return subprocess.CompletedProcess(command, 1, "", "no such bead")

        env = {"GC_SESSION_ID": SESSION, "GC_BEAD_ID": BEAD}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch(
            "subprocess.run", side_effect=failing
        ):
            review_safety.stamp_session_link()  # must not raise

    def test_approval_request_stamps_the_session_link(self) -> None:
        """The stamp lands while the session is alive, before it can retire."""
        import request_review_approval

        with mock.patch.object(request_review_approval, "stamp_session_link") as stamp:
            with self.assertRaises(review_safety.SafetyError):
                # A blank head fails after the stamp, proving the stamp is first.
                request_review_approval.send_request("", "", "--comment", "b", token="t")
        stamp.assert_called_once_with()

    def test_publication_stamps_the_session_link_in_auto_mode(self) -> None:
        """Auto-mode reviews never request approval, so publish must stamp too."""
        import publish_review

        with mock.patch.object(publish_review, "stamp_session_link") as stamp:
            # Missing --pr fails after the stamp; no authorization is consumed.
            self.assertEqual(publish_review.main(["--authorization", "t", "--"]), 77)
        stamp.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()

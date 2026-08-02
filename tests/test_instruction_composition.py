from __future__ import annotations

import contextlib
import io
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

import dispatch_babysit  # noqa: E402
import dispatch_review  # noqa: E402
import instruction_policy  # noqa: E402
import watch_owned_prs  # noqa: E402
import watch_review_requests  # noqa: E402


class InstructionCompositionTests(unittest.TestCase):
    def test_shared_voice_is_appended_to_task_instructions(self) -> None:
        voice = (ROOT / "instructions" / "voice.md").read_text(encoding="utf-8").strip()

        self.assertEqual(
            instruction_policy.compose_instructions(
                "Task-specific rule.\n", instruction_policy.DEFAULT_VOICE_INSTRUCTIONS_FILE
            ),
            f"Task-specific rule.\n\n{voice}",
        )

    def test_review_dispatch_composes_its_selected_instructions(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            dispatch_review, "compose_instructions", return_value="composed"
        ) as compose, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(dispatch_review.main([]), 2)

        compose.assert_called_once_with(
            dispatch_review.DEFAULT_INSTRUCTIONS,
            str(instruction_policy.DEFAULT_VOICE_INSTRUCTIONS_FILE),
        )

    def test_babysit_dispatch_sends_composed_instructions(self) -> None:
        result = subprocess.CompletedProcess([], 0, json.dumps({"ok": True, "success": True, "bead_id": "b1"}))
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
            os.environ, {"GC_CITY": directory}, clear=True
        ), mock.patch.object(dispatch_babysit, "compose_instructions", return_value="composed") as compose, mock.patch.object(
            dispatch_babysit.subprocess, "run", return_value=result
        ) as run:
            self.assertEqual(dispatch_babysit.main(["--pr", "https://github.com/acme/widgets/pull/1"]), 0)

        compose.assert_called_once_with(
            dispatch_babysit.DEFAULT_INSTRUCTIONS,
            str(instruction_policy.DEFAULT_VOICE_INSTRUCTIONS_FILE),
        )
        self.assertTrue(any("babysit_instructions=composed" in call.args[0] for call in run.call_args_list))

    def test_voice_file_is_configurable_for_both_watchers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            first = Path(directory) / "first.md"
            second = Path(directory) / "second.md"
            first.write_text("First voice.\n", encoding="utf-8")
            second.write_text("Second voice.\n", encoding="utf-8")
            environment = {
                "PR_WATCH_REPOSITORY": "acme/widgets",
                "PR_WATCH_VOICE_INSTRUCTIONS_FILE": str(first),
            }
            with mock.patch.dict(os.environ, environment, clear=True):
                review_config = dispatch_review.parse_args([])[0]
                review_watch_config = watch_review_requests.parse_args([])
                babysit_config = dispatch_babysit.parse_args([])[0]
                babysit_watch_config = watch_owned_prs.parse_args([])

            assert review_config is not None
            assert review_watch_config is not None
            assert babysit_config is not None
            self.assertEqual(review_config["voice_instructions_file"], str(first))
            self.assertEqual(babysit_config["voice_instructions_file"], str(first))
            self.assertEqual(review_watch_config["voice_instructions"], "First voice.")
            self.assertEqual(babysit_watch_config["voice_instructions"], "First voice.")

            with mock.patch.dict(os.environ, {"PR_WATCH_REPOSITORY": "acme/widgets"}, clear=True):
                review_override = watch_review_requests.parse_args(["--voice-instructions-file", str(second)])
                babysit_override = watch_owned_prs.parse_args(["--voice-instructions-file", str(second)])

            assert review_override is not None
            self.assertEqual(review_override["voice_instructions"], "Second voice.")
            self.assertEqual(babysit_override["voice_instructions"], "Second voice.")

    def test_invalid_voice_encoding_fails_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            invalid = Path(directory) / "voice.md"
            invalid.write_bytes(b"\xff")
            environment = {
                "PR_WATCH_REPOSITORY": "acme/widgets",
                "PR_WATCH_VOICE_INSTRUCTIONS_FILE": str(invalid),
            }
            with mock.patch.dict(os.environ, environment, clear=True), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(dispatch_review.main([]), 2)
                self.assertEqual(
                    dispatch_babysit.main(["--pr", "https://github.com/acme/widgets/pull/1"]),
                    2,
                )
                with self.assertRaises(SystemExit) as review_error:
                    watch_review_requests.parse_args([])
                with self.assertRaises(SystemExit) as babysit_error:
                    watch_owned_prs.parse_args([])

            self.assertEqual(review_error.exception.code, 2)
            self.assertEqual(babysit_error.exception.code, 2)


if __name__ == "__main__":
    unittest.main()

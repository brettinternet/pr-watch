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


class InstructionCompositionTests(unittest.TestCase):
    def test_shared_voice_is_appended_to_task_instructions(self) -> None:
        voice = (ROOT / "instructions" / "voice.md").read_text(encoding="utf-8").strip()

        self.assertEqual(instruction_policy.compose_instructions("Task-specific rule.\n"), f"Task-specific rule.\n\n{voice}")

    def test_review_dispatch_composes_its_selected_instructions(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            dispatch_review, "compose_instructions", return_value="composed"
        ) as compose, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(dispatch_review.main([]), 2)

        compose.assert_called_once_with(dispatch_review.DEFAULT_INSTRUCTIONS)

    def test_babysit_dispatch_sends_composed_instructions(self) -> None:
        result = subprocess.CompletedProcess([], 0, json.dumps({"ok": True, "success": True, "bead_id": "b1"}))
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
            os.environ, {"GC_CITY": directory}, clear=True
        ), mock.patch.object(dispatch_babysit, "compose_instructions", return_value="composed") as compose, mock.patch.object(
            dispatch_babysit.subprocess, "run", return_value=result
        ) as run:
            self.assertEqual(dispatch_babysit.main(["--pr", "https://github.com/acme/widgets/pull/1"]), 0)

        compose.assert_called_once_with(dispatch_babysit.DEFAULT_INSTRUCTIONS)
        self.assertTrue(any("babysit_instructions=composed" in call.args[0] for call in run.call_args_list))


if __name__ == "__main__":
    unittest.main()

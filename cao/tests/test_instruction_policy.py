from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import instruction_policy  # noqa: E402


class InstructionPolicyTests(unittest.TestCase):
    def test_task_instruction_file_precedes_inline_instructions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "instructions.md"
            path.write_text("Shared task instructions.\n", encoding="utf-8")

            self.assertEqual(
                instruction_policy.compose_task_instructions(
                    "Inline task instructions.", path, "Default task instructions."
                ),
                "Shared task instructions.\n\nInline task instructions.",
            )

    def test_inline_voice_instructions_follow_and_override_shared_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "voice.md"
            path.write_text("Shared voice instructions.\n", encoding="utf-8")

            self.assertEqual(
                instruction_policy.compose_voice_instructions(path, "Inline voice instructions."),
                "Shared voice instructions.\n\n"
                "Additional voice instructions (take precedence over shared voice instructions):\n"
                "Inline voice instructions.",
            )


if __name__ == "__main__":
    unittest.main()

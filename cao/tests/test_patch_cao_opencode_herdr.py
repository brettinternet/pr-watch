from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Callable, cast

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import patch_cao_opencode_herdr as patcher  # noqa: E402


ORIGINAL_SOURCE = '''class Backend:
    def __init__(self, command):
        self.command = command

    def _pane_is_bracketed_paste_incompatible(self, session_name, window_name):
        return self.command in {"bash", "zsh"}

    def get_pane_current_command(self, session_name, window_name):
        return self.command

    def send_keys(self, session_name, window_name, keys, force_bracketed_paste=False):
        if force_bracketed_paste and not self._pane_is_bracketed_paste_incompatible(
            session_name, window_name
        ):
            text = "\\x1b[200~" + keys + "\\x1b[201~"
        else:
            text = keys
        return text
'''


class PatchCaoOpenCodeHerdrTests(unittest.TestCase):
    def _target(self, source: str = ORIGINAL_SOURCE) -> tuple[tempfile.TemporaryDirectory[str], Path]:
        temporary = tempfile.TemporaryDirectory()
        target = Path(temporary.name) / "herdr_backend.py"
        target.write_text(source, encoding="utf-8")
        return temporary, target

    def test_patches_the_exact_241_condition(self) -> None:
        temporary, target = self._target()
        self.addCleanup(temporary.cleanup)

        self.assertTrue(patcher.patch_herdr_backend(target))
        patched = target.read_text(encoding="utf-8")
        self.assertEqual(
            patched,
            ORIGINAL_SOURCE.replace(patcher.EXPECTED_CONDITION, patcher.PATCHED_CONDITION),
        )
        self.assertIn('get_pane_current_command(session_name, window_name) != "opencode"', patched)

    def test_second_run_is_idempotent(self) -> None:
        temporary, target = self._target()
        self.addCleanup(temporary.cleanup)

        self.assertTrue(patcher.patch_herdr_backend(target))
        first_result = target.read_bytes()
        self.assertFalse(patcher.patch_herdr_backend(target))
        self.assertEqual(target.read_bytes(), first_result)

    def test_generated_condition_keeps_other_tuis_bracketed(self) -> None:
        temporary, target = self._target()
        self.addCleanup(temporary.cleanup)
        patcher.patch_herdr_backend(target)

        namespace: dict[str, object] = {}
        exec(compile(target.read_text(encoding="utf-8"), str(target), "exec"), namespace)
        backend_type = cast(Callable[[str], Any], namespace["Backend"])
        opencode_text = backend_type("opencode").send_keys("session", "window", "review", True)
        claude_text = backend_type("claude").send_keys("session", "window", "review", True)

        self.assertEqual(opencode_text, "review")
        self.assertEqual(claude_text, "\x1b[200~review\x1b[201~")

    def test_rejects_unexpected_source_without_writing(self) -> None:
        unexpected = ORIGINAL_SOURCE.replace(
            "force_bracketed_paste and not", "force_bracketed_paste or not"
        )
        temporary, target = self._target(unexpected)
        self.addCleanup(temporary.cleanup)
        before = target.read_bytes()

        with self.assertRaises(patcher.PatchError):
            patcher.patch_herdr_backend(target)
        self.assertEqual(target.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Callable, cast

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import patch_cao_opencode_herdr as patcher  # noqa: E402


ORIGINAL_SOURCE = '''from typing import Optional, cast

class Backend:
    def __init__(self, foreground_processes):
        self.foreground_processes = foreground_processes

    def _pane_is_bracketed_paste_incompatible(self, session_name, window_name):
        command = self.get_pane_current_command(session_name, window_name)
        return command is not None and command in {"bash", "zsh"}

    def get_pane_current_command(self, session_name, window_name):
        info = {"foreground_processes": self.foreground_processes}
        try:
            processes = info.get("foreground_processes")
            if not processes:
                return None
            return cast(Optional[str], processes[0].get("name"))
        except (AttributeError, IndexError, TypeError):
            return None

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

    def _v1_source(self) -> str:
        return ORIGINAL_SOURCE.replace(patcher.EXPECTED_CONDITION, patcher.PATCHED_CONDITION)

    def _v2_source(self) -> str:
        return self._v1_source().replace(patcher.EXPECTED_RESOLVER, patcher.PATCHED_RESOLVER)

    def _backend_type(self, target: Path) -> Callable[[list[dict[str, str]]], Any]:
        namespace: dict[str, object] = {}
        exec(compile(target.read_text(encoding="utf-8"), str(target), "exec"), namespace)
        return cast(Callable[[list[dict[str, str]]], Any], namespace["Backend"])

    def test_patches_canonical_241_source_to_v2(self) -> None:
        temporary, target = self._target()
        self.addCleanup(temporary.cleanup)

        self.assertTrue(patcher.patch_herdr_backend(target))
        self.assertEqual(target.read_text(encoding="utf-8"), self._v2_source())

    def test_upgrades_v1_source_to_v2(self) -> None:
        temporary, target = self._target(self._v1_source())
        self.addCleanup(temporary.cleanup)

        self.assertTrue(patcher.patch_herdr_backend(target))
        self.assertEqual(target.read_text(encoding="utf-8"), self._v2_source())

    def test_v2_is_idempotent(self) -> None:
        temporary, target = self._target()
        self.addCleanup(temporary.cleanup)

        self.assertTrue(patcher.patch_herdr_backend(target))
        first_result = target.read_bytes()
        self.assertFalse(patcher.patch_herdr_backend(target))
        self.assertEqual(target.read_bytes(), first_result)

    def test_process_group_selects_opencode_for_raw_delivery(self) -> None:
        temporary, target = self._target()
        self.addCleanup(temporary.cleanup)
        patcher.patch_herdr_backend(target)

        backend_type = self._backend_type(target)
        process_group = [
            {"name": "chrome-devtools-mcp"},
            {"name": "python3.14"},
            {"name": "opencode"},
        ]
        text = backend_type(process_group).send_keys("session", "window", "review", True)

        self.assertEqual(text, "review")

    def test_non_opencode_process_stays_bracketed(self) -> None:
        temporary, target = self._target()
        self.addCleanup(temporary.cleanup)
        patcher.patch_herdr_backend(target)

        backend_type = self._backend_type(target)
        text = backend_type([{"name": "claude"}]).send_keys(
            "session", "window", "review", True
        )

        self.assertEqual(text, "\x1b[200~review\x1b[201~")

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

    def test_rejects_mixed_source_without_writing(self) -> None:
        mixed = self._v2_source().replace(patcher.PATCHED_CONDITION, patcher.EXPECTED_CONDITION)
        temporary, target = self._target(mixed)
        self.addCleanup(temporary.cleanup)
        before = target.read_bytes()

        with self.assertRaises(patcher.PatchError):
            patcher.patch_herdr_backend(target)
        self.assertEqual(target.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import asyncio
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
        self.calls = []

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

    def _resolve_pane_id_from_window(self, session_name, window_name):
        self.calls.append(("resolve", session_name, window_name))
        return "pane-17"

    def _run_herdr(self, args):
        self.calls.append(("run", args))

    def send_keys(
        self,
        session_name,
        window_name,
        keys,
        enter_count=1,
        force_bracketed_paste=False,
        submit_delay=0.3,
    ):
        pane_id = self._resolve_pane_id_from_window(session_name, window_name)

        # Wrap in bracketed paste sequences when requested -- UNLESS the pane's
        if force_bracketed_paste and not self._pane_is_bracketed_paste_incompatible(
            session_name, window_name
        ):
            text = "\\x1b[200~" + keys + "\\x1b[201~"
        else:
            text = keys
        self._run_herdr(["pane", "send-text", pane_id, text])
        self.calls.append(("sleep", 2.0 if force_bracketed_paste else submit_delay))
        for _ in range(enter_count):
            self._run_herdr(["pane", "send-keys", pane_id, "Enter"])
'''


ORIGINAL_OPENCODE_SOURCE = '''import logging
import re
import shlex

class OpenCodeCliProvider:
    def __init__(self):
        self.terminal_id = "terminal-17"
        self.session_name = "session"
        self.window_name = "window"
        self._initialized = False

    async def initialize(self):
        if not await wait_until_status(
            self.terminal_id,
            {TerminalStatus.IDLE, TerminalStatus.COMPLETED},
            timeout=120.0,
        ):
            raise TimeoutError("OpenCode CLI initialization timed out after 120 seconds")

        self._initialized = True
        return True
'''


class PatchCaoOpenCodeHerdrTests(unittest.TestCase):
    def _target(self, source: str = ORIGINAL_SOURCE) -> tuple[tempfile.TemporaryDirectory[str], Path]:
        temporary = tempfile.TemporaryDirectory()
        target = Path(temporary.name) / "herdr_backend.py"
        target.write_text(source, encoding="utf-8")
        return temporary, target

    def _targets(
        self,
        herdr_source: str = ORIGINAL_SOURCE,
        opencode_source: str = ORIGINAL_OPENCODE_SOURCE,
    ) -> tuple[tempfile.TemporaryDirectory[str], Path, Path]:
        temporary = tempfile.TemporaryDirectory()
        root = Path(temporary.name)
        herdr_target = root / "herdr_backend.py"
        opencode_target = root / "opencode_cli.py"
        herdr_target.write_text(herdr_source, encoding="utf-8")
        opencode_target.write_text(opencode_source, encoding="utf-8")
        return temporary, herdr_target, opencode_target

    def _v1_source(self) -> str:
        return ORIGINAL_SOURCE.replace(patcher.EXPECTED_CONDITION, patcher.PATCHED_CONDITION)

    def _v2_source(self) -> str:
        return self._v1_source().replace(patcher.EXPECTED_RESOLVER, patcher.PATCHED_RESOLVER)

    def _v3_source(self) -> str:
        return self._v2_source().replace(
            patcher.EXPECTED_SEND_KEYS_ANCHOR, patcher.PATCHED_SEND_KEYS_ANCHOR
        )

    def _v4_source(self) -> str:
        return ORIGINAL_OPENCODE_SOURCE.replace(
            patcher.EXPECTED_OPENCODE_IMPORTS, patcher.PATCHED_OPENCODE_IMPORTS
        ).replace(patcher.EXPECTED_OPENCODE_INITIALIZE, patcher.PATCHED_OPENCODE_INITIALIZE)

    def _backend_type(self, target: Path) -> Callable[[list[dict[str, str]]], Any]:
        namespace: dict[str, object] = {}
        exec(compile(target.read_text(encoding="utf-8"), str(target), "exec"), namespace)
        return cast(Callable[[list[dict[str, str]]], Any], namespace["Backend"])

    def _provider_namespace(self, target: Path, backend: Any) -> dict[str, object]:
        class TerminalStatus:
            IDLE = object()
            COMPLETED = object()

        async def wait_until_status(*args: object, **kwargs: object) -> bool:
            return True

        namespace: dict[str, object] = {
            "TerminalStatus": TerminalStatus,
            "get_backend": lambda: backend,
            "wait_until_status": wait_until_status,
        }
        exec(compile(target.read_text(encoding="utf-8"), str(target), "exec"), namespace)
        return namespace

    def test_patches_canonical_pair_to_v4(self) -> None:
        temporary, herdr_target, opencode_target = self._targets()
        self.addCleanup(temporary.cleanup)

        self.assertTrue(patcher.patch_runtime(herdr_target, opencode_target))
        self.assertEqual(herdr_target.read_text(encoding="utf-8"), self._v3_source())
        self.assertEqual(opencode_target.read_text(encoding="utf-8"), self._v4_source())

    def test_upgrades_v1_pair_to_v4(self) -> None:
        temporary, herdr_target, opencode_target = self._targets(self._v1_source())
        self.addCleanup(temporary.cleanup)

        self.assertTrue(patcher.patch_runtime(herdr_target, opencode_target))
        self.assertEqual(herdr_target.read_text(encoding="utf-8"), self._v3_source())
        self.assertEqual(opencode_target.read_text(encoding="utf-8"), self._v4_source())

    def test_upgrades_v2_pair_to_v4(self) -> None:
        temporary, herdr_target, opencode_target = self._targets(self._v2_source())
        self.addCleanup(temporary.cleanup)

        self.assertTrue(patcher.patch_runtime(herdr_target, opencode_target))
        self.assertEqual(herdr_target.read_text(encoding="utf-8"), self._v3_source())
        self.assertEqual(opencode_target.read_text(encoding="utf-8"), self._v4_source())

    def test_upgrades_v3_pair_to_v4(self) -> None:
        temporary, herdr_target, opencode_target = self._targets(self._v3_source())
        self.addCleanup(temporary.cleanup)
        before_herdr = herdr_target.read_bytes()

        self.assertTrue(patcher.patch_runtime(herdr_target, opencode_target))
        self.assertEqual(herdr_target.read_bytes(), before_herdr)
        self.assertEqual(opencode_target.read_text(encoding="utf-8"), self._v4_source())

    def test_v4_is_idempotent(self) -> None:
        temporary, herdr_target, opencode_target = self._targets(
            self._v3_source(), self._v4_source()
        )
        self.addCleanup(temporary.cleanup)
        before_herdr = herdr_target.read_bytes()
        before_opencode = opencode_target.read_bytes()

        self.assertFalse(patcher.patch_runtime(herdr_target, opencode_target))
        self.assertEqual(herdr_target.read_bytes(), before_herdr)
        self.assertEqual(opencode_target.read_bytes(), before_opencode)

    def test_low_level_herdr_helper_still_upgrades_to_v3(self) -> None:
        temporary, target = self._target()
        self.addCleanup(temporary.cleanup)

        self.assertTrue(patcher.patch_herdr_backend(target))
        self.assertEqual(target.read_text(encoding="utf-8"), self._v3_source())

    def test_readiness_loop_is_post_idle_and_pre_initialized(self) -> None:
        patched = self._v4_source()
        idle_guard = patched.index("OpenCode CLI initialization timed out after 120 seconds")
        readiness = patched.index("readiness_deadline = asyncio.get_running_loop().time() + 5.0")
        initialized = patched.index("self._initialized = True")

        self.assertLess(idle_guard, readiness)
        self.assertLess(readiness, initialized)
        self.assertIn("get_backend().get_pane_current_command(", patched)
        self.assertIn(') != "opencode":', patched)
        self.assertIn("await asyncio.sleep(0.1)", patched)
        self.assertIn("timed out after 5 seconds", patched)

    def test_readiness_loop_waits_until_herdr_reports_opencode(self) -> None:
        temporary, _, opencode_target = self._targets(self._v3_source())
        self.addCleanup(temporary.cleanup)
        opencode_target.write_text(self._v4_source(), encoding="utf-8")

        class Backend:
            def __init__(self) -> None:
                self.commands = iter(["shell", "opencode"])
                self.calls = 0

            def get_pane_current_command(self, session_name: str, window_name: str) -> str:
                self.calls += 1
                return next(self.commands)

        backend = Backend()
        namespace = self._provider_namespace(opencode_target, backend)
        provider_type = cast(type[Any], namespace["OpenCodeCliProvider"])
        provider = provider_type()

        self.assertTrue(asyncio.run(provider.initialize()))
        self.assertTrue(provider._initialized)
        self.assertEqual(backend.calls, 2)

    def test_readiness_loop_raises_bounded_timeout_before_initialized(self) -> None:
        temporary, _, opencode_target = self._targets(self._v3_source())
        self.addCleanup(temporary.cleanup)
        opencode_target.write_text(self._v4_source(), encoding="utf-8")

        class Backend:
            def get_pane_current_command(self, session_name: str, window_name: str) -> str:
                return "shell"

        class Clock:
            def __init__(self) -> None:
                self.values = iter([0.0, 5.0])

            def time(self) -> float:
                return next(self.values)

        clock = Clock()

        class FakeAsyncio:
            @staticmethod
            def get_running_loop() -> Clock:
                return clock

            @staticmethod
            async def sleep(delay: float) -> None:
                raise AssertionError("deadline should fire before another sleep")

        namespace = self._provider_namespace(opencode_target, Backend())
        namespace["asyncio"] = FakeAsyncio
        provider_type = cast(type[Any], namespace["OpenCodeCliProvider"])
        provider = provider_type()

        with self.assertRaisesRegex(TimeoutError, "5 seconds"):
            asyncio.run(provider.initialize())
        self.assertFalse(provider._initialized)

    def test_sidecar_ordering_selects_opencode(self) -> None:
        temporary, target = self._target(self._v3_source())
        self.addCleanup(temporary.cleanup)

        backend_type = self._backend_type(target)
        process_group = [
            {"name": "chrome-devtools-mcp"},
            {"name": "python3.14"},
            {"name": "opencode"},
        ]
        backend = backend_type(process_group)

        self.assertEqual(backend.get_pane_current_command("session", "window"), "opencode")

    def test_opencode_uses_atomic_pane_run_before_legacy_delivery(self) -> None:
        temporary, target = self._target(self._v3_source())
        self.addCleanup(temporary.cleanup)

        backend_type = self._backend_type(target)
        backend = backend_type([{"name": "sidecar"}, {"name": "opencode"}])

        backend.send_keys(
            "session",
            "window",
            "review",
            enter_count=2,
            force_bracketed_paste=True,
        )

        self.assertEqual(
            backend.calls,
            [
                ("resolve", "session", "window"),
                ("run", ["pane", "run", "pane-17", "review"]),
            ],
        )

    def test_non_opencode_process_stays_bracketed(self) -> None:
        temporary, target = self._target(self._v3_source())
        self.addCleanup(temporary.cleanup)

        backend_type = self._backend_type(target)
        backend = backend_type([{"name": "claude"}])
        backend.send_keys(
            "session",
            "window",
            "review",
            enter_count=2,
            force_bracketed_paste=True,
        )

        self.assertEqual(
            backend.calls,
            [
                ("resolve", "session", "window"),
                (
                    "run",
                    ["pane", "send-text", "pane-17", "\x1b[200~review\x1b[201~"],
                ),
                ("sleep", 2.0),
                ("run", ["pane", "send-keys", "pane-17", "Enter"]),
                ("run", ["pane", "send-keys", "pane-17", "Enter"]),
            ],
        )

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
        mixed = self._v3_source().replace(patcher.PATCHED_CONDITION, patcher.EXPECTED_CONDITION)
        temporary, target = self._target(mixed)
        self.addCleanup(temporary.cleanup)
        before = target.read_bytes()

        with self.assertRaises(patcher.PatchError):
            patcher.patch_herdr_backend(target)
        self.assertEqual(target.read_bytes(), before)

    def test_rejects_unknown_companion_without_writing_either_source(self) -> None:
        unknown = ORIGINAL_OPENCODE_SOURCE.replace("import shlex", "import unknown_shlex")
        temporary, herdr_target, opencode_target = self._targets(self._v3_source(), unknown)
        self.addCleanup(temporary.cleanup)
        before_herdr = herdr_target.read_bytes()
        before_opencode = opencode_target.read_bytes()

        with self.assertRaises(patcher.PatchError):
            patcher.patch_runtime(herdr_target, opencode_target)
        self.assertEqual(herdr_target.read_bytes(), before_herdr)
        self.assertEqual(opencode_target.read_bytes(), before_opencode)

    def test_rejects_mixed_runtime_versions_without_writing_either_source(self) -> None:
        temporary, herdr_target, opencode_target = self._targets(
            self._v2_source(), self._v4_source()
        )
        self.addCleanup(temporary.cleanup)
        before_herdr = herdr_target.read_bytes()
        before_opencode = opencode_target.read_bytes()

        with self.assertRaises(patcher.PatchError):
            patcher.patch_runtime(herdr_target, opencode_target)
        self.assertEqual(herdr_target.read_bytes(), before_herdr)
        self.assertEqual(opencode_target.read_bytes(), before_opencode)


if __name__ == "__main__":
    unittest.main()

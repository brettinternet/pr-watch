from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Callable, Protocol, cast

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import patch_cao_opencode_herdr as patcher  # noqa: E402


ORIGINAL_HERDR_SOURCE = '''from typing import Optional, cast

class Backend:
    def __init__(self, foreground_processes):
        self.foreground_processes = foreground_processes
        self.calls = []
        self.process_queries = 0

    def _pane_is_bracketed_paste_incompatible(self, session_name, window_name):
        command = self.get_pane_current_command(session_name, window_name)
        return command is not None and command in {"bash", "zsh"}

    def get_pane_current_command(self, session_name, window_name):
        self.process_queries += 1
        result = {
            "result": {"process_info": {"foreground_processes": self.foreground_processes}}
        }
        data = result["result"]
        try:
            info = data.get("pane", data) if isinstance(data, dict) else data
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


ORIGINAL_TERMINAL_SOURCE = '''class Backend:
    def __init__(self, event_inbox):
        self.event_inbox = event_inbox
        self.calls = []

    def supports_event_inbox(self):
        return self.event_inbox

    def send_keys(self, *args, **kwargs):
        self.calls.append((args, kwargs))


backend = Backend(True)


def get_backend():
    return backend


class OpenCodeCliProvider:
    paste_submit_delay = 1.0


class OtherProvider:
    paste_submit_delay = 0.3


def send_input(provider):
    enter_count = 1
    get_backend().send_keys(
        "session",
        "window",
        "review",
            enter_count=enter_count,
            force_bracketed_paste=True,
            submit_delay=provider.paste_submit_delay if provider else 0.3,
    )
'''

ORIGINAL_OPENCODE_SOURCE = '''import logging
import re
import shlex



class TerminalStatus:
    IDLE = "idle"
    COMPLETED = "completed"


class Backend:
    def __init__(self):
        self.foreground_processes = []
        self.history = []
        self.process_queries = 0
        self.history_queries = 0
        self.calls = []

    def get_pane_current_command(self, session_name, window_name):
        self.process_queries += 1
        if self.foreground_processes:
            return self.foreground_processes.pop(0)
        return None

    def get_history(self, session_name, window_name, tail_lines, strip_escapes):
        self.history_queries += 1
        if self.history:
            return self.history.pop(0)
        return "Ask anything..."

    def send_keys(self, *args):
        self.calls.append(args)

backend = Backend()


def get_backend():
    return backend


async def wait_for_shell(terminal_id, timeout):
    return True


async def wait_until_status(terminal_id, statuses, timeout):
    return True


class OpenCodeCliProvider:
    def __init__(self, terminal_id="terminal", session_name="session", window_name="window"):
        self.terminal_id = terminal_id
        self.session_name = session_name
        self.window_name = window_name
        self._initialized = False

    async def initialize(self) -> bool:
        init_timeout = 30.0
        if not await wait_for_shell(self.terminal_id, timeout=init_timeout):
            raise TimeoutError(f"Shell initialization timed out after {init_timeout}s")

        get_backend().send_keys(self.session_name, self.window_name, "opencode")

        if not await wait_until_status(
            self.terminal_id,
            {TerminalStatus.IDLE, TerminalStatus.COMPLETED},
            timeout=120.0,
        ):
            raise TimeoutError("OpenCode CLI initialization timed out after 120 seconds")

        self._initialized = True
        return True
'''



class _TerminalBackend(Protocol):
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]]
    event_inbox: bool
    def supports_event_inbox(self) -> bool: ...

class PatchCaoOpenCodeHerdrTests(unittest.TestCase):
    def _target(
        self,
        herdr_source: str = ORIGINAL_HERDR_SOURCE,
        terminal_source: str = ORIGINAL_TERMINAL_SOURCE,
        opencode_source: str = ORIGINAL_OPENCODE_SOURCE,
    ) -> tuple[tempfile.TemporaryDirectory[str], Path, Path, Path]:
        temporary = tempfile.TemporaryDirectory()
        root = Path(temporary.name)
        herdr_target = root / "herdr_backend.py"
        terminal_target = root / "terminal_service.py"
        opencode_target = root / "opencode_cli.py"
        herdr_target.write_text(herdr_source, encoding="utf-8")
        terminal_target.write_text(terminal_source, encoding="utf-8")
        opencode_target.write_text(opencode_source, encoding="utf-8")
        return temporary, herdr_target, terminal_target, opencode_target

    def _v1_source(self) -> str:
        return ORIGINAL_HERDR_SOURCE.replace(
            patcher.EXPECTED_CONDITION, patcher.PATCHED_CONDITION
        )

    def _v2_source(self) -> str:
        return self._v1_source().replace(patcher.EXPECTED_RESOLVER, patcher.PATCHED_RESOLVER)

    def _v3_source(self) -> str:
        return self._v2_source().replace(
            patcher.EXPECTED_SEND_KEYS_ANCHOR, patcher.PATCHED_SEND_KEYS_ANCHOR
        )

    def _v5_source(self) -> str:
        return self._v3_source().replace(
            patcher.PATCHED_SEND_KEYS_ANCHOR, patcher.PATCHED_SEND_KEYS_ANCHOR_V5
        )

    def _v7_source(self) -> str:
        return self._v5_source().replace(
            patcher.EXPECTED_PROCESS_INFO, patcher.PATCHED_PROCESS_INFO
        )

    def _terminal_v5_source(self) -> str:
        return ORIGINAL_TERMINAL_SOURCE.replace(
            patcher.EXPECTED_TERMINAL_SEND_INPUT, patcher.PATCHED_TERMINAL_SEND_INPUT
        )

    def _opencode_v7_source(self) -> str:
        source = ORIGINAL_OPENCODE_SOURCE.replace(
            patcher.EXPECTED_OPENCODE_IMPORT, patcher.PATCHED_OPENCODE_IMPORT
        )
        return source.replace(
            patcher.EXPECTED_OPENCODE_INITIALIZE, patcher.PATCHED_OPENCODE_INITIALIZE_V7
        )

    def _opencode_v8_source(self) -> str:
        return self._opencode_v7_source().replace(
            patcher.PATCHED_OPENCODE_INITIALIZE_V7,
            patcher.PATCHED_OPENCODE_INITIALIZE_V8,
        )
    def _backend_type(self, target: Path) -> Callable[[list[dict[str, str]]], Any]:
        namespace: dict[str, object] = {}
        exec(compile(target.read_text(encoding="utf-8"), str(target), "exec"), namespace)
        return cast(Callable[[list[dict[str, str]]], Any], namespace["Backend"])

    def _terminal_namespace(self, target: Path) -> dict[str, object]:
        namespace: dict[str, object] = {}
        exec(compile(target.read_text(encoding="utf-8"), str(target), "exec"), namespace)
        return namespace

    def _opencode_namespace(self, target: Path) -> dict[str, object]:
        namespace: dict[str, object] = {}
        exec(compile(target.read_text(encoding="utf-8"), str(target), "exec"), namespace)
        return namespace

    def test_canonical_triple_patches_to_v7_v8(self) -> None:
        temporary, herdr_target, terminal_target, opencode_target = self._target()
        self.addCleanup(temporary.cleanup)

        self.assertEqual(
            patcher.patch_cao_sources(herdr_target, terminal_target, opencode_target),
            (True, True, True),
        )
        self.assertEqual(herdr_target.read_text(encoding="utf-8"), self._v7_source())
        self.assertEqual(
            terminal_target.read_text(encoding="utf-8"), self._terminal_v5_source()
        )
        self.assertEqual(opencode_target.read_text(encoding="utf-8"), self._opencode_v8_source())

    def test_v5_pair_with_canonical_provider_patches_to_v7_v8(self) -> None:
        temporary, herdr_target, terminal_target, opencode_target = self._target(
            self._v5_source(), self._terminal_v5_source()
        )
        self.addCleanup(temporary.cleanup)

        self.assertEqual(
            patcher.patch_cao_sources(herdr_target, terminal_target, opencode_target),
            (True, False, True),
        )
        self.assertEqual(herdr_target.read_text(encoding="utf-8"), self._v7_source())
        self.assertEqual(
            terminal_target.read_text(encoding="utf-8"), self._terminal_v5_source()
        )
        self.assertEqual(opencode_target.read_text(encoding="utf-8"), self._opencode_v8_source())

    def test_v7_triple_upgrades_to_v8(self) -> None:
        temporary, herdr_target, terminal_target, opencode_target = self._target(
            self._v7_source(), self._terminal_v5_source(), self._opencode_v7_source()
        )
        self.addCleanup(temporary.cleanup)

        self.assertEqual(
            patcher.patch_cao_sources(herdr_target, terminal_target, opencode_target),
            (False, False, True),
        )
        self.assertEqual(herdr_target.read_text(encoding="utf-8"), self._v7_source())
        self.assertEqual(
            terminal_target.read_text(encoding="utf-8"), self._terminal_v5_source()
        )
        self.assertEqual(opencode_target.read_text(encoding="utf-8"), self._opencode_v8_source())

    def test_historical_backend_forms_patch_with_canonical_pair(self) -> None:
        for source_factory in (self._v1_source, self._v2_source, self._v3_source):
            with self.subTest(source_factory=source_factory.__name__):
                temporary, herdr_target, terminal_target, opencode_target = self._target(
                    source_factory()
                )
                self.addCleanup(temporary.cleanup)

                self.assertEqual(
                    patcher.patch_cao_sources(herdr_target, terminal_target, opencode_target),
                    (True, True, True),
                )
                self.assertEqual(herdr_target.read_text(encoding="utf-8"), self._v7_source())
                self.assertEqual(
                    terminal_target.read_text(encoding="utf-8"), self._terminal_v5_source()
                )
                self.assertEqual(
                    opencode_target.read_text(encoding="utf-8"), self._opencode_v8_source()
                )

    def test_v8_triple_is_idempotent(self) -> None:
        temporary, herdr_target, terminal_target, opencode_target = self._target(
            self._v7_source(), self._terminal_v5_source(), self._opencode_v8_source()
        )
        self.addCleanup(temporary.cleanup)
        before = (
            herdr_target.read_bytes(),
            terminal_target.read_bytes(),
            opencode_target.read_bytes(),
        )

        self.assertEqual(
            patcher.patch_cao_sources(herdr_target, terminal_target, opencode_target),
            (False, False, False),
        )
        self.assertEqual(
            (
                herdr_target.read_bytes(),
                terminal_target.read_bytes(),
                opencode_target.read_bytes(),
            ),
            before,
        )

    def test_readiness_loop_is_between_idle_guard_and_initialized(self) -> None:
        source = self._opencode_v8_source()
        idle_end = source.index('raise TimeoutError("OpenCode CLI initialization timed out')
        readiness_start = source.index("loop = asyncio.get_running_loop()")
        initialized = source.index("self._initialized = True")

        self.assertLess(idle_end, readiness_start)
        self.assertLess(readiness_start, initialized)
        self.assertEqual(source.count("backend.get_pane_current_command("), 1)
        self.assertIn('"Ask anything..." in backend.get_history(', source)
        self.assertIn("tail_lines=40, strip_escapes=True", source)
        self.assertIn("deadline = loop.time() + 15.0", source)
        self.assertIn("await asyncio.sleep(0.1)", source)
        self.assertIn("within 15 seconds", source)

    def test_initialize_waits_for_foreground_opencode_and_rendered_prompt(self) -> None:
        temporary, _, _, opencode_target = self._target(
            self._v5_source(), self._terminal_v5_source(), self._opencode_v8_source()
        )
        self.addCleanup(temporary.cleanup)
        namespace = self._opencode_namespace(opencode_target)
        backend = cast(Any, namespace["backend"])
        backend.foreground_processes = ["sidecar", "opencode"]
        provider_type = cast(Callable[[], Any], namespace["OpenCodeCliProvider"])

        provider = provider_type()
        self.assertTrue(asyncio.run(provider.initialize()))
        self.assertEqual(backend.process_queries, 2)
        self.assertEqual(backend.history_queries, 1)
        self.assertTrue(provider._initialized)

    def test_initialize_waits_for_rendered_input_prompt(self) -> None:
        temporary, _, _, opencode_target = self._target(
            self._v5_source(), self._terminal_v5_source(), self._opencode_v8_source()
        )
        self.addCleanup(temporary.cleanup)
        namespace = self._opencode_namespace(opencode_target)
        backend = cast(Any, namespace["backend"])
        backend.foreground_processes = ["opencode", "opencode"]
        backend.history = ["OpenCode is starting", "Ask anything..."]
        provider_type = cast(Callable[[], Any], namespace["OpenCodeCliProvider"])

        self.assertTrue(asyncio.run(provider_type().initialize()))
        self.assertEqual(backend.process_queries, 2)
        self.assertEqual(backend.history_queries, 2)

    def test_initialize_times_out_before_rendered_input_prompt(self) -> None:
        temporary, _, _, opencode_target = self._target(
            self._v5_source(), self._terminal_v5_source(), self._opencode_v8_source()
        )
        self.addCleanup(temporary.cleanup)
        namespace = self._opencode_namespace(opencode_target)
        backend = cast(Any, namespace["backend"])
        backend.foreground_processes = ["opencode", "opencode"]
        backend.history = ["OpenCode is starting", "OpenCode is starting"]

        class FakeLoop:
            def __init__(self) -> None:
                self._times = iter((0.0, 0.0, 15.0))

            def time(self) -> float:
                return next(self._times)

        class FakeAsyncio:
            def __init__(self) -> None:
                self.loop = FakeLoop()

            def get_running_loop(self) -> FakeLoop:
                return self.loop

            async def sleep(self, delay: float) -> None:
                del delay

        namespace["asyncio"] = FakeAsyncio()
        provider_type = cast(Callable[[], Any], namespace["OpenCodeCliProvider"])

        with self.assertRaisesRegex(TimeoutError, "15 seconds"):
            asyncio.run(provider_type().initialize())

    def test_first_delivery_false_flag_uses_atomic_run_without_process_detection(self) -> None:
        temporary, herdr_target, _, _ = self._target(self._v7_source())
        self.addCleanup(temporary.cleanup)
        backend_type = self._backend_type(herdr_target)
        backend = backend_type([])

        backend.send_keys(
            "session",
            "window",
            "review",
            enter_count=2,
            force_bracketed_paste=False,
        )

        self.assertEqual(backend.process_queries, 0)
        self.assertEqual(
            backend.calls,
            [
                ("resolve", "session", "window"),
                ("run", ["pane", "run", "pane-17", "review"]),
            ],
        )

    def test_v7_resolver_unwraps_process_info_envelope(self) -> None:
        temporary, herdr_target, _, _ = self._target(self._v7_source())
        self.addCleanup(temporary.cleanup)
        backend_type = self._backend_type(herdr_target)
        backend = backend_type([{"name": "sidecar"}, {"name": "opencode"}])

        self.assertEqual(
            backend.get_pane_current_command("session", "window"), "opencode"
        )
        self.assertEqual(backend.process_queries, 1)

    def test_true_flag_with_detected_opencode_stays_atomic(self) -> None:
        temporary, herdr_target, _, _ = self._target(self._v7_source())
        self.addCleanup(temporary.cleanup)
        backend_type = self._backend_type(herdr_target)
        backend = backend_type([{"name": "sidecar"}, {"name": "opencode"}])

        backend.send_keys("session", "window", "review", force_bracketed_paste=True)
        self.assertEqual(backend.process_queries, 1)

        self.assertEqual(
            backend.calls,
            [
                ("resolve", "session", "window"),
                ("run", ["pane", "run", "pane-17", "review"]),
            ],
        )

    def test_non_opencode_true_flag_stays_bracketed(self) -> None:
        temporary, herdr_target, _, _ = self._target(self._v7_source())
        self.addCleanup(temporary.cleanup)
        backend_type = self._backend_type(herdr_target)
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

    def test_terminal_service_disables_bracketed_paste_only_for_opencode_herdr(self) -> None:
        temporary, _, terminal_target, _ = self._target(
            self._v5_source(), self._terminal_v5_source()
        )
        self.addCleanup(temporary.cleanup)
        namespace = self._terminal_namespace(terminal_target)
        get_backend = cast(Callable[[], _TerminalBackend], namespace["get_backend"])
        backend = get_backend()
        send_input = cast(Callable[[object], None], namespace["send_input"])
        open_code_provider_type = cast(
            Callable[[], object], namespace["OpenCodeCliProvider"]
        )
        other_provider = cast(Callable[[], object], namespace["OtherProvider"])
        open_code_provider = open_code_provider_type()

        self.assertIs(get_backend(), backend)
        self.assertEqual(open_code_provider.__class__.__name__, "OpenCodeCliProvider")
        self.assertTrue(backend.supports_event_inbox())
        send_input(open_code_provider)
        self.assertFalse(backend.calls[-1][1]["force_bracketed_paste"])

        backend.event_inbox = False
        self.assertFalse(backend.supports_event_inbox())
        send_input(open_code_provider)
        self.assertTrue(backend.calls[-1][1]["force_bracketed_paste"])

        backend.event_inbox = True
        send_input(other_provider())
        self.assertTrue(backend.calls[-1][1]["force_bracketed_paste"])
        send_input(None)
        self.assertTrue(backend.calls[-1][1]["force_bracketed_paste"])

    def test_mixed_or_unknown_triple_writes_nothing(self) -> None:
        unknown_opencode = ORIGINAL_OPENCODE_SOURCE.replace("timeout=120.0", "timeout=121.0")
        unknown_herdr = ORIGINAL_HERDR_SOURCE.replace(
            "force_bracketed_paste and not", "force_bracketed_paste or not"
        )
        unknown_terminal = ORIGINAL_TERMINAL_SOURCE.replace(
            "force_bracketed_paste=True", "force_bracketed_paste=False"
        )
        cases = (
            (ORIGINAL_HERDR_SOURCE, self._terminal_v5_source(), ORIGINAL_OPENCODE_SOURCE),
            (self._v3_source(), self._terminal_v5_source(), ORIGINAL_OPENCODE_SOURCE),
            (ORIGINAL_HERDR_SOURCE, ORIGINAL_TERMINAL_SOURCE, self._opencode_v7_source()),
            (ORIGINAL_HERDR_SOURCE, ORIGINAL_TERMINAL_SOURCE, unknown_opencode),
            (unknown_herdr, ORIGINAL_TERMINAL_SOURCE, ORIGINAL_OPENCODE_SOURCE),
            (ORIGINAL_HERDR_SOURCE, unknown_terminal, ORIGINAL_OPENCODE_SOURCE),
        )
        for herdr_source, terminal_source, opencode_source in cases:
            with self.subTest(
                herdr=herdr_source, terminal=terminal_source, opencode=opencode_source
            ):
                temporary, herdr_target, terminal_target, opencode_target = self._target(
                    herdr_source, terminal_source, opencode_source
                )
                self.addCleanup(temporary.cleanup)
                before = (
                    herdr_target.read_bytes(),
                    terminal_target.read_bytes(),
                    opencode_target.read_bytes(),
                )

                with self.assertRaises(patcher.PatchError):
                    patcher.patch_cao_sources(herdr_target, terminal_target, opencode_target)
                self.assertEqual(
                    (
                        herdr_target.read_bytes(),
                        terminal_target.read_bytes(),
                        opencode_target.read_bytes(),
                    ),
                    before,
                )


if __name__ == "__main__":
    unittest.main()

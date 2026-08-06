from __future__ import annotations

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



class _TerminalBackend(Protocol):
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]]
    event_inbox: bool
    def supports_event_inbox(self) -> bool: ...

class PatchCaoOpenCodeHerdrTests(unittest.TestCase):
    def _target(
        self,
        herdr_source: str = ORIGINAL_HERDR_SOURCE,
        terminal_source: str = ORIGINAL_TERMINAL_SOURCE,
    ) -> tuple[tempfile.TemporaryDirectory[str], Path, Path]:
        temporary = tempfile.TemporaryDirectory()
        root = Path(temporary.name)
        herdr_target = root / "herdr_backend.py"
        terminal_target = root / "terminal_service.py"
        herdr_target.write_text(herdr_source, encoding="utf-8")
        terminal_target.write_text(terminal_source, encoding="utf-8")
        return temporary, herdr_target, terminal_target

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

    def _terminal_v5_source(self) -> str:
        return ORIGINAL_TERMINAL_SOURCE.replace(
            patcher.EXPECTED_TERMINAL_SEND_INPUT, patcher.PATCHED_TERMINAL_SEND_INPUT
        )

    def _backend_type(self, target: Path) -> Callable[[list[dict[str, str]]], Any]:
        namespace: dict[str, object] = {}
        exec(compile(target.read_text(encoding="utf-8"), str(target), "exec"), namespace)
        return cast(Callable[[list[dict[str, str]]], Any], namespace["Backend"])

    def _terminal_namespace(self, target: Path) -> dict[str, object]:
        namespace: dict[str, object] = {}
        exec(compile(target.read_text(encoding="utf-8"), str(target), "exec"), namespace)
        return namespace

    def test_canonical_pair_patches_to_v5(self) -> None:
        temporary, herdr_target, terminal_target = self._target()
        self.addCleanup(temporary.cleanup)

        self.assertEqual(
            patcher.patch_cao_sources(herdr_target, terminal_target),
            (True, True),
        )
        self.assertEqual(herdr_target.read_text(encoding="utf-8"), self._v5_source())
        self.assertEqual(
            terminal_target.read_text(encoding="utf-8"), self._terminal_v5_source()
        )

    def test_historical_backend_forms_patch_with_canonical_terminal_service(self) -> None:
        for source_factory in (self._v1_source, self._v2_source, self._v3_source):
            with self.subTest(source_factory=source_factory.__name__):
                temporary, herdr_target, terminal_target = self._target(source_factory())
                self.addCleanup(temporary.cleanup)

                self.assertEqual(
                    patcher.patch_cao_sources(herdr_target, terminal_target),
                    (True, True),
                )
                self.assertEqual(herdr_target.read_text(encoding="utf-8"), self._v5_source())
                self.assertEqual(
                    terminal_target.read_text(encoding="utf-8"), self._terminal_v5_source()
                )

    def test_v5_pair_is_idempotent(self) -> None:
        temporary, herdr_target, terminal_target = self._target(
            self._v5_source(), self._terminal_v5_source()
        )
        self.addCleanup(temporary.cleanup)
        before = (herdr_target.read_bytes(), terminal_target.read_bytes())

        self.assertEqual(
            patcher.patch_cao_sources(herdr_target, terminal_target),
            (False, False),
        )
        self.assertEqual(
            (herdr_target.read_bytes(), terminal_target.read_bytes()), before
        )

    def test_first_delivery_false_flag_uses_atomic_run_without_process_detection(self) -> None:
        temporary, herdr_target, _ = self._target(self._v5_source())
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

    def test_true_flag_with_detected_opencode_stays_atomic(self) -> None:
        temporary, herdr_target, _ = self._target(self._v5_source())
        self.addCleanup(temporary.cleanup)
        backend_type = self._backend_type(herdr_target)
        backend = backend_type([{"name": "sidecar"}, {"name": "opencode"}])

        backend.send_keys("session", "window", "review", force_bracketed_paste=True)

        self.assertEqual(
            backend.calls,
            [
                ("resolve", "session", "window"),
                ("run", ["pane", "run", "pane-17", "review"]),
            ],
        )

    def test_non_opencode_true_flag_stays_bracketed(self) -> None:
        temporary, herdr_target, _ = self._target(self._v5_source())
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
        temporary, _, terminal_target = self._target(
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

    def test_mixed_or_unknown_pair_writes_nothing(self) -> None:
        cases = (
            (self._v5_source(), ORIGINAL_TERMINAL_SOURCE),
            (ORIGINAL_HERDR_SOURCE, self._terminal_v5_source()),
            (self._v3_source(), self._terminal_v5_source()),
            (
                ORIGINAL_HERDR_SOURCE.replace(
                    "force_bracketed_paste and not", "force_bracketed_paste or not"
                ),
                ORIGINAL_TERMINAL_SOURCE,
            ),
            (
                ORIGINAL_HERDR_SOURCE,
                ORIGINAL_TERMINAL_SOURCE.replace(
                    "force_bracketed_paste=True", "force_bracketed_paste=False"
                ),
            ),
        )
        for herdr_source, terminal_source in cases:
            with self.subTest(herdr=herdr_source, terminal=terminal_source):
                temporary, herdr_target, terminal_target = self._target(
                    herdr_source, terminal_source
                )
                self.addCleanup(temporary.cleanup)
                before = (herdr_target.read_bytes(), terminal_target.read_bytes())

                with self.assertRaises(patcher.PatchError):
                    patcher.patch_cao_sources(herdr_target, terminal_target)
                self.assertEqual(
                    (herdr_target.read_bytes(), terminal_target.read_bytes()), before
                )


if __name__ == "__main__":
    unittest.main()

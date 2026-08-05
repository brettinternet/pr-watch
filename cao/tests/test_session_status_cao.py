from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import session_failures  # noqa: E402
import session_status  # noqa: E402


class SessionStatusTests(unittest.TestCase):
    def test_provider_failure_overrides_cao_idle_status(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            control = Path(directory)
            failures = control / "session-failures"
            failures.mkdir()
            (failures / "deadbeef.json").write_text(
                json.dumps(
                    {
                        "terminal_id": "deadbeef",
                        "observed_at": "2026-08-05T12:00:00Z",
                        "kind": "provider_auth",
                        "detail": "Provider authentication failed",
                    }
                ),
                encoding="utf-8",
            )
            output = io.StringIO()
            with (
                mock.patch.object(session_failures, "control_dir", lambda: control),
                mock.patch.object(
                    session_status,
                    "pr_watch_terminals",
                    lambda: iter([("cao-session", {"id": "deadbeef", "status": "idle"})]),
                ),
                contextlib.redirect_stdout(output),
            ):
                self.assertEqual(session_status.main(), 0)
        self.assertEqual(
            output.getvalue(),
            "cao-session/deadbeef: error (provider) — Provider authentication failed\n",
        )


if __name__ == "__main__":
    unittest.main()

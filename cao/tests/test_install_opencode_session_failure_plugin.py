from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import install_opencode_session_failure_plugin as installer  # noqa: E402


class InstallOpenCodeSessionFailurePluginTests(unittest.TestCase):
    def test_installs_plugin_in_cao_opencode_plugin_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            target = installer.install(Path(directory))
            self.assertEqual(target.name, "pr-watch-session-failure.js")
            self.assertEqual(
                target.read_text(encoding="utf-8"),
                (ROOT / "plugins" / "opencode_session_failure.js").read_text(encoding="utf-8"),
            )


if __name__ == "__main__":
    unittest.main()

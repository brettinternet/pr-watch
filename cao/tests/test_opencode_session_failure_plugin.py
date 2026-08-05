from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "opencode_session_failure.js"


class OpenCodeSessionFailurePluginTests(unittest.TestCase):
    def run_plugin(self, error: dict[str, object] | None) -> str:
        self.assertIsNotNone(shutil.which("bun"), "bun is required to execute the OpenCode plugin")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ledger = root / "ledger"
            runner = root / "runner.mjs"
            runner.write_text(
                """
const plugin = await import(process.argv[2])
const error = JSON.parse(process.argv[3])
const hooks = await plugin.PrWatchSessionFailure({
  client: {
    session: {
      messages: async (options) => {
        if (options?.path?.id !== "ses_test") throw new Error("unexpected SDK options")
        return { data: [{ info: { role: "assistant", error } }] }
      },
    },
  },
})
await hooks.event({ event: { type: "session.error", properties: { sessionID: "ses_test" } } })
await hooks.event({ event: { type: "session.idle", properties: { sessionID: "ses_test" } } })
""".strip(),
                encoding="utf-8",
            )
            environment = {
                "CAO_TERMINAL_ID": "deadbeef",
                "PR_WATCH_SESSION_FAILURE_DIR": str(ledger),
                "PATH": os.environ["PATH"],
            }
            subprocess.run(
                ["bun", str(runner), PLUGIN.as_uri(), json.dumps(error)],
                check=True,
                env=environment,
                capture_output=True,
                text=True,
            )
            failure = ledger / "deadbeef.json"
            return failure.read_text(encoding="utf-8") if failure.exists() else ""

    def test_nonretryable_api_error_writes_redacted_failure(self) -> None:
        output = self.run_plugin(
            {"name": "APIError", "data": {"message": "secret response", "statusCode": 401, "isRetryable": False}}
        )
        record = json.loads(output)
        self.assertEqual(record["terminal_id"], "deadbeef")
        self.assertEqual(record["kind"], "api")
        self.assertEqual(record["detail"], "Provider request failed (HTTP 401)")
        self.assertNotIn("secret response", output)

    def test_retryable_api_error_does_not_mark_terminal_failed(self) -> None:
        output = self.run_plugin(
            {"name": "APIError", "data": {"message": "retry", "statusCode": 503, "isRetryable": True}}
        )
        self.assertEqual(output, "")
    def test_successful_final_response_clears_pending_error(self) -> None:
        output = self.run_plugin(None)
        self.assertEqual(output, "")


    def test_provider_auth_error_writes_redacted_failure(self) -> None:
        output = self.run_plugin({"name": "ProviderAuthError", "data": {"message": "credential rejected"}})
        record = json.loads(output)
        self.assertEqual(record["kind"], "provider_auth")
        self.assertEqual(record["detail"], "Provider authentication failed")


if __name__ == "__main__":
    unittest.main()

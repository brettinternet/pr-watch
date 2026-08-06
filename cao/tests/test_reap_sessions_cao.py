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

import reap_sessions  # noqa: E402
import git_mirror  # noqa: E402
import session_failures  # noqa: E402


REVIEWER = "pr-watch-reviewer"


def terminal(terminal_id: str, status: str, profile: str = REVIEWER) -> dict[str, object]:
    return {"id": terminal_id, "status": status, "agent_profile": profile}


class ReapSessionsTests(unittest.TestCase):
    """Disposition rules for each observable CAO terminal state."""

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        control = Path(self._temporary.name) / "control"
        control.mkdir(parents=True)
        patcher = mock.patch.object(reap_sessions, "control_dir", lambda: control)
        failure_patcher = mock.patch.object(session_failures, "control_dir", lambda: control)
        patcher.start()
        failure_patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(failure_patcher.stop)
        self.addCleanup(self._temporary.cleanup)
        self.control = control
        self.cao_root = Path(self._temporary.name) / "cao"
        mirror_patcher = mock.patch.object(git_mirror, "cao_root", lambda: self.cao_root)
        mirror_patcher.start()
        self.addCleanup(mirror_patcher.stop)
        self.deleted: list[str] = []

    def run_reaper(
        self,
        terminals: list[dict[str, object]],
        *,
        digests: dict[str, str] | None = None,
        tmux: set[str] | None = None,
        argv: list[str] | None = None,
        session_name: str = "cao-session",
    ) -> tuple[int, str]:
        digests = digests or {}
        pairs = [(session_name, item) for item in terminals]

        def fake_delete(path: str) -> bool:
            self.deleted.append(path)
            return True

        stdout = io.StringIO()
        with (
            mock.patch.object(reap_sessions, "pr_watch_terminals", lambda: iter(pairs)),
            mock.patch.object(reap_sessions, "api_delete", fake_delete),
            mock.patch.object(
                reap_sessions, "output_digest", lambda tid: digests.get(tid, "stable")
            ),
            mock.patch.object(
                reap_sessions, "live_tmux_sessions", lambda: tmux if tmux is not None else set()
            ),
            contextlib.redirect_stdout(stdout),
        ):
            code = reap_sessions.main(argv or [])
        return code, stdout.getvalue()

    def checkout(self, name: str, *, ancient: bool = False) -> Path:
        path = git_mirror.checkouts_root() / name
        path.mkdir(parents=True)
        if ancient:
            os.utime(path, (0, 0))
        return path

    def stalls(self) -> dict[str, dict[str, object]]:
        return json.loads((self.control / "session-activity.json").read_text(encoding="utf-8"))

    def test_completed_and_error_are_reaped(self) -> None:
        code, output = self.run_reaper(
            [terminal("aaaaaaaa", "completed"), terminal("bbbbbbbb", "error")]
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(self.deleted), 2)
        self.assertIn("reaping", output)


    def _write_dispatch(self, **overrides: object) -> dict[str, object]:
        record: dict[str, object] = {
            "session_name": "cao-session",
            "pr_url": "https://github.com/acme/widgets/pull/7",
            "head_oid": "head-seven",
            "policy_hash": "policy-seven",
            "state_dir": str(self.control),
            "notification_methods": "hook,macos",
            "notification_hook": "/tmp/hook.sh",
            "dashboard_url": "http://localhost:9889",
        }
        record.update(overrides)
        (self.control / "session-dispatches.jsonl").write_text(
            json.dumps(record) + "\n", encoding="utf-8"
        )
        return record

    def test_completed_reviewer_without_review_records_and_notifies_once(self) -> None:
        record = self._write_dispatch()
        pr_url = record["pr_url"]
        head_oid = record["head_oid"]
        assert isinstance(pr_url, str)
        assert isinstance(head_oid, str)
        with mock.patch.object(reap_sessions, "notify_delivery_failure", return_value=True) as notify:
            code, _ = self.run_reaper([terminal("aaaaaaaa", "completed")])
            self.run_reaper([terminal("aaaaaaaa", "completed")])
        self.assertEqual(code, 0)
        events = [
            json.loads(line)
            for line in (self.control / "events.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(
            events,
            [
                {
                    "event": "delivery-failed",
                    "pr_url": record["pr_url"],
                    "head_oid": record["head_oid"],
                    "policy_hash": record["policy_hash"],
                    "session_name": record["session_name"],
                    "error": "Completed reviewer session did not produce the expected checkout-level REVIEW.json at "
                    f"{git_mirror.checkouts_root() / reap_sessions.work_directory_name(pr_url, head_oid) / 'REVIEW.json'}",
                }
            ],
        )
        notify.assert_called_once_with(record)

    def test_completed_reviewer_retry_after_redispatch_records_and_notifies_again(self) -> None:
        record = self._write_dispatch()
        events_path = self.control / "events.jsonl"
        dispatched = {**record, "event": "dispatched"}
        events_path.write_text(json.dumps(dispatched) + "\n", encoding="utf-8")
        with mock.patch.object(reap_sessions, "notify_delivery_failure", return_value=True) as notify:
            self.run_reaper([terminal("aaaaaaaa", "completed")])
            self.run_reaper([terminal("aaaaaaaa", "completed")])
            self.assertEqual(notify.call_count, 1)
            with events_path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(dispatched) + "\n")
            code, _ = self.run_reaper([terminal("aaaaaaaa", "completed")])
        self.assertEqual(code, 0)
        events = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([event["event"] for event in events], ["dispatched", "delivery-failed", "dispatched", "delivery-failed"])
        self.assertEqual(notify.call_count, 2)


    def test_completed_reviewer_with_review_is_not_delivery_failure(self) -> None:
        record = self._write_dispatch()
        pr_url = record["pr_url"]
        head_oid = record["head_oid"]
        assert isinstance(pr_url, str)
        assert isinstance(head_oid, str)
        review_file = self.checkout(
            reap_sessions.work_directory_name(pr_url, head_oid)
        ) / "REVIEW.json"
        review_file.write_text("{}", encoding="utf-8")
        with mock.patch.object(reap_sessions, "notify_delivery_failure") as notify:
            code, _ = self.run_reaper([terminal("aaaaaaaa", "completed")])
        self.assertEqual(code, 0)
        self.assertFalse((self.control / "events.jsonl").exists())
        notify.assert_not_called()

    def test_completed_babysitter_is_not_delivery_failure(self) -> None:
        self._write_dispatch()
        with mock.patch.object(reap_sessions, "notify_delivery_failure") as notify:
            code, _ = self.run_reaper([terminal("aaaaaaaa", "completed", "pr-watch-babysitter")])
        self.assertEqual(code, 0)
        self.assertFalse((self.control / "events.jsonl").exists())

    def test_live_pending_approval_session_is_preserved(self) -> None:
        (self.control / "review-authorizations.json").write_text(
            json.dumps(
                {
                    "token": {
                        "consumed": False,
                        "post_mode": "approval",
                        "review_digest": "digest",
                        "session_name": "cao-session",
                    }
                }
            ),
            encoding="utf-8",
        )
        code, output = self.run_reaper(
            [terminal("aaaaaaaa", "completed")], tmux={"cao-session"}
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.deleted, [])
        self.assertIn("pending approval", output)

    def test_orphaned_pending_approval_session_is_reaped(self) -> None:
        (self.control / "review-authorizations.json").write_text(
            json.dumps(
                {
                    "token": {
                        "consumed": False,
                        "post_mode": "approval",
                        "review_digest": "digest",
                        "session_name": "cao-session",
                    }
                }
            ),
            encoding="utf-8",
        )
        code, output = self.run_reaper(
            [terminal("aaaaaaaa", "completed")], tmux={"other-session"}
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(self.deleted), 1)
        self.assertIn("orphaned", output)

    def test_error_session_with_pending_approval_is_reaped(self) -> None:
        (self.control / "review-authorizations.json").write_text(
            json.dumps(
                {
                    "token": {
                        "consumed": False,
                        "post_mode": "approval",
                        "review_digest": "digest",
                        "session_name": "cao-session",
                    }
                }
            ),
            encoding="utf-8",
        )
        code, output = self.run_reaper([terminal("aaaaaaaa", "error")])
        self.assertEqual(code, 0)
        self.assertEqual(len(self.deleted), 1)
        self.assertIn("reaping", output)

    def test_provider_failure_overrides_idle_and_reaps_immediately(self) -> None:
        failure_dir = self.control / "session-failures"
        failure_dir.mkdir()
        failure = failure_dir / "cccccccc.json"
        failure.write_text(
            json.dumps(
                {
                    "terminal_id": "cccccccc",
                    "observed_at": "2026-08-05T12:00:00Z",
                    "kind": "api",
                    "detail": "Provider request failed (HTTP 401)",
                }
            ),
            encoding="utf-8",
        )
        code, output = self.run_reaper([terminal("cccccccc", "idle")])
        self.assertEqual(code, 0)
        self.assertEqual(len(self.deleted), 1)
        self.assertIn("Provider request failed (HTTP 401)", output)
        self.assertFalse(failure.exists())

    def test_idle_terminal_with_changing_output_is_never_reaped(self) -> None:
        code, _ = self.run_reaper([terminal("abababab", "idle")], digests={"abababab": "moving"})
        self.assertEqual(code, 0)
        self.assertEqual(self.deleted, [])

    def test_waiting_user_answer_is_reported_never_reaped(self) -> None:
        """A blocked agent is the one state a reaper must not kill."""
        code, output = self.run_reaper([terminal("cccccccc", "waiting_user_answer")])
        self.assertEqual(code, 0)
        self.assertEqual(self.deleted, [])
        self.assertIn("blocked", output)

    def test_waiting_user_answer_notifies_once_per_blocked_transition(self) -> None:
        record = {
            "pr_url": "https://github.com/acme/widgets/pull/7",
            "head_oid": "head-seven",
            "state_dir": str(self.control),
            "notification_methods": "hook,macos",
            "dashboard_url": "http://localhost:9889",
        }
        with mock.patch.object(reap_sessions, "dispatch_record", return_value=record), mock.patch.object(
            reap_sessions, "notify_permission_request", return_value=True
        ) as notify:
            _, output = self.run_reaper([terminal("cccccccc", "waiting_user_answer")])
            self.run_reaper([terminal("cccccccc", "waiting_user_answer")])
            self.assertIn("notified", output)
            notify.assert_called_once_with(record)
            self.run_reaper([terminal("cccccccc", "processing")])
            self.run_reaper([terminal("cccccccc", "waiting_user_answer")])
            self.assertEqual(notify.call_count, 2)

    def test_permission_alert_claim_notifies_only_once(self) -> None:
        record = {"pr_url": "https://github.com/acme/widgets/pull/7"}
        with mock.patch.object(reap_sessions, "notify_permission_request", return_value=True) as notify:
            self.assertEqual(reap_sessions.notify_permission_request_once("cccccccc", "cao-session", record), "notified")
            self.assertEqual(reap_sessions.notify_permission_request_once("cccccccc", "cao-session", record), "already")
        notify.assert_called_once_with(record)

    def test_permission_notification_forwards_stored_dispatch_context(self) -> None:
        record = {
            "pr_url": "https://github.com/acme/widgets/pull/7",
            "head_oid": "head-seven",
            "state_dir": str(self.control),
            "notification_methods": "pushover,macos",
            "notification_hook": "/tmp/hook.sh",
            "dashboard_url": "http://localhost:9889",
            "session_name": "review-acme-widgets-7-head-seven",
        }
        with mock.patch.object(reap_sessions, "cao_root", return_value=Path("/cao")), mock.patch.object(
            reap_sessions.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)
        ) as run:
            self.assertTrue(reap_sessions.notify_permission_request(record))
        self.assertEqual(
            run.call_args.args[0],
            [
                "/cao/scripts/notify.sh",
                "--event",
                "permission-required",
                "--pr",
                record["pr_url"],
                "--head-oid",
                record["head_oid"],
                "--state-dir",
                record["state_dir"],
                "--require-method",
                "--methods",
                record["notification_methods"],
                "--hook",
                record["notification_hook"],
                "--dashboard-url",
                record["dashboard_url"],
                "--session-name",
                record["session_name"],
            ],
        )

    def test_dispatch_record_reads_central_index_for_custom_state_directory(self) -> None:
        record = {
            "session_name": "cao-session",
            "pr_url": "https://github.com/acme/widgets/pull/7",
            "state_dir": "/custom/state",
        }
        (self.control / "session-dispatches.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
        self.assertEqual(reap_sessions.dispatch_record("cao-session"), record)

    def test_live_session_checkout_is_never_evicted_even_when_ancient(self) -> None:
        name = "acme-widgets-7-head-seven"
        checkout = self.checkout(name, ancient=True)
        (self.control / "session-dispatches.jsonl").write_text(
            json.dumps({"session_name": "cao-session", "pr_url": "https://github.com/acme/widgets/pull/7", "head_oid": "head-seven"}) + "\n",
            encoding="utf-8",
        )
        code, output = self.run_reaper([terminal("aaaaaaaa", "idle")])
        self.assertEqual(code, 0)
        self.assertTrue(checkout.is_dir())
        self.assertNotIn("evicted:", output)

    def test_cao_prefixed_live_session_without_record_is_never_evicted(self) -> None:
        checkout = self.checkout("acme-widgets-7-head-seven", ancient=True)
        code, output = self.run_reaper(
            [terminal("aaaaaaaa", "idle")],
            session_name="cao-review-acme-widgets-7-head-seven",
        )
        self.assertEqual(code, 0)
        self.assertTrue(checkout.is_dir())
        self.assertNotIn("evicted:", output)

    def test_ancient_unclaimed_checkout_is_evicted(self) -> None:
        checkout = self.checkout("acme-widgets-7-old", ancient=True)
        code, output = self.run_reaper([])
        self.assertEqual(code, 0)
        self.assertFalse(checkout.exists())
        self.assertIn("evicted: acme-widgets-7-old", output)

    def test_fresh_unclaimed_checkout_is_preserved(self) -> None:
        checkout = self.checkout("acme-widgets-7-fresh")
        code, output = self.run_reaper([])
        self.assertEqual(code, 0)
        self.assertTrue(checkout.is_dir())
        self.assertNotIn("evicted:", output)

    def test_dry_run_reports_checkout_without_deleting_it(self) -> None:
        checkout = self.checkout("acme-widgets-7-old", ancient=True)
        code, output = self.run_reaper([], argv=["--dry-run"])
        self.assertEqual(code, 0)
        self.assertTrue(checkout.is_dir())
        self.assertIn("would evict: acme-widgets-7-old", output)

    def test_eviction_never_touches_mirrors(self) -> None:
        mirror = git_mirror.mirrors_root() / "acme-widgets.git"
        mirror.mkdir(parents=True)
        marker = mirror / "marker"
        marker.write_text("keep", encoding="utf-8")
        self.checkout("acme-widgets-7-old", ancient=True)
        self.run_reaper([])
        self.assertTrue(marker.exists())

    def test_processing_survives_until_output_goes_stale(self) -> None:
        """A changing output buffer means the agent is working, not hung."""
        working = [terminal("dddddddd", "processing")]
        self.run_reaper(working, digests={"dddddddd": "first"})
        self.assertEqual(self.deleted, [])
        self.assertIn("dddddddd", self.stalls())

        # Output moved: the stall clock must restart rather than accumulate.
        self.run_reaper(working, digests={"dddddddd": "second"})
        self.assertEqual(self.deleted, [])
        self.assertEqual(self.stalls()["dddddddd"].get("digest"), "second")

    def test_unchanged_output_past_threshold_is_reaped(self) -> None:
        record = {"dddddddd": {"digest": "frozen", "since": 0.0}}
        (self.control / "session-activity.json").write_text(json.dumps(record), encoding="utf-8")
        code, output = self.run_reaper(
            [terminal("dddddddd", "processing")],
            digests={"dddddddd": "frozen"},
            argv=["--stall-seconds", "60"],
        )
        self.assertEqual(code, 0)
        self.assertIn("stalled", output)
        self.assertEqual(len(self.deleted), 1)

    def test_orphaned_session_without_tmux_is_reaped(self) -> None:
        code, output = self.run_reaper(
            [terminal("eeeeeeee", "processing")], tmux={"some-other-session"}
        )
        self.assertEqual(code, 0)
        self.assertIn("orphaned", output)
        self.assertEqual(len(self.deleted), 1)

    def test_tmux_unavailable_does_not_orphan_everything(self) -> None:
        """An empty tmux listing is ambiguous, so orphan reaping must be skipped."""
        code, _ = self.run_reaper([terminal("ffffffff", "processing")], tmux=set())
        self.assertEqual(code, 0)
        self.assertEqual(self.deleted, [])

    def test_herdr_backend_skips_tmux_orphan_detection(self) -> None:
        with mock.patch.dict(os.environ, {"PR_WATCH_TERMINAL_BACKEND": "herdr"}, clear=True), mock.patch.object(
            reap_sessions.subprocess, "run"
        ) as run:
            self.assertEqual(reap_sessions.live_tmux_sessions(), set())

        run.assert_not_called()

    def test_dry_run_reaps_nothing(self) -> None:
        code, output = self.run_reaper(
            [terminal("aaaaaaaa", "completed")], argv=["--dry-run"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.deleted, [])
        self.assertIn("reaping", output)
        self.assertFalse((self.control / "session-activity.json").exists())

    def test_departed_terminals_are_pruned_from_stall_state(self) -> None:
        record = {"deadbeef": {"digest": "x", "since": 0.0}}
        (self.control / "session-activity.json").write_text(json.dumps(record), encoding="utf-8")
        self.run_reaper([terminal("aaaaaaaa", "completed")])
        self.assertNotIn("deadbeef", self.stalls())

    def test_non_pr_watch_profiles_are_never_examined(self) -> None:
        """`pr_watch_terminals` filters by profile; unrelated sessions stay untouched."""
        payload = [
            {"id": "11111111", "agent_profile": "code_supervisor"},
        ]
        with (
            mock.patch.object(reap_sessions, "api_get") as api_get,
            mock.patch.dict(os.environ, {}, clear=True),
        ):
            api_get.side_effect = lambda path: (
                [{"name": "cao-other"}]
                if path == "/sessions"
                else payload
                if path.endswith("/terminals")
                else payload[0]
            )
            self.assertEqual(list(reap_sessions.pr_watch_terminals()), [])

    def test_rejects_non_positive_stall_seconds(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(reap_sessions.main(["--stall-seconds", "0"]), 2)


if __name__ == "__main__":
    unittest.main()

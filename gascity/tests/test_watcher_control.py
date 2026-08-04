from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import watcher_control  # noqa: E402


class WatcherControlTests(unittest.TestCase):
    def environment(self, root: str, **values: str) -> dict[str, str]:
        return {"GC_CITY": root, "PR_WATCH_REPOSITORY": "acme/widgets", **values}

    def test_scope_requires_exactly_one_value(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True), self.assertRaises(ValueError):
            watcher_control.configured_scope()
        with mock.patch.dict(
            os.environ,
            {"PR_WATCH_REPOSITORY": "acme/widgets", "PR_WATCH_ORGANIZATION": "acme"},
            clear=True,
        ), self.assertRaises(ValueError):
            watcher_control.configured_scope()

    def test_lease_is_bounded_expiring_and_scope_bound(self) -> None:
        with tempfile.TemporaryDirectory() as root, mock.patch.dict(
            os.environ, self.environment(root), clear=True
        ):
            watcher_control.grant("review", 10, now=1000)
            self.assertEqual(watcher_control.lease_active("review", now=1599)[0], True)
            self.assertEqual(watcher_control.lease_active("review", now=1600)[0], False)
            with mock.patch.dict(
                os.environ,
                {"GC_CITY": root, "PR_WATCH_REPOSITORY": "acme/other"},
                clear=True,
            ):
                active, message = watcher_control.lease_active("review", now=1200)
            self.assertFalse(active)
            self.assertIn("scope changed", message)

    def test_revoke_and_emergency_latch_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as root, mock.patch.dict(
            os.environ, self.environment(root), clear=True
        ):
            watcher_control.grant("review", 10, now=1000)
            watcher_control.revoke("review", now=1001)
            self.assertFalse(watcher_control.lease_active("review", now=1002)[0])
            watcher_control.set_emergency(True, now=1003)
            self.assertTrue(watcher_control.emergency_stopped())
            watcher_control.set_emergency(False, now=1004)
            self.assertFalse(watcher_control.emergency_stopped())

    def test_invalid_lease_is_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as root, mock.patch.dict(
            os.environ, self.environment(root), clear=True
        ):
            path = watcher_control.lease_path("review")
            path.parent.mkdir(parents=True)
            path.write_text("{bad", encoding="utf-8")
            active, message = watcher_control.lease_active("review", now=1000)
            self.assertFalse(active)
            self.assertIn("no activation lease", message)
            path.write_text(json.dumps({"enabled": True}), encoding="utf-8")
            self.assertFalse(watcher_control.lease_active("review", now=1000)[0])

    def test_malformed_emergency_latch_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as root, mock.patch.dict(
            os.environ, self.environment(root), clear=True
        ):
            path = watcher_control.emergency_path()
            path.parent.mkdir(parents=True)
            path.write_text("{bad", encoding="utf-8")
            self.assertTrue(watcher_control.emergency_stopped())
            self.assertEqual(watcher_control.main(["grant", "review", "--minutes", "10"]), 2)


if __name__ == "__main__":
    unittest.main()

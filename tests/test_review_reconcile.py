from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import reconcile_review_approvals  # noqa: E402


class ReviewApprovalReconcileTests(unittest.TestCase):
    def test_outstanding_gates_requires_structured_review(self) -> None:
        with tempfile.TemporaryDirectory() as city:
            path = Path(city) / ".gc/pr-watch-control/review-authorizations.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"missing": {"post_mode": "mail", "thread_id": "thread-1"}, "ready": {"post_mode": "mail", "thread_id": "thread-2", "review": {"event": "COMMENT"}}}))
            self.assertEqual([token for token, _ in reconcile_review_approvals.outstanding_gates({"GC_CITY": city})], ["ready"])

    def test_reconcile_uses_stored_review_publication_path(self) -> None:
        record = {"pr_url": "https://github.com/acme/widgets/pull/7", "head_oid": "head-seven", "direct_reviewer": "brett"}
        with mock.patch.object(reconcile_review_approvals.publish_review, "main", return_value=0) as publish:
            self.assertTrue(reconcile_review_approvals.reconcile("token", record))
        self.assertEqual(publish.call_args.args[0], ["--authorization", "token", "--pr", record["pr_url"], "--head-oid", "head-seven", "--direct-reviewer", "brett"])

    def test_reconcile_omits_empty_direct_reviewer(self) -> None:
        record = {"pr_url": "https://github.com/acme/widgets/pull/7", "head_oid": "head-seven", "direct_reviewer": ""}
        with mock.patch.object(reconcile_review_approvals.publish_review, "main", return_value=0) as publish:
            reconcile_review_approvals.reconcile("token", record)
        self.assertNotIn("--direct-reviewer", publish.call_args.args[0])


if __name__ == "__main__":
    unittest.main()

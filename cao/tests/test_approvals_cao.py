from __future__ import annotations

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

import approvals  # noqa: E402
import request_review_approval  # noqa: E402
import review_safety  # noqa: E402

PR = "https://github.com/acme/widgets/pull/7"
HEAD = "head-seven"
REVIEW = {
    "event": "COMMENT",
    "body": "Inline findings.",
    "commit_id": HEAD,
    "comments": [{"path": "src/auth.py", "line": 42, "side": "RIGHT", "body": "Check this boundary."}],
}


class ApprovalsCaoTests(unittest.TestCase):
    def setUp(self) -> None:
        self._cao_fixture = tempfile.TemporaryDirectory()
        self.cao_fixture_root = Path(self._cao_fixture.name)
        self.cao_dotenv = self.cao_fixture_root / ".env"
        self.cao_dotenv.write_text("PR_WATCH_REPOSITORY=acme/widgets\n", encoding="utf-8")
        self._cao_root_patch = mock.patch.object(review_safety, "cao_root", return_value=self.cao_fixture_root)
        self._cao_root_patch.start()
        self._posted_fingerprints_patch = mock.patch.object(approvals, "posted_fingerprints", return_value=set())
        self._posted_fingerprints_patch.start()

    def tearDown(self) -> None:
        self._posted_fingerprints_patch.stop()
        self._cao_root_patch.stop()
        self._cao_fixture.cleanup()
    def env(self, control: str, state: str, **values: str) -> dict[str, str]:
        return {"PR_WATCH_CONTROL_DIR": control, "PR_WATCH_REVIEW_STATE_DIR": state, "PR_WATCH_REPOSITORY": "acme/widgets", **values}

    def gate_with_draft(
        self,
        control: str,
        state: str,
        *,
        head: str = HEAD,
        post_mode: str = "approval",
        direct_reviewer: str = "",
        session_name: str = "",
    ) -> str:
        environment = self.env(control, state)
        token = review_safety.reserve_dispatch_and_issue_authorization(
            PR,
            "repository:acme/widgets",
            post_mode=post_mode,
            head_oid=head,
            direct_reviewer=direct_reviewer,
            session_name=session_name,
            now=100,
            env=environment,
        )
        with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
            request_review_approval.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, "", ""),
        ):
            request_review_approval.send_request(PR, head, REVIEW, token=token, direct_reviewer=direct_reviewer)
        return token

    def test_list_empty_store_is_successful(self) -> None:
        with tempfile.TemporaryDirectory() as control, tempfile.TemporaryDirectory() as state:
            self.assertTrue(self.cao_dotenv.is_file())
            self.assertEqual(self.cao_dotenv.read_text(encoding="utf-8"), "PR_WATCH_REPOSITORY=acme/widgets\n")
            with mock.patch.dict(os.environ, self.env(control, state), clear=True):
                with mock.patch("sys.stdout") as output:
                    self.assertEqual(approvals.main(["list"]), 0)
                rendered = "".join(call.args[0] for call in output.write.call_args_list)
                self.assertEqual(rendered, "No pending review approvals.\n")


    def test_list_displays_approval_command_for_each_pending_draft(self) -> None:
        with tempfile.TemporaryDirectory() as control, tempfile.TemporaryDirectory() as state:
            environment = self.env(control, state)
            token = self.gate_with_draft(control, state)
            path = Path(control) / "review-authorizations.json"
            authorizations = json.loads(path.read_text(encoding="utf-8"))
            authorizations[token]["pr_url"] = "https://github.com/Acme/Widgets/pull/007"
            path.write_text(json.dumps(authorizations), encoding="utf-8")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch("sys.stdout") as output:
                self.assertEqual(approvals.main(["list"]), 0)
            rendered = "".join(call.args[0] for call in output.write.call_args_list)
            self.assertIn(f"Next: task cao:review:approve -- --pr {PR}", rendered)




    def test_approval_notify_resolves_pushover_method(self) -> None:
        with tempfile.TemporaryDirectory() as control, tempfile.TemporaryDirectory() as state:
            environment = self.env(
                control,
                state,
                PUSHOVER_TOKEN="token",
                PUSHOVER_USER_KEY="user",
            )
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                approvals.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")
            ) as run:
                approvals._notify(environment, event="reviewed", canonical=PR, head_oid=HEAD)
            command = run.call_args.args[0]
            self.assertEqual(command[-2:], ["--methods", "pushover"])

    def test_request_persists_explicit_hook_and_forwards_it(self) -> None:
        with tempfile.TemporaryDirectory() as control, tempfile.TemporaryDirectory() as state, tempfile.TemporaryDirectory() as hooks:
            hook = Path(hooks) / "notify.sh"
            hook.write_text("#!/bin/sh\n", encoding="utf-8")
            hook.chmod(0o755)
            environment = self.env(control, state)
            token = review_safety.reserve_dispatch_and_issue_authorization(
                PR,
                "repository:acme/widgets",
                post_mode="approval",
                head_oid=HEAD,
                now=100,
                env=environment,
            )
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                request_review_approval.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ) as run:
                request_review_approval.send_request(PR, HEAD, REVIEW, token=token, hook=str(hook))
            record = json.loads((Path(control) / "review-authorizations.json").read_text(encoding="utf-8"))[token]
            self.assertEqual(record["notification_hook"], str(hook))
            command = run.call_args.args[0]
            self.assertEqual(command[-2:], ["--hook", str(hook)])
    def test_approve_posts_exactly_the_stored_draft_and_notifies(self) -> None:
        with tempfile.TemporaryDirectory() as control, tempfile.TemporaryDirectory() as state:
            environment = self.env(control, state)
            token = self.gate_with_draft(control, state)
            path = Path(control) / "review-authorizations.json"
            authorizations = json.loads(path.read_text(encoding="utf-8"))
            authorizations[token]["pr_url"] = "https://github.com/Acme/Widgets/pull/007"
            path.write_text(json.dumps(authorizations), encoding="utf-8")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                approvals.subprocess,
                "run",
                side_effect=[
                    subprocess.CompletedProcess([], 0, json.dumps({"headRefOid": HEAD, "state": "OPEN"}), ""),
                    subprocess.CompletedProcess([], 0, '{"users": [], "teams": []}', ""),
                    subprocess.CompletedProcess([], 0, "", ""),
                ],
            ) as run, mock.patch.object(approvals, "pull_request_anchors", return_value={"src/auth.py": ({42}, set())}), mock.patch.object(
                approvals, "post_review", return_value=(0, False)
            ) as post, mock.patch.object(approvals, "_notify") as notify, mock.patch.object(approvals, "_close_session") as close:
                self.assertEqual(approvals.main(["approve", "--pr", PR]), 0)
            post.assert_called_once_with(PR, review_safety.deduplicate_review_comments(review_safety.canonical_review(REVIEW), set()))
            notify.assert_called_once()
            self.assertEqual(notify.call_args.kwargs["event"], "reviewed")
            close.assert_called_once()
            record = json.loads((Path(control) / "review-authorizations.json").read_text(encoding="utf-8"))[token]
            self.assertTrue(record["consumed"])
            self.assertEqual(run.call_args_list[0].args[0], ["gh", "pr", "view", PR, "--json", "headRefOid,state"])


    def test_digest_selects_an_older_revision_while_omission_selects_latest(self) -> None:
        revised = {**REVIEW, "comments": [{**REVIEW["comments"][0], "line": 43}]}
        for digest, expected in ((review_safety.review_digest(REVIEW), REVIEW), ("", revised)):
            with self.subTest(digest=digest or "latest"), tempfile.TemporaryDirectory() as control, tempfile.TemporaryDirectory() as state:
                environment = self.env(control, state)
                token = self.gate_with_draft(control, state, session_name="review-session")
                with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                    request_review_approval.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], 0, "", ""),
                ):
                    request_review_approval.send_request(PR, HEAD, revised, token=token)
                argv = ["approve", "--pr", PR]
                if digest:
                    argv += ["--digest", digest]
                head = subprocess.CompletedProcess([], 0, json.dumps({"headRefOid": HEAD, "state": "OPEN"}), "")
                response = mock.MagicMock()
                response.__enter__.return_value = response
                with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                    approvals.subprocess, "run", return_value=head
                ), mock.patch.object(approvals, "pull_request_anchors", return_value={"src/auth.py": ({42, 43}, set())}), mock.patch.object(
                    approvals, "post_review", return_value=(0, False)
                ) as post, mock.patch.object(approvals, "_notify"), mock.patch.object(
                    approvals.request, "urlopen", return_value=response
                ) as urlopen:
                    self.assertEqual(approvals.main(argv), 0)
                post.assert_called_once_with(PR, review_safety.deduplicate_review_comments(review_safety.canonical_review(expected), set()))
                sent = urlopen.call_args.args[0]
                self.assertEqual(sent.get_method(), "DELETE")
                self.assertTrue(sent.full_url.endswith("/sessions/review-session"))

    def test_unknown_digest_is_rejected_before_github_access(self) -> None:
        with tempfile.TemporaryDirectory() as control, tempfile.TemporaryDirectory() as state:
            environment = self.env(control, state)
            self.gate_with_draft(control, state)
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                approvals.subprocess, "run"
            ) as run, mock.patch.object(approvals, "post_review") as post:
                self.assertEqual(
                    approvals.main(["approve", "--pr", PR, "--digest", "0" * 64]),
                    review_safety.SAFETY_EXIT_CODE,
                )
            run.assert_not_called()
            post.assert_not_called()

    def test_decline_closes_bound_cao_session(self) -> None:
        with tempfile.TemporaryDirectory() as control, tempfile.TemporaryDirectory() as state:
            environment = self.env(control, state, CAO_SERVER_PORT="9988")
            self.gate_with_draft(control, state, session_name="review-session")
            response = mock.MagicMock()
            response.__enter__.return_value = response
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                approvals.request, "urlopen", return_value=response
            ) as urlopen:
                self.assertEqual(approvals.main(["decline", "--pr", PR]), 0)
            sent = urlopen.call_args.args[0]
            self.assertEqual(sent.get_method(), "DELETE")
            self.assertEqual(sent.full_url, "http://localhost:9988/sessions/review-session")

    def test_approve_restores_pending_draft_after_github_client_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as control, tempfile.TemporaryDirectory() as state:
            environment = self.env(control, state)
            token = self.gate_with_draft(control, state)
            head = subprocess.CompletedProcess([], 0, json.dumps({"headRefOid": HEAD, "state": "OPEN"}), "")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                approvals.subprocess, "run", return_value=head
            ), mock.patch.object(approvals, "pull_request_anchors", return_value={"src/auth.py": ({42}, set())}), mock.patch.object(
                approvals, "post_review", return_value=(1, True)
            ):
                self.assertEqual(approvals.main(["approve", "--pr", PR]), 1)
            record = json.loads((Path(control) / "review-authorizations.json").read_text(encoding="utf-8"))[token]
            self.assertFalse(record["consumed"])

    def test_approve_rejects_illegal_anchor_without_consuming_publication_token(self) -> None:
        with tempfile.TemporaryDirectory() as control, tempfile.TemporaryDirectory() as state:
            environment = self.env(control, state)
            token = self.gate_with_draft(control, state)
            head = subprocess.CompletedProcess([], 0, json.dumps({"headRefOid": HEAD, "state": "OPEN"}), "")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                approvals.subprocess, "run", return_value=head
            ), mock.patch.object(approvals, "pull_request_anchors", return_value={"src/auth.py": ({43}, set())}), mock.patch.object(
                approvals, "post_review"
            ) as post:
                self.assertEqual(approvals.main(["approve", "--pr", PR]), review_safety.SAFETY_EXIT_CODE)
            post.assert_not_called()
            records = json.loads((Path(control) / "review-authorizations.json").read_text(encoding="utf-8"))
            self.assertFalse(records[token]["consumed"])

    def test_approve_skips_all_duplicate_inline_findings_without_consuming_gate(self) -> None:
        with tempfile.TemporaryDirectory() as control, tempfile.TemporaryDirectory() as state:
            environment = self.env(control, state)
            token = self.gate_with_draft(control, state)
            head = subprocess.CompletedProcess([], 0, json.dumps({"headRefOid": HEAD, "state": "OPEN"}), "")
            fingerprint = review_safety.comment_fingerprint("src/auth.py", 42, REVIEW["comments"][0]["body"])
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                approvals.subprocess, "run", return_value=head
            ), mock.patch.object(approvals, "pull_request_anchors", return_value={"src/auth.py": ({42}, set())}), mock.patch.object(
                approvals, "posted_fingerprints", return_value={fingerprint}
            ), mock.patch.object(approvals, "post_review") as post, mock.patch("sys.stdout") as output:
                self.assertEqual(approvals.main(["approve", "--pr", PR]), 0)
            post.assert_not_called()
            self.assertIn("Every finding was already posted on this pull request; nothing new to publish.", "".join(call.args[0] for call in output.write.call_args_list))
            record = json.loads((Path(control) / "review-authorizations.json").read_text(encoding="utf-8"))[token]
            self.assertFalse(record["consumed"])
    def test_approve_terminates_when_direct_reviewer_is_removed(self) -> None:
        with tempfile.TemporaryDirectory() as control, tempfile.TemporaryDirectory() as state:
            environment = self.env(control, state)
            token = self.gate_with_draft(control, state, direct_reviewer="brett")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                approvals.subprocess,
                "run",
                side_effect=[
                    subprocess.CompletedProcess([], 0, json.dumps({"headRefOid": HEAD, "state": "OPEN"}), ""),
                    subprocess.CompletedProcess([], 0, '{"users": [], "teams": []}', ""),
                ],
            ), mock.patch.object(approvals, "post_review") as post:
                self.assertEqual(approvals.main(["approve", "--pr", PR]), review_safety.SAFETY_EXIT_CODE)
            post.assert_not_called()
            record = json.loads((Path(control) / "review-authorizations.json").read_text(encoding="utf-8"))[token]
            self.assertEqual(record["terminal_reason"], "direct-reviewer-removed")
    def test_approve_stale_head_terminates_gate_without_post(self) -> None:
        with tempfile.TemporaryDirectory() as control, tempfile.TemporaryDirectory() as state:
            environment = self.env(control, state)
            token = self.gate_with_draft(control, state, session_name="review-session")
            response = mock.MagicMock()
            response.__enter__.return_value = response
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                approvals.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, json.dumps({"headRefOid": "new-head", "state": "OPEN"}), ""),
            ), mock.patch.object(approvals, "post_review") as post, mock.patch.object(
                approvals.request, "urlopen", return_value=response
            ) as urlopen:
                self.assertEqual(approvals.main(["approve", "--pr", PR]), review_safety.SAFETY_EXIT_CODE)
            post.assert_not_called()
            record = json.loads((Path(control) / "review-authorizations.json").read_text(encoding="utf-8"))[token]
            self.assertTrue(record["consumed"])
            self.assertEqual(record["terminal_reason"], "head-changed")
            sent = urlopen.call_args.args[0]
            self.assertEqual(sent.get_method(), "DELETE")
            self.assertTrue(sent.full_url.endswith("/sessions/review-session"))

    def test_approve_closed_pr_terminates_gate(self) -> None:
        with tempfile.TemporaryDirectory() as control, tempfile.TemporaryDirectory() as state:
            environment = self.env(control, state)
            token = self.gate_with_draft(control, state)
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                approvals.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, json.dumps({"headRefOid": HEAD, "state": "CLOSED"}), ""),
            ), mock.patch.object(approvals, "post_review") as post:
                self.assertEqual(approvals.main(["approve", "--pr", PR]), review_safety.SAFETY_EXIT_CODE)
            post.assert_not_called()
            record = json.loads((Path(control) / "review-authorizations.json").read_text(encoding="utf-8"))[token]
            self.assertEqual(record["terminal_reason"], "pr-closed")

    def test_decline_closes_pending_gate(self) -> None:
        with tempfile.TemporaryDirectory() as control, tempfile.TemporaryDirectory() as state:
            environment = self.env(control, state)
            token = self.gate_with_draft(control, state)
            with mock.patch.dict(os.environ, environment, clear=True):
                self.assertEqual(approvals.main(["decline", "--pr", PR]), 0)
            record = json.loads((Path(control) / "review-authorizations.json").read_text(encoding="utf-8"))[token]
            self.assertTrue(record["consumed"])
            self.assertEqual(record["terminal_reason"], "declined")

    def test_show_renders_full_stored_draft(self) -> None:
        with tempfile.TemporaryDirectory() as control, tempfile.TemporaryDirectory() as state:
            environment = self.env(control, state)
            self.gate_with_draft(control, state)
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch("sys.stdout") as output:
                self.assertEqual(approvals.main(["show", "--pr", PR]), 0)
            rendered = "".join(call.args[0] for call in output.write.call_args_list)
            self.assertIn("GitHub review approval requested", rendered)
            self.assertIn("Check this boundary.", rendered)
            self.assertIn(review_safety.review_digest(REVIEW), rendered)
            self.assertIn(f"task cao:review:approve -- --pr {PR}", rendered)


if __name__ == "__main__":
    unittest.main()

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
import publish_review  # noqa: E402
import request_review_approval  # noqa: E402
import review_safety  # noqa: E402
import pr_diff  # noqa: E402

PR = "https://github.com/Acme/Widgets/pull/007"
CANONICAL = "https://github.com/acme/widgets/pull/7"
HEAD = "head-seven"
REVIEW = {
    "event": "COMMENT",
    "body": "Inline findings.",
    "commit_id": HEAD,
    "comments": [{"path": "src/auth.py", "line": 42, "side": "RIGHT", "body": "Check this boundary."}],
}


class ReviewSafetyCaoTests(unittest.TestCase):
    def setUp(self) -> None:
        self._cao_fixture = tempfile.TemporaryDirectory()
        self.cao_fixture_root = Path(self._cao_fixture.name)
        self.cao_dotenv = self.cao_fixture_root / ".env"
        self.cao_dotenv.write_text("PR_WATCH_REPOSITORY=acme/widgets\n", encoding="utf-8")
        self._cao_root_patch = mock.patch.object(review_safety, "cao_root", return_value=self.cao_fixture_root)
        self._cao_root_patch.start()
        self._posted_fingerprints_patch = mock.patch.object(publish_review, "posted_fingerprints", return_value=set())
        self._posted_fingerprints_patch.start()

    def tearDown(self) -> None:
        self._posted_fingerprints_patch.stop()
        self._cao_root_patch.stop()
        self._cao_fixture.cleanup()
    def env(self, control: str, state: str | None = None, **values: str) -> dict[str, str]:
        result = {"PR_WATCH_CONTROL_DIR": control, **values}
        if state is not None:
            result["PR_WATCH_REVIEW_STATE_DIR"] = state
        return result

    def gate(
        self,
        control: str,
        *,
        post_mode: str = "approval",
        head: str = HEAD,
        direct_reviewer: str = "",
        **values: str,
    ) -> str:
        return review_safety.reserve_dispatch_and_issue_authorization(
            CANONICAL,
            "repository:acme/widgets",
            direct_reviewer=direct_reviewer,
            post_mode=post_mode,
            head_oid=head,
            now=100,
            env=self.env(control, PR_WATCH_REPOSITORY="acme/widgets", **values),
        )

    def request(
        self,
        control: str,
        state: str,
        token: str,
        review: object = REVIEW,
        direct_reviewer: str = "",
    ) -> dict[str, str]:
        environment = self.env(control, state, PR_WATCH_REPOSITORY="acme/widgets")
        with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
            request_review_approval.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, "", ""),
        ):
            return request_review_approval.send_request(
                CANONICAL,
                HEAD,
                review,
                token=token,
                direct_reviewer=direct_reviewer,
            )

    def test_authorization_file_resolves_same_token_as_direct_input(self) -> None:
        token = "authorization-token"
        with tempfile.TemporaryDirectory() as directory:
            authorization = Path(directory) / "authorization"
            authorization.write_text(f"  {token}  \n", encoding="utf-8")
            publish_file = publish_review.parse_args(["--authorization-file", str(authorization), "--pr", PR])
            publish_direct = publish_review.parse_args(["--authorization", token, "--pr", PR])
            approval_file = request_review_approval.parse_args(
                ["--authorization-file", str(authorization), "--pr", PR, "--head-oid", HEAD, "--review-file", "review.json"]
            )
            approval_direct = request_review_approval.parse_args(
                ["--authorization", token, "--pr", PR, "--head-oid", HEAD, "--review-file", "review.json"]
            )
        self.assertIn("--authorization-file PATH", publish_review.USAGE)
        self.assertIn("--authorization-file PATH", request_review_approval.USAGE)
        self.assertEqual(publish_file, publish_direct)
        self.assertEqual(approval_file, approval_direct)

    def test_authorization_sources_are_mutually_exclusive(self) -> None:
        token = "authorization-token"
        with tempfile.TemporaryDirectory() as directory:
            authorization = Path(directory) / "authorization"
            authorization.write_text(f"{token}\n", encoding="utf-8")
            cases = (
                (
                    publish_review.parse_args,
                    ["--authorization", token, "--authorization-file", str(authorization), "--pr", PR],
                ),
                (
                    request_review_approval.parse_args,
                    [
                        "--authorization",
                        token,
                        "--authorization-file",
                        str(authorization),
                        "--pr",
                        PR,
                        "--head-oid",
                        HEAD,
                        "--review-file",
                        "review.json",
                    ],
                ),
            )
            for parser, argv in cases:
                with self.subTest(parser=parser), self.assertRaisesRegex(review_safety.SafetyError, "only one"):
                    parser(argv)

    def test_invalid_authorization_files_fail_before_github_operations(self) -> None:
        token = "authorization-token"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            missing = root / "missing"
            directory_path = root / "directory"
            directory_path.mkdir()
            empty = root / "empty"
            empty.write_text("", encoding="utf-8")
            whitespace = root / "whitespace"
            whitespace.write_text(" \t\n", encoding="utf-8")
            multiline = root / "multiline"
            multiline.write_text(f"{token}\nsecond-token\n", encoding="utf-8")
            spaced = root / "spaced"
            spaced.write_text(f"{token} second-token\n", encoding="utf-8")
            invalid_utf8 = root / "invalid-utf8"
            invalid_utf8.write_bytes(b"\xff")
            paths = (missing, directory_path, empty, whitespace, multiline, spaced, invalid_utf8)
            for path in paths:
                for module, argv in (
                    (
                        publish_review,
                        ["--authorization-file", str(path), "--pr", PR, "--review-file", "review.json"],
                    ),
                    (
                        request_review_approval,
                        [
                            "--authorization-file",
                            str(path),
                            "--pr",
                            PR,
                            "--head-oid",
                            HEAD,
                            "--review-file",
                            "review.json",
                        ],
                    ),
                ):
                    with self.subTest(path=path.name, module=module.__name__), self.assertRaises(review_safety.SafetyError):
                        module.parse_args(argv)
            for module, argv in (
                (
                    publish_review,
                    ["--authorization-file", str(missing), "--pr", PR, "--review-file", "review.json"],
                ),
                (
                    request_review_approval,
                    [
                        "--authorization-file",
                        str(missing),
                        "--pr",
                        PR,
                        "--head-oid",
                        HEAD,
                        "--review-file",
                        "review.json",
                    ],
                ),
            ):
                with mock.patch.object(module.subprocess, "run") as run, mock.patch("sys.stderr"):
                    self.assertEqual(module.main(argv), review_safety.SAFETY_EXIT_CODE)
                run.assert_not_called()
            unreadable = root / "unreadable"
            unreadable.write_text(f"{token}\n", encoding="utf-8")
            with mock.patch.object(Path, "read_text", side_effect=OSError("permission denied")):
                for module, argv in (
                    (
                        publish_review,
                        ["--authorization-file", str(unreadable), "--pr", PR, "--review-file", "review.json"],
                    ),
                    (
                        request_review_approval,
                        [
                            "--authorization-file",
                            str(unreadable),
                            "--pr",
                            PR,
                            "--head-oid",
                            HEAD,
                            "--review-file",
                            "review.json",
                        ],
                    ),
                ):
                    with self.subTest(path="unreadable", module=module.__name__), self.assertRaises(review_safety.SafetyError):
                        module.parse_args(argv)

    def test_approval_authorization_has_no_expiry_and_activation_is_single_use(self) -> None:
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as state:
            environment = self.env(directory, PR_WATCH_REPOSITORY="acme/widgets")
            token = self.gate(directory)
            review_safety.bind_gate_session(token, "cao-review-acme-widgets-7-head-seven", env=environment)
            record = review_safety.read_authorization(token, env=environment)
            self.assertIsNone(record["expires_at"])
            self.assertTrue(record["inline_comments"])
            self.assertEqual(record["session_name"], "cao-review-acme-widgets-7-head-seven")
            self.request(directory, state, token)
            auto = review_safety.activate_gate_authorization(
                token,
                CANONICAL,
                head_oid=HEAD,
                review=REVIEW,
                now=100,
                env=environment,
            )
            self.assertTrue(review_safety.read_authorization(auto, env=environment)["inline_comments"])
            self.assertEqual(review_safety.consume_authorization(auto, CANONICAL, now=101, env=environment), "repository:acme/widgets")
            with self.assertRaisesRegex(review_safety.SafetyError, "already-consumed"):
                review_safety.read_authorization(token, env=environment)
            with self.assertRaisesRegex(review_safety.SafetyError, "already-consumed"):
                review_safety.consume_authorization(auto, CANONICAL, now=102, env=environment)

    def test_hourly_budget_and_emergency_latch_are_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            environment = self.env(directory, PR_WATCH_REPOSITORY="acme/widgets")
            marker = review_safety.emergency_marker(environment)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(json.dumps({"activated_at": "2026-08-04T16:00:00Z"}), encoding="utf-8")
            self.assertTrue(review_safety.emergency_active(environment))
            with self.assertRaisesRegex(review_safety.SafetyError, "Emergency stop"):
                review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", now=100, env=environment)
            marker.unlink()
            review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", now=100, env=environment)
            with self.assertRaises(review_safety.RateLimitError):
                review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", now=3_699, env=environment)
            review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", now=3_700, env=environment)
    def test_malformed_or_non_object_budget_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            environment = self.env(directory, PR_WATCH_REPOSITORY="acme/widgets")
            budget = Path(directory) / "review-dispatch-budget.json"
            budget.write_text("{not-json", encoding="utf-8")
            with self.assertRaisesRegex(review_safety.SafetyError, "budget"):
                review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", now=100, env=environment)
            self.assertEqual(budget.read_text(encoding="utf-8"), "{not-json")
            budget.write_text("[]", encoding="utf-8")
            with self.assertRaisesRegex(review_safety.SafetyError, "budget"):
                review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", now=100, env=environment)
            self.assertEqual(budget.read_text(encoding="utf-8"), "[]")
            for invalid in ({}, {"last_reserved_at": None}, {"last_reserved_at": float("nan")}, {"last_reserved_at": float("-inf")}):
                budget.write_text(json.dumps(invalid), encoding="utf-8")
                with self.assertRaisesRegex(review_safety.SafetyError, "timestamp"):
                    review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", now=100, env=environment)


    def test_inline_policy_accepts_approval_with_non_blocking_comments(self) -> None:
        approval = {
            "event": "APPROVE",
            "body": "Two non-blocking things worth a look.",
            "commit_id": HEAD,
            "comments": [
                {"path": "src/auth.py", "line": 42, "side": "RIGHT", "body": "Check this boundary."},
                {"path": "src/auth.py", "line": 43, "side": "RIGHT", "body": "Check this fallback."},
            ],
        }
        self.assertEqual(review_safety.canonical_review(approval, inline_comments=True), approval)
        with self.assertRaisesRegex(review_safety.SafetyError, "Comment reviews require a body"):
            review_safety.canonical_review({**approval, "event": "COMMENT", "body": ""}, inline_comments=True)
        with self.assertRaisesRegex(review_safety.SafetyError, "Inline-enabled comment reviews require inline comments"):
            review_safety.canonical_review({**approval, "event": "COMMENT", "comments": []}, inline_comments=True)

    def test_approval_request_accepts_anchored_inline_approval(self) -> None:
        review = {
            "event": "APPROVE",
            "body": "Two non-blocking things worth a look.",
            "commit_id": HEAD,
            "comments": [
                {"path": "src/auth.py", "line": 42, "side": "RIGHT", "body": "Check this boundary."},
                {"path": "src/auth.py", "line": 43, "side": "RIGHT", "body": "Check this fallback."},
            ],
        }
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as state:
            self.request(directory, state, self.gate(directory), review)

    def test_patch_anchors_and_numbered_rendering_agree(self) -> None:
        patch = """@@ -10,3 +10,4 @@ def f():
 context_one()
-removed()
+added()
 context_two()
@@ -30 +31 @@ def g():
-old()
+new()
"""
        right, left = pr_diff.patch_anchors(patch)
        self.assertEqual(right, {10, 11, 12, 31})
        self.assertEqual(left, {10, 11, 12, 30})
        rendered = pr_diff.render_numbered_patch("src/example.py", patch)
        self.assertIn("__new hunk__", rendered)
        self.assertIn("__old hunk__", rendered)
        rendered_right = {
            int(line.split(" ", 1)[0])
            for line in rendered.splitlines()
            if line and line[0].isdigit()
        }
        self.assertEqual(rendered_right, right)

    def test_addition_only_hunks_omit_old_section(self) -> None:
        rendered = pr_diff.render_numbered_patch("src/added.py", "@@ -1,2 +1,3 @@\n context\n+added\n context_two\n")
        self.assertIn("__new hunk__", rendered)
        self.assertNotIn("__old hunk__", rendered)

    def test_patch_anchors_preserve_literal_plus_and_minus_prefixes(self) -> None:
        patch = "@@ -1 +1 @@\n---literal\n+++literal\n"
        self.assertEqual(pr_diff.patch_anchors(patch), ({1}, {1}))
        rendered = pr_diff.render_numbered_patch("src/literal.py", patch)
        self.assertIn("1 +++literal", rendered)
        self.assertIn("---literal", rendered)

    def test_changed_files_flattens_slurped_pages(self) -> None:
        response = subprocess.CompletedProcess([], 0, json.dumps([[{"filename": "one.py"}], [{"filename": "two.py"}]]), "")
        with mock.patch.object(pr_diff.subprocess, "run", return_value=response) as run:
            self.assertEqual(pr_diff.changed_files(PR), [{"filename": "one.py"}, {"filename": "two.py"}])
        self.assertEqual(run.call_args.args[0], ["gh", "api", "--paginate", "--slurp", "repos/acme/widgets/pulls/7/files"])

    def test_patch_anchors_handle_addition_deletion_multiple_hunks_and_binary_files(self) -> None:
        self.assertEqual(pr_diff.patch_anchors("@@ -1,0 +1,2 @@\n+one\n+two\n"), ({1, 2}, set()))
        self.assertEqual(pr_diff.patch_anchors("@@ -7,2 +7,0 @@\n-old\n-gone\n"), (set(), {7, 8}))
        anchors = {"added.py": ({1, 2}, set()), "deleted.py": (set(), {7, 8}), "binary.dat": (set(), set())}
        review_safety.validate_anchors({"comments": [{"path": "deleted.py", "line": 8, "side": "LEFT"}]}, anchors)
        for comment, message in (
            ({"path": "deleted.py", "line": 8, "side": "RIGHT"}, "deleted.py:8 RIGHT"),
            ({"path": "binary.dat", "line": 1, "side": "RIGHT"}, "binary.dat:1 RIGHT"),
            ({"path": "missing.py", "line": 1, "side": "RIGHT"}, "not changed"),
        ):
            with self.subTest(comment=comment), self.assertRaisesRegex(review_safety.SafetyError, message):
                review_safety.validate_anchors({"comments": [comment]}, anchors)

    def test_auto_publish_rejects_unanchored_inline_draft(self) -> None:
        review = {"event": "COMMENT", "body": "A finding.", "commit_id": HEAD, "comments": []}
        with tempfile.TemporaryDirectory() as directory:
            environment = self.env(directory, PR_WATCH_REPOSITORY="acme/widgets")
            token = self.gate(directory, post_mode="auto")
            draft = Path(directory) / "review.json"
            draft.write_text(json.dumps(review), encoding="utf-8")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(publish_review.subprocess, "run") as run:
                self.assertEqual(
                    publish_review.main(["--authorization", token, "--pr", PR, "--review-file", str(draft)]),
                    review_safety.SAFETY_EXIT_CODE,
                )
            run.assert_not_called()

    def test_publish_rejects_illegal_anchor_without_consuming_authorization(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            environment = self.env(directory, PR_WATCH_REPOSITORY="acme/widgets")
            token = self.gate(directory, post_mode="auto", head=HEAD)
            draft = Path(directory) / "review.json"
            draft.write_text(json.dumps(REVIEW), encoding="utf-8")
            head = subprocess.CompletedProcess([], 0, json.dumps({"headRefOid": HEAD, "state": "OPEN"}), "")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                publish_review.subprocess, "run", return_value=head
            ), mock.patch.object(publish_review, "pull_request_anchors", return_value={"src/auth.py": ({43}, set())}), mock.patch.object(
                publish_review, "post_review"
            ) as post:
                self.assertEqual(
                    publish_review.main(["--authorization", token, "--pr", PR, "--review-file", str(draft)]),
                    review_safety.SAFETY_EXIT_CODE,
                )
            post.assert_not_called()
            self.assertFalse(review_safety.read_authorization(token, env=environment)["consumed"])

    def test_comment_fingerprints_and_markers_deduplicate_posted_findings(self) -> None:
        prefix = "The boundary is missing a guard before the request reaches the service. " * 2
        first = review_safety.comment_fingerprint("src/auth.py", 42, prefix + "Explain the retry consequence.")
        self.assertEqual(first, review_safety.comment_fingerprint("src/auth.py", 42, "  " + prefix + "Different trailing wording."))
        self.assertNotEqual(first, review_safety.comment_fingerprint("src/auth.py", 43, "Check this boundary. Extra wording."))
        self.assertNotEqual(first, review_safety.comment_fingerprint("src/auth.py", 42, "A materially different finding."))
        marked = review_safety.deduplicate_review_comments(REVIEW, set())
        self.assertRegex(marked["comments"][0]["body"], r"<!-- pr-watch-dedup: [a-f0-9]{12} -->$")
        marked_fingerprint = review_safety.comment_fingerprint("src/auth.py", 42, REVIEW["comments"][0]["body"])
        response = subprocess.CompletedProcess([], 0, json.dumps([[{"body": marked["comments"][0]["body"]}], [{"body": "no marker"}]]), "")
        with mock.patch.object(review_safety.subprocess, "run", return_value=response):
            self.assertEqual(review_safety.posted_fingerprints(PR), {marked_fingerprint})

    def test_publish_skips_all_duplicate_inline_findings_without_consuming_token(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            environment = self.env(directory, PR_WATCH_REPOSITORY="acme/widgets")
            token = self.gate(directory, post_mode="auto", head=HEAD)
            draft = Path(directory) / "review.json"
            draft.write_text(json.dumps(REVIEW), encoding="utf-8")
            head = subprocess.CompletedProcess([], 0, json.dumps({"headRefOid": HEAD, "state": "OPEN"}), "")
            fingerprint = review_safety.comment_fingerprint("src/auth.py", 42, REVIEW["comments"][0]["body"])
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                publish_review.subprocess, "run", return_value=head
            ), mock.patch.object(publish_review, "pull_request_anchors", return_value={"src/auth.py": ({42}, set())}), mock.patch.object(
                publish_review, "posted_fingerprints", return_value={fingerprint}
            ), mock.patch.object(publish_review, "post_review") as post, mock.patch("sys.stdout") as output:
                self.assertEqual(publish_review.main(["--authorization", token, "--pr", PR, "--review-file", str(draft)]), 0)
            post.assert_not_called()
            self.assertIn("Every finding was already posted on this pull request; nothing new to publish.", "".join(call.args[0] for call in output.write.call_args_list))
            self.assertFalse(review_safety.read_authorization(token, env=environment)["consumed"])

    def test_scope_is_rechecked_at_publication(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            scoped = self.env(directory, PR_WATCH_REPOSITORY="acme/widgets")
            token = review_safety.reserve_dispatch_and_issue_authorization(CANONICAL, "repository:acme/widgets", now=100, env=scoped)
            self.assertTrue(self.cao_dotenv.is_file())
            self.assertEqual(self.cao_dotenv.read_text(encoding="utf-8"), "PR_WATCH_REPOSITORY=acme/widgets\n")
            self.cao_dotenv.write_text("PR_WATCH_REPOSITORY=evil/widgets\n", encoding="utf-8")
            changed = self.env(directory)
            with self.assertRaisesRegex(review_safety.SafetyError, "configured repository scope"):
                review_safety.consume_authorization(token, CANONICAL, now=101, env=changed)

    def test_request_stages_revisions_and_is_idempotent_for_same_draft(self) -> None:
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as state:
            token = self.gate(directory)
            first = self.request(directory, state, token)
            second = self.request(directory, state, token)
            self.assertEqual(first["reused"], "false")
            self.assertEqual(second["reused"], "true")
            different = {**REVIEW, "comments": [{**REVIEW["comments"][0], "line": 43}]}
            revised = self.request(directory, state, token, different)
            self.assertEqual(revised["revision"], "2")
            events = (Path(state) / "events.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(events), 2)
            record = json.loads((Path(directory) / "review-authorizations.json").read_text(encoding="utf-8"))[token]
            self.assertEqual(record["review"], review_safety.canonical_review(different))
            self.assertEqual([item["digest"] for item in record["review_revisions"]], [review_safety.review_digest(REVIEW), review_safety.review_digest(different)])
            environment = self.env(directory, PR_WATCH_REPOSITORY="acme/widgets")
            fresh = review_safety.activate_gate_authorization(token, CANONICAL, head_oid=HEAD, review=REVIEW, env=environment)
            self.assertEqual(review_safety.read_authorization(fresh, env=environment)["review"], review_safety.canonical_review(REVIEW))

    def test_activation_requires_review_head_digest_and_direct_reviewer_bindings(self) -> None:
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as state:
            token = self.gate(directory, direct_reviewer="Brett")
            self.request(directory, state, token, direct_reviewer="brett")
            environment = self.env(directory, PR_WATCH_REPOSITORY="acme/widgets")
            with self.assertRaisesRegex(review_safety.SafetyError, "different PR head"):
                review_safety.activate_gate_authorization(token, CANONICAL, head_oid="other", review=REVIEW, direct_reviewer="brett", env=environment)
            with self.assertRaisesRegex(review_safety.SafetyError, "different direct reviewer"):
                review_safety.activate_gate_authorization(token, CANONICAL, head_oid=HEAD, review=REVIEW, direct_reviewer="someone", env=environment)
            tampered = {**REVIEW, "body": "tampered"}
            with self.assertRaisesRegex(review_safety.SafetyError, "authorized review draft"):
                review_safety.activate_gate_authorization(token, CANONICAL, head_oid=HEAD, review=tampered, direct_reviewer="brett", env=environment)
            fresh = review_safety.activate_gate_authorization(token, CANONICAL, head_oid=HEAD, review=REVIEW, direct_reviewer="brett", now=101, env=environment)
            self.assertEqual(review_safety.read_authorization(fresh, env=environment)["post_mode"], "auto")
            with self.assertRaises(review_safety.SafetyError):
                review_safety.gate_record(token, env=environment)

    def test_terminate_gate_closes_approval_and_blocks_re_request(self) -> None:
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as state:
            token = self.gate(directory)
            self.request(directory, state, token)
            environment = self.env(directory, state, PR_WATCH_REPOSITORY="acme/widgets")
            review_safety.terminate_gate(token, reason="declined", now=101, env=environment)
            raw = json.loads((Path(directory) / "review-authorizations.json").read_text(encoding="utf-8"))
            self.assertTrue(raw[token]["consumed"])
            self.assertEqual(raw[token]["terminal_reason"], "declined")
            with mock.patch.dict(os.environ, environment, clear=True):
                with self.assertRaisesRegex(review_safety.SafetyError, "already-consumed"):
                    request_review_approval.send_request(CANONICAL, HEAD, REVIEW, token=token)
    def test_auto_publication_posts_pinned_review_and_consumes_token(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            environment = self.env(directory, PR_WATCH_REPOSITORY="acme/widgets")
            token = self.gate(directory, post_mode="auto", head=HEAD)
            draft = Path(directory) / "review.json"
            draft.write_text(json.dumps(REVIEW), encoding="utf-8")
            head = subprocess.CompletedProcess([], 0, json.dumps({"headRefOid": HEAD, "state": "OPEN"}), "")
            posted = subprocess.CompletedProcess([], 0, "", "")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(review_safety.time, "time", return_value=101), mock.patch.object(
                publish_review.subprocess, "run", side_effect=[head, posted]
            ) as run, mock.patch.object(publish_review, "pull_request_anchors", return_value={"src/auth.py": ({42}, set())}):
                self.assertEqual(
                    publish_review.main(["--authorization", token, "--pr", PR, "--review-file", str(draft)]),
                    0,
                )
            self.assertEqual(run.call_args_list[-1].args[0], ["gh", "api", "--method", "POST", "repos/acme/widgets/pulls/7/reviews", "--input", "-"])
            self.assertEqual(
                json.loads(run.call_args_list[-1].kwargs["input"]),
                review_safety.deduplicate_review_comments(review_safety.canonical_review(REVIEW), set()),
            )
            with self.assertRaises(review_safety.SafetyError):
                review_safety.read_authorization(token, env=environment)

    def test_publish_restores_token_after_github_client_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            environment = self.env(directory, PR_WATCH_REPOSITORY="acme/widgets")
            token = self.gate(directory, post_mode="auto", head=HEAD)
            draft = Path(directory) / "review.json"
            draft.write_text(json.dumps(REVIEW), encoding="utf-8")
            head = subprocess.CompletedProcess([], 0, json.dumps({"headRefOid": HEAD, "state": "OPEN"}), "")
            rejected = subprocess.CompletedProcess([], 1, "", "gh: Unprocessable Entity (HTTP 422)\n")
            posted = subprocess.CompletedProcess([], 0, "", "")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                review_safety.time, "time", return_value=101
            ), mock.patch.object(
                publish_review.subprocess, "run", side_effect=[head, rejected, head, posted]
            ), mock.patch.object(publish_review, "pull_request_anchors", return_value={"src/auth.py": ({42}, set())}):
                self.assertEqual(publish_review.main(["--authorization", token, "--pr", PR, "--review-file", str(draft)]), 1)
                self.assertFalse(review_safety.read_authorization(token, env=environment)["consumed"])
                self.assertEqual(publish_review.main(["--authorization", token, "--pr", PR, "--review-file", str(draft)]), 0)
            with self.assertRaises(review_safety.SafetyError):
                review_safety.read_authorization(token, env=environment)

    def test_publish_keeps_token_consumed_after_ambiguous_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            environment = self.env(directory, PR_WATCH_REPOSITORY="acme/widgets")
            token = self.gate(directory, post_mode="auto", head=HEAD)
            draft = Path(directory) / "review.json"
            draft.write_text(json.dumps(REVIEW), encoding="utf-8")
            head = subprocess.CompletedProcess([], 0, json.dumps({"headRefOid": HEAD, "state": "OPEN"}), "")
            failed = subprocess.CompletedProcess([], 1, "", "gh: internal server error (HTTP 500)\n")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                review_safety.time, "time", return_value=101
            ), mock.patch.object(publish_review.subprocess, "run", side_effect=[head, failed]), mock.patch.object(
                publish_review, "pull_request_anchors", return_value={"src/auth.py": ({42}, set())}
            ):
                self.assertEqual(publish_review.main(["--authorization", token, "--pr", PR, "--review-file", str(draft)]), 1)
            with self.assertRaises(review_safety.SafetyError):
                review_safety.read_authorization(token, env=environment)

    def test_publish_keeps_token_consumed_after_success_with_http_status_text(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            environment = self.env(directory, PR_WATCH_REPOSITORY="acme/widgets")
            token = self.gate(directory, post_mode="auto", head=HEAD)
            draft = Path(directory) / "review.json"
            draft.write_text(json.dumps(REVIEW), encoding="utf-8")
            head = subprocess.CompletedProcess([], 0, json.dumps({"headRefOid": HEAD, "state": "OPEN"}), "")
            posted = subprocess.CompletedProcess([], 0, "", "warning mentions HTTP 422\n")
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
                review_safety.time, "time", return_value=101
            ), mock.patch.object(publish_review.subprocess, "run", side_effect=[head, posted]), mock.patch.object(
                publish_review, "pull_request_anchors", return_value={"src/auth.py": ({42}, set())}
            ):
                self.assertEqual(publish_review.main(["--authorization", token, "--pr", PR, "--review-file", str(draft)]), 0)
            with self.assertRaises(review_safety.SafetyError):
                review_safety.read_authorization(token, env=environment)

    def test_publish_rejects_approval_gate_and_requires_local_cli(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            environment = self.env(directory, PR_WATCH_REPOSITORY="acme/widgets")
            token = self.gate(directory)
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(publish_review.subprocess, "run") as run:
                self.assertEqual(
                    publish_review.main(["--authorization", token, "--pr", PR]),
                    review_safety.SAFETY_EXIT_CODE,
                )
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import hashlib
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import dispatch_review  # noqa: E402
import dispatch_babysit  # noqa: E402
import status_review_requests as status_script  # noqa: E402
import watch_owned_prs  # noqa: E402
import watch_review_requests  # noqa: E402
import watcher_runtime  # noqa: E402


class DispatchReviewTests(unittest.TestCase):
    def test_parse_args_reports_help_unknown_and_missing_values(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            with contextlib.redirect_stdout(io.StringIO()) as stdout:
                values, code = dispatch_review.parse_args(["--help"])
            self.assertIsNone(values)
            self.assertEqual(code, 0)
            self.assertIn("Usage:", stdout.getvalue())

            for argv in (["--wat"], ["--pr"]):
                with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()):
                    values, code = dispatch_review.parse_args(list(argv))
                    self.assertIsNone(values)
                    self.assertEqual(code, 2)

    def test_cli_instruction_sources_replace_each_other(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"PR_WATCH_INSTRUCTIONS": "environment", "PR_WATCH_INSTRUCTIONS_FILE": "old.txt"},
            clear=True,
        ):
            values, code = dispatch_review.parse_args(["--instructions", "cli"])
            assert values is not None
            self.assertEqual(code, 0)
            self.assertEqual(values["instructions"], "cli")
            self.assertEqual(values["instructions_file"], "")

            values, code = dispatch_review.parse_args(["--instructions-file", "new.txt"])
            assert values is not None
            self.assertEqual(code, 0)
            self.assertEqual(values["instructions"], "")
            self.assertEqual(values["instructions_file"], "new.txt")

    def test_post_mode_defaults_and_cli_overrides_environment(self) -> None:
        with mock.patch.dict(
            os.environ, {"PR_WATCH_REVIEW_POST_MODE": "mail"}, clear=True
        ):
            values, code = dispatch_review.parse_args([])
            assert values is not None
            self.assertEqual(code, 0)
            self.assertEqual(values["post_mode"], "mail")
            values, code = dispatch_review.parse_args(["--post-mode", "auto"])
            assert values is not None
            self.assertEqual(code, 0)
            self.assertEqual(values["post_mode"], "auto")

    def test_main_rejects_conflicting_sources_and_partial_pushover(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            with mock.patch.dict(
                os.environ,
                {
                    "PR_WATCH_PR_URL": "https://github.com/acme/widgets/pull/1",
                    "PR_WATCH_INSTRUCTIONS": "one",
                    "PR_WATCH_INSTRUCTIONS_FILE": "two",
                },
                clear=True,
            ):
                self.assertEqual(dispatch_review.main([]), 2)

            with mock.patch.dict(
                os.environ,
                {
                    "PR_WATCH_PR_URL": "https://github.com/acme/widgets/pull/1",
                    "PUSHOVER_TOKEN": "token",
                },
                clear=True,
            ):
                self.assertEqual(dispatch_review.main([]), 2)

    def test_jq_alternative_and_raw_text_cover_result_shapes(self) -> None:
        value = {"result": {"workflowId": "workflow-1"}, "false_value": False}
        self.assertEqual(
            dispatch_review.jq_alternative(
                value,
                [("missing",), ("false_value",), ("result", "workflowId")],
            ),
            "workflow-1",
        )
        self.assertEqual(dispatch_review.jq_alternative(value, [("result", "missing")]), "")
        cases = [
            (None, ""),
            (True, "true"),
            (False, "false"),
            ({"a": 1}, '{"a":1}'),
            ([1, 2], "[1,2]"),
            (7, "7"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(dispatch_review.value_as_raw_text(raw), expected)

    def test_successful_dispatch_records_completion_identity(self) -> None:
        def fake_run(command, *args, **kwargs):  # type: ignore[no-untyped-def]
            if command[:2] == ["gc", "sling"]:
                return subprocess.CompletedProcess(
                    command, 0, '{"ok":true,"success":true,"workflow_id":"workflow-1"}', ""
                )
            return subprocess.CompletedProcess(command, 0, "", "")

        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
            os.environ, {"GC_CITY": directory}, clear=True
        ), mock.patch("dispatch_review.compose_instructions", side_effect=lambda text, _voice: text), mock.patch(
            "dispatch_review.reserve_dispatch_and_issue_authorization", return_value="authorization-token"
        ), mock.patch("dispatch_review.subprocess.run", side_effect=fake_run):
            self.assertEqual(
                dispatch_review.main(
                    [
                        "--pr",
                        "https://github.com/acme/widgets/pull/1",
                        "--repo",
                        "acme/widgets",
                        "--head-oid",
                        "head-1",
                        "--direct-reviewer",
                        "BreTt",
                        "--state-dir",
                        directory,
                    ]
                ),
                0,
            )
            record = json.loads((Path(directory) / "dispatches.jsonl").read_text(encoding="utf-8"))

        self.assertEqual(record["direct_reviewer"], "brett")
        self.assertEqual(record["state_dir"], str(Path(directory).resolve()))
        self.assertEqual(record["notification_hook"], "")
        self.assertEqual(
            record["authorization_digest"], hashlib.sha256(b"authorization-token").hexdigest()
        )


class StatusTests(unittest.TestCase):
    def test_status_blocklist_flags_and_environment_compile_query(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "PR_WATCH_BLOCKED_ORGANIZATIONS": "Acme other",
                "PR_WATCH_BLOCKED_USERS": "Bot",
                "PR_WATCH_BLOCKED_REPOSITORIES": "Acme/widgets",
            },
            clear=True,
        ):
            args = status_script.parse_args(
                ["--block-org", "acme", "--block-user", "human", "--block-repo", "x/y"]
            )
            values = watcher_runtime.parse_blocklists(
                organizations=args.block_org, users=args.block_user, repositories=args.block_repo
            )
        self.assertEqual(values["organizations"], ["Acme", "other"])
        self.assertEqual(values["users"], ["Bot", "human"])
        self.assertEqual(values["repositories"], ["Acme/widgets", "x/y"])
        self.assertEqual(
            watcher_runtime.blocklist_qualifiers(values),
            ["-org:Acme", "-org:other", "-author:Bot", "-author:human", "-repo:Acme/widgets", "-repo:x/y"],
        )

    def test_status_search_query_passes_terms_separately(self) -> None:
        query = 'created:>=2026-08-01T00:00:00-06:00 draft:false author:JaremAndersen label:"needs review"'
        responses = iter([(0, "", ""), (0, "brett\n", ""), (0, "{}", ""), (0, "[]", "")])
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            status_script, "run_command", side_effect=responses
        ) as run, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                status_script.main(
                    ["--repo", "acme/widgets", "--search-query", query, "--state-dir", directory, "--json"]
                ),
                0,
            )
        self.assertEqual(
            run.call_args_list[0].args[0][-5:],
            [
                "--",
                "created:>=2026-08-01T00:00:00-06:00",
                "draft:false",
                "author:JaremAndersen",
                "label:needs review",
            ],
        )

    def test_blocklist_validation_is_fail_closed(self) -> None:
        for kwargs in (
            {"organizations": ["bad value"]},
            {"users": ["bad/value"]},
            {"repositories": ["owner"]},
            {"repositories": ["owner/repo/extra"]},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    watcher_runtime.parse_blocklists({}, **kwargs)

    def test_readiness_classifies_every_state(self) -> None:
        cases = [
            ({}, "probe failed", ("unknown", "probe_failed")),
            ({"isDraft": True}, "", ("blocked", "draft")),
            ({"mergeable": "CONFLICTING"}, "", ("blocked", "conflicts")),
            ({"mergeStateStatus": "DIRTY"}, "", ("blocked", "conflicts")),
            ({"mergeStateStatus": "BEHIND"}, "", ("blocked", "behind")),
            ({"mergeStateStatus": "BLOCKED"}, "", ("blocked", "merge_blocked")),
            ({"mergeStateStatus": "UNSTABLE"}, "", ("blocked", "checks_failed")),
            ({"mergeable": "UNKNOWN"}, "", ("unknown", "mergeability_unknown")),
            ({"statusCheckRollup": [{"conclusion": "ERROR"}]}, "", ("blocked", "checks_failed")),
            ({"statusCheckRollup": [{"status": "IN_PROGRESS"}]}, "", ("pending", "checks_pending")),
            ({"mergeStateStatus": "CLEAN", "statusCheckRollup": []}, "", ("ready", "ready")),
        ]
        for details, error, expected in cases:
            with self.subTest(details=details, error=error):
                self.assertEqual(status_script.readiness(details, error), expected)

    def test_parse_args_handles_help_unknown_and_conflicting_scopes(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as help_error:
            status_script.parse_args(["--help"])
        self.assertEqual(help_error.exception.code, 0)

        for argv in (["--wat"], ["--repo", "acme/widgets", "--org", "acme"]):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    status_script.parse_args(list(argv))
                self.assertEqual(error.exception.code, 2)

    def test_json_helpers_reject_invalid_inputs(self) -> None:
        self.assertEqual(status_script.parse_json("false"), (False, None))
        self.assertEqual(status_script.parse_json("{bad"), (False, None))
        self.assertEqual(status_script.parse_json('{"ok":true}'), (True, {"ok": True}))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            self.assertEqual(status_script.load_jsonl(path), [])
            path.write_text('{"event":"one"}\n{bad\n')
            self.assertEqual(status_script.load_jsonl(path), [{"event": "one"}])
            self.assertEqual(status_script.load_jsonl_report(path)[1], [2])
            path.write_bytes(b'{"event":"one"}\n\xff\n{"event":"two"}\n')
            self.assertEqual(
                status_script.load_jsonl_report(path),
                ([{"event": "one"}, {"event": "two"}], [2], ""),
            )
            path.write_text('{"event":"one"}\n\n{"event":"two"}\n')
            self.assertEqual(
                status_script.load_jsonl(path),
                [{"event": "one"}, {"event": "two"}],
            )

    def test_heartbeat_handles_missing_invalid_fresh_and_stale(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            self.assertEqual(status_script.heartbeat_data(state_dir, 900), (None, "missing", True))

            heartbeat = state_dir / "heartbeat.json"
            heartbeat.write_text("{bad")
            self.assertEqual(status_script.heartbeat_data(state_dir, 900), (None, "invalid", True))

            fresh = {"timestamp": status_script.utc_timestamp(), "status": "success"}
            heartbeat.write_text(json.dumps(fresh))
            self.assertEqual(status_script.heartbeat_data(state_dir, 900), (fresh, "success", False))

            stale = {"timestamp": "not-a-time", "status": None}
            heartbeat.write_text(json.dumps(stale))
            self.assertEqual(status_script.heartbeat_data(state_dir, 900), (stale, "unknown", True))

    def test_latest_matching_selects_latest_timestamp(self) -> None:
        values = [
            {"timestamp": "2026-01-01T00:00:00Z", "id": 1},
            "ignored",
            {"timestamp": "2026-01-02T00:00:00Z", "id": 2},
        ]
        self.assertEqual(
            status_script.latest_matching(values, lambda item: "id" in item),
            values[2],
        )
        self.assertIsNone(status_script.latest_matching(values, lambda item: False))


class WatcherTests(unittest.TestCase):
    def test_duration_boundaries(self) -> None:
        self.assertEqual(watch_review_requests.parse_duration("", "", 10, 100, "--delay", minute_label="--delay-minutes"), 0)
        self.assertEqual(watch_review_requests.parse_duration("2", "", 10, 120, "--delay", minute_label="--delay-minutes"), 120)
        self.assertEqual(watch_review_requests.parse_duration("", "007", 10, 100, "--delay", minute_label="--delay-minutes"), 7)

        invalid_calls = [
            lambda: watch_review_requests.parse_duration("x", "", 10, 100, "--delay", minute_label="--delay-minutes"),
            lambda: watch_review_requests.parse_duration("11", "", 10, 1000, "--delay", minute_label="--delay-minutes"),
            lambda: watch_review_requests.parse_duration("", "101", 10, 100, "--delay", minute_label="--delay-minutes"),
        ]
        for call in invalid_calls:
            with self.subTest(call=call), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    call()
                self.assertEqual(error.exception.code, 2)

    def test_parse_args_reads_instruction_file_and_normalizes_options(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            instructions = Path(directory) / "instructions.md"
            instructions.write_text("Review concurrency.\n\n")
            argv = [
                "--org",
                "acme",
                "--instructions-file",
                str(instructions),
                "--timeout-minutes",
                "2",
                "--jitter",
                "5",
                "--search-query",
                "draft:false",
                "--no-review-requested",
            ]
            with mock.patch.dict(os.environ, {"PR_WATCH_REPOSITORY": "ambient/ignored"}, clear=True):
                config = watch_review_requests.parse_args(argv)
        assert config is not None
        self.assertEqual(config["organization"], "acme")
        self.assertEqual(config["repository"], "")
        self.assertEqual(config["instructions"], "Review concurrency.")
        self.assertEqual(config["timeout"], 120)
        self.assertEqual(config["jitter"], 5)
        self.assertEqual(config["review_requested"], "")
        self.assertTrue(config["required_checks"])
        self.assertEqual(config["target"], "reviewer-codex")

    def test_required_checks_default_on_and_can_be_disabled(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            config = watch_review_requests.parse_args(["--repo", "acme/widgets"])
            disabled = watch_review_requests.parse_args(
                ["--repo", "acme/widgets", "--no-required-checks"]
            )
        assert config is not None and disabled is not None
        self.assertTrue(config["required_checks"])
        self.assertFalse(disabled["required_checks"])

        with mock.patch.dict(
            os.environ,
            {"PR_WATCH_REPOSITORY": "acme/widgets", "PR_WATCH_REQUIRED_CHECKS": "false"},
            clear=True,
        ):
            configured = watch_review_requests.parse_args([])
        assert configured is not None
        self.assertFalse(configured["required_checks"])

    def test_review_post_mode_defaults_and_validates(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            automatic = watch_review_requests.parse_args(["--repo", "acme/widgets"])
            gated = watch_review_requests.parse_args(
                ["--repo", "acme/widgets", "--post-mode", "mail"]
            )
        assert automatic is not None and gated is not None
        self.assertEqual(automatic["post_mode"], "auto")
        self.assertEqual(gated["post_mode"], "mail")
        for invalid in ("human_gate", "never"):
            with self.subTest(invalid=invalid), mock.patch.dict(
                os.environ, {}, clear=True
            ), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                watch_review_requests.parse_args(
                    ["--repo", "acme/widgets", "--post-mode", invalid]
                )
            self.assertEqual(error.exception.code, 2)

    def test_required_checks_classify_github_results(self) -> None:
        config: dict[str, object] = {
            "repository": "acme/widgets",
            "organization": "",
            "user": "",
            "state_dir": ".pr-watch",
            "instructions": "review",
            "provider": "codex",
            "target": "reviewer-codex",
            "post_mode": "auto",
        }
        watcher = watch_review_requests.ReviewRequestWatcher(config)
        cases = [
            (subprocess.CompletedProcess([], 0, '[{"bucket":"pass"}]', ""), (True, True, "")),
            (subprocess.CompletedProcess([], 0, '[{"bucket":"skipping"}]', ""), (True, True, "")),
            (
                subprocess.CompletedProcess([], 0, '[{"bucket":"pending"}]', ""),
                (True, False, "Required CI checks have not passed"),
            ),
            (
                subprocess.CompletedProcess([], 0, '[{"bucket":"fail"},{"bucket":"cancel"}]', ""),
                (True, False, "Required CI checks have not passed"),
            ),
            (
                subprocess.CompletedProcess([], 1, "", "no required checks reported on the 'main' branch\n"),
                (True, True, ""),
            ),
            (
                subprocess.CompletedProcess([], 1, "", "no checks reported on the 'main' branch\n"),
                (True, True, ""),
            ),
            (
                subprocess.CompletedProcess([], 1, "", "GraphQL: Resource not accessible\n"),
                (False, False, "GraphQL: Resource not accessible"),
            ),
            (
                subprocess.CompletedProcess(
                    [], 1, '[{"bucket":"pass"}]', "GraphQL: partial response\n"
                ),
                (False, False, "GraphQL: partial response"),
            ),
        ]
        for result, expected in cases:
            with self.subTest(result=result), mock.patch.object(
                watcher, "run_command", return_value=result
            ):
                self.assertEqual(
                    watcher.required_checks_pass("https://github.com/acme/widgets/pull/1"),
                    expected,
                )

    def test_interval_options_are_rejected(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as error:
                watch_review_requests.parse_args(["--repo", "acme/widgets", "--interval", "5"])
        self.assertEqual(error.exception.code, 2)

    def test_multiple_cli_scopes_are_rejected(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as error:
                watch_review_requests.parse_args(["--repo", "acme/widgets", "--org", "acme"])
        self.assertEqual(error.exception.code, 2)

    def test_parse_args_rejects_conflicts_and_invalid_values(self) -> None:
        environments = [
            {"PR_WATCH_REPOSITORY": "acme/widgets", "PR_WATCH_PROVIDER": "invalid"},
            {"PR_WATCH_REPOSITORY": "acme/widgets", "PR_WATCH_REVIEW_POST_MODE": "invalid"},
            {"PR_WATCH_REPOSITORY": "acme/widgets", "PR_WATCH_LIMIT": "0"},
            {"PR_WATCH_REPOSITORY": "acme/widgets", "PR_WATCH_REQUIRED_CHECKS": "sometimes"},
            {"PR_WATCH_REPOSITORY": "acme/widgets", "PR_WATCH_ORGANIZATION": "acme"},
            {
                "PR_WATCH_REPOSITORY": "acme/widgets",
                "PR_WATCH_INSTRUCTIONS": "one",
                "PR_WATCH_INSTRUCTIONS_FILE": "two",
            },
        ]
        for environment in environments:
            with self.subTest(environment=environment), mock.patch.dict(
                os.environ, environment, clear=True
            ), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    watch_review_requests.parse_args([])
                self.assertEqual(error.exception.code, 2)

    def test_no_scope_is_rejected_and_global_requires_explicit_flag(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as error:
                watch_review_requests.parse_args([])
        self.assertEqual(error.exception.code, 2)
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=True):
            config = watch_review_requests.parse_args(["--all-repositories", "--state-dir", directory])
        assert config is not None
        args = watch_review_requests.ReviewRequestWatcher(config).search_args()
        self.assertEqual(config["review_requested"], "@me")
        self.assertNotIn("--repo", args)
        self.assertNotIn("--owner", args)

    def test_search_args_cover_user_filter_and_query(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=True):
            config = watch_review_requests.parse_args(
                [
                    "--user",
                    "octocat",
                    "--review-requested",
                    "reviewer",
                    "--search-query",
                    'created:>=2026-08-01T00:00:00-06:00 draft:false author:JaremAndersen label:"needs review"',
                    "--state-dir",
                    directory,
                ]
            )
        assert config is not None
        args = watch_review_requests.ReviewRequestWatcher(config).search_args()
        self.assertIn("--owner", args)
        self.assertIn("octocat", args)
        self.assertIn("--review-requested", args)
        self.assertEqual(
            args[-5:],
            [
                "--",
                "created:>=2026-08-01T00:00:00-06:00",
                "draft:false",
                "author:JaremAndersen",
                "label:needs review",
            ],
        )

    def test_review_search_args_include_blocklists_in_raw_query(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
            os.environ,
            {
                "PR_WATCH_BLOCKED_ORGANIZATIONS": "Acme",
                "PR_WATCH_BLOCKED_USERS": "bot",
                "PR_WATCH_BLOCKED_REPOSITORIES": "x/y",
            },
            clear=True,
        ):
            config = watch_review_requests.parse_args(
                ["--repo", "acme/widgets", "--search-query", "draft:false", "--state-dir", directory]
            )
        assert config is not None
        args = watch_review_requests.ReviewRequestWatcher(config).search_args()
        self.assertEqual(args[-5:], ["--", "-org:Acme", "-author:bot", "-repo:x/y", "draft:false"])

    def test_wait_before_dispatch_propagates_sleep_failure(self) -> None:
        config: dict[str, object] = {
            "repository": "acme/widgets",
            "organization": "",
            "user": "",
            "state_dir": ".pr-watch",
            "instructions": "review",
            "provider": "codex",
            "target": "reviewer-codex",
            "post_mode": "auto",
            "timeout": 1,
            "jitter": 0,
        }
        watcher = watch_review_requests.ReviewRequestWatcher(config)
        failed_sleep = subprocess.CompletedProcess(["sleep", "1"], 9)
        with mock.patch.object(watcher, "run_command", return_value=failed_sleep):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(
                subprocess.CalledProcessError
            ) as error:
                watcher.wait_before_dispatch()
        self.assertEqual(error.exception.returncode, 9)


class OwnedPRWatcherTests(unittest.TestCase):
    def test_args_default_to_babysitter_and_strip_reviewer_at(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            config = watch_owned_prs.parse_args(["--all-repositories", "--reviewer", "@octocat"])
        self.assertEqual(config["reviewer"], "octocat")
        self.assertEqual(config["target"], "babysitter-codex")
        self.assertTrue(str(config["state_dir"]).endswith(".pr-watch/owned-prs"))
        args = watch_owned_prs.OwnedPRWatcher(config).search_args("brett")
        query = next(arg for arg in args if arg.startswith("searchQuery="))
        self.assertIn("author:brett", query)
        self.assertNotIn("repo:", query)
        self.assertNotIn("org:", query)
        self.assertNotIn("user:", query)

    def test_args_reject_multiple_environment_scopes(self) -> None:
        environment = {
            "PR_WATCH_REPOSITORY": "acme/widgets",
            "PR_WATCH_ORGANIZATION": "acme",
        }
        with mock.patch.dict(os.environ, environment, clear=True), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as error:
                watch_owned_prs.parse_args([])
        self.assertEqual(error.exception.code, 2)

        with mock.patch.dict(os.environ, {}, clear=True), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as error:
                watch_owned_prs.parse_args(["--repo", "acme/widgets", "--user", "octocat"])
        self.assertEqual(error.exception.code, 2)

    def test_search_is_for_authenticated_author_and_includes_drafts(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=True):
            config = watch_owned_prs.parse_args(["--org", "acme", "--state-dir", directory])
        args = watch_owned_prs.OwnedPRWatcher(config).search_args("brett")
        self.assertEqual(args[:3], ["gh", "api", "graphql"])
        self.assertIn("--paginate", args)
        self.assertTrue(any("author:brett" in arg and "org:acme" in arg for arg in args))
        self.assertNotIn("--review-requested", args)
        self.assertNotIn("draft:false", args)

    def test_owned_search_args_include_shared_blocklists(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
            os.environ, {"PR_WATCH_BLOCKED_USERS": "bot", "PR_WATCH_BLOCKED_REPOSITORIES": "x/y"}, clear=True
        ):
            config = watch_owned_prs.parse_args(["--all-repositories", "--state-dir", directory])
        args = watch_owned_prs.OwnedPRWatcher(config).search_args("brett")
        query = next(arg for arg in args if arg.startswith("searchQuery="))
        self.assertIn("-author:bot", query)
        self.assertIn("-repo:x/y", query)

    def test_draft_is_eligible_but_missing_head_repository_is_blocked(self) -> None:
        details: dict[str, object] = {
            "state": "OPEN",
            "author": {"login": "brett"},
            "headRepository": {"nameWithOwner": "brett/widgets"},
            "headRefName": "feature",
            "headRefOid": "abc123",
            "isDraft": True,
        }
        self.assertEqual(watch_owned_prs.OwnedPRWatcher.candidate_error(details, "brett"), "")
        details["headRepository"] = {}
        self.assertEqual(
            watch_owned_prs.OwnedPRWatcher.candidate_error(details, "brett"),
            "PR head repository is unavailable",
        )

    def test_babysit_dispatcher_routes_formula_and_reviewer(self) -> None:
        fake = subprocess.CompletedProcess(
            ["gc"],
            0,
            '{"ok":true,"success":true,"workflow_id":"workflow-1"}\n',
        )
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=True), mock.patch(
            "dispatch_babysit.subprocess.run", return_value=fake
        ) as run:
            self.assertEqual(
                dispatch_babysit.main(
                    ["--pr", "https://github.com/acme/widgets/pull/1", "--reviewer", "@octocat", "--state-dir", directory]
                ),
                0,
            )
        command = run.call_args_list[0].args[0]
        self.assertIn("pr-babysit", command)
        self.assertIn("reviewer=octocat", command)
        self.assertIn("babysitter-codex", command)

    def test_babysit_dispatcher_rejects_non_string_work_ids(self) -> None:
        fake = subprocess.CompletedProcess(
            ["gc"],
            0,
            '{"ok":true,"success":true,"bead_id":123}\n',
        )
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch("dispatch_babysit.subprocess.run", return_value=fake),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(
                dispatch_babysit.main(
                    [
                        "--pr",
                        "https://github.com/acme/widgets/pull/1",
                        "--state-dir",
                        directory,
                    ]
                ),
                1,
            )
            self.assertFalse((Path(directory) / "dispatches.jsonl").exists())


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Show review-requested PR and review-request watcher status."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shlex
from pathlib import Path
import subprocess
import sys
from typing import Any, NoReturn

from watcher_runtime import blocklist_qualifiers, parse_blocklists


DETAIL_FIELDS = (
    "url,headRefOid,isDraft,mergeStateStatus,mergeable,reviewDecision,"
    "statusCheckRollup,reviews"
)


def usage() -> str:
    return (
        "Usage: gascity/scripts/status-review-requests.sh [--repo OWNER/REPO | --org ORG | --user USER] "
        "[--review-requested USER | --no-review-requested] [--search-query QUERY] "
        "[--block-org ORG] [--block-user USER] [--block-repo OWNER/REPO] "
        "[--state-dir PATH] [--stale-after SECONDS] [--json]\n"
        "Show review-requested PR pipeline and merge-readiness status.\n"
        "With no scope, search all repositories accessible to the authenticated user."
    )


class StatusArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        # Keep the entrypoint's established concise error style.
        print(f"{message}", file=sys.stderr)
        print(usage(), file=sys.stderr)
        raise SystemExit(2)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = StatusArgumentParser(add_help=False)
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--repo")
    scope.add_argument("--org")
    scope.add_argument("--user")
    parser.add_argument("--review-requested")
    parser.add_argument("--no-review-requested", action="store_true")
    parser.add_argument("--search-query")
    parser.add_argument("--block-org", action="append", default=[])
    parser.add_argument("--block-user", action="append", default=[])
    parser.add_argument("--block-repo", action="append", default=[])
    parser.add_argument("--state-dir")
    parser.add_argument("--stale-after")
    parser.add_argument("--json", dest="json_output", action="store_true")
    parser.add_argument("-h", "--help", action="store_true")
    args, unknown = parser.parse_known_args(argv)
    if args.help:
        print(usage())
        raise SystemExit(0)
    if unknown:
        print(f"Unknown option: {unknown[0]}", file=sys.stderr)
        print(usage(), file=sys.stderr)
        raise SystemExit(2)
    try:
        args.blocklists = parse_blocklists(
            organizations=args.block_org,
            users=args.block_user,
            repositories=args.block_repo,
        )
    except ValueError as error:
        parser.error(str(error))
    return args


def run_command(command: list[str]) -> tuple[int, str, str]:
    try:
        completed = subprocess.run(command, text=True, capture_output=True, check=False)
    except OSError as exc:
        return 127, "", str(exc)
    return completed.returncode, completed.stdout, completed.stderr.rstrip("\n")


def parse_json(text: str) -> tuple[bool, Any]:
    try:
        value = json.loads(text)
    except (TypeError, ValueError, json.JSONDecodeError):
        return False, None
    # jq -e . treats null and false as a failed validity probe.
    if value is None or value is False:
        return False, None
    return True, value


def load_jsonl_report(path: Path) -> tuple[list[Any], list[int], str]:
    try:
        lines = path.read_bytes().splitlines()
    except FileNotFoundError:
        return [], [], ""
    except OSError as error:
        return [], [], str(error)
    if not lines:
        return [], [], ""
    values: list[Any] = []
    malformed_lines: list[int] = []
    for line_number, raw_line in enumerate(lines, start=1):
        if raw_line.strip():
            try:
                values.append(json.loads(raw_line.decode("utf-8")))
            except (TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
                malformed_lines.append(line_number)
    return values, malformed_lines, ""


def load_jsonl(path: Path) -> list[Any]:
    return load_jsonl_report(path)[0]


def utc_timestamp() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def heartbeat_data(state_dir: Path, stale_after: int) -> tuple[Any, str, bool]:
    path = state_dir / "heartbeat.json"
    if not path.is_file():
        return None, "missing", True
    try:
        valid, heartbeat = parse_json(path.read_text())
    except OSError:
        valid, heartbeat = False, None
    if not valid:
        return None, "invalid", True
    heartbeat_status = heartbeat.get("status", "unknown") if isinstance(heartbeat, dict) else "unknown"
    if heartbeat_status is None or heartbeat_status is False:
        heartbeat_status = "unknown"
    timestamp = heartbeat.get("timestamp", "") if isinstance(heartbeat, dict) else ""
    try:
        stamp = dt.datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        heartbeat_epoch = stamp.timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        heartbeat_epoch = 0
    now_epoch = dt.datetime.now(dt.timezone.utc).timestamp()
    stale = not (now_epoch >= heartbeat_epoch and now_epoch - heartbeat_epoch <= stale_after)
    return heartbeat, str(heartbeat_status), stale


def latest_matching(items: list[Any], predicate) -> Any:
    matches = [item for item in items if isinstance(item, dict) and predicate(item)]
    if not matches:
        return None
    # jq sort_by(.timestamp) compares strings in the normal status records.
    matches.sort(key=lambda item: str(item.get("timestamp", "")))
    return matches[-1]


def check_value(details: dict[str, Any], key: str) -> Any:
    return details.get(key, "")


def readiness(details: dict[str, Any], detail_error: str) -> tuple[str, str]:
    if detail_error:
        return "unknown", "probe_failed"
    if check_value(details, "isDraft") is True:
        return "blocked", "draft"
    if check_value(details, "mergeable") == "CONFLICTING" or check_value(details, "mergeStateStatus") == "DIRTY":
        return "blocked", "conflicts"
    if check_value(details, "mergeStateStatus") == "BEHIND":
        return "blocked", "behind"
    if check_value(details, "mergeStateStatus") == "BLOCKED":
        return "blocked", "merge_blocked"
    if check_value(details, "mergeStateStatus") == "UNSTABLE":
        return "blocked", "checks_failed"
    if check_value(details, "mergeStateStatus") == "UNKNOWN" or check_value(details, "mergeable") == "UNKNOWN":
        return "unknown", "mergeability_unknown"
    rollup = check_value(details, "statusCheckRollup")
    if isinstance(rollup, list):
        for item in rollup:
            if not isinstance(item, dict):
                continue
            value = item.get("conclusion") or item.get("state") or ""
            if value in {"FAILURE", "ERROR", "CANCELLED"}:
                return "blocked", "checks_failed"
        for item in rollup:
            if not isinstance(item, dict):
                continue
            value = item.get("status") or item.get("state") or ""
            if value in {"QUEUED", "IN_PROGRESS", "PENDING"}:
                return "pending", "checks_pending"
    return "ready", "ready"


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    env = os.environ
    repository = args.repo if args.repo is not None else env.get("PR_WATCH_REPOSITORY", "")
    organization = args.org if args.org is not None else env.get("PR_WATCH_ORGANIZATION", "")
    user = args.user if args.user is not None else env.get("PR_WATCH_USER", "")
    if args.repo is not None:
        organization = user = ""
    elif args.org is not None:
        repository = user = ""
    elif args.user is not None:
        repository = organization = ""

    review_requested = env.get("PR_WATCH_REVIEW_REQUESTED", "@me")
    if args.review_requested is not None:
        review_requested = args.review_requested
    if args.no_review_requested:
        review_requested = ""
    search_query = args.search_query if args.search_query is not None else env.get("PR_WATCH_SEARCH_QUERY", "")
    default_state = env.get("GC_CITY") or os.getcwd()
    state_dir = Path(args.state_dir if args.state_dir is not None else env.get("PR_WATCH_STATE_DIR") or (Path(default_state) / ".pr-watch" / "review-requests"))
    stale_after_value = args.stale_after if args.stale_after is not None else (env.get("PR_WATCH_HEARTBEAT_STALE_AFTER") or "900")

    blocklists = args.blocklists

    scopes = [value for value in (repository, organization, user) if value]
    if len(scopes) > 1:
        print("Specify at most one scope: --repo, --org, or --user.", file=sys.stderr)
        return 2
    if not str(stale_after_value).isdigit():
        print("--stale-after must be a non-negative integer.", file=sys.stderr)
        return 2
    stale_after = int(stale_after_value)
    state_dir.mkdir(parents=True, exist_ok=True)

    search_args = ["gh", "search", "prs", "--state", "open", "--json", "url", "--jq", ".[].url", "--limit", env.get("PR_WATCH_LIMIT") or "30"]
    if review_requested:
        search_args.extend(["--review-requested", review_requested])
    if repository:
        search_args.extend(["--repo", repository])
    elif organization:
        search_args.extend(["--owner", organization])
    elif user:
        search_args.extend(["--owner", user])
    query_parts = blocklist_qualifiers(blocklists)
    if search_query:
        query_parts.extend(shlex.split(search_query))
    if query_parts:
        search_args.extend(["--", *query_parts])
    returncode, stdout, stderr = run_command(search_args)
    search_error = stderr if returncode else ""
    requested_pr_urls = stdout.rstrip("\n").splitlines() if returncode == 0 else []

    heartbeat, heartbeat_status, heartbeat_stale = heartbeat_data(state_dir, stale_after)
    dispatches, malformed_dispatch_lines, dispatch_read_error = load_jsonl_report(
        state_dir / "dispatches.jsonl"
    )
    legacy_path = state_dir / "dispatched-prs"
    if legacy_path.is_file():
        try:
            for line in legacy_path.read_text().split("\n"):
                if line:
                    fields = line.split("\t")
                    dispatches.append({"pr_url": fields[0], "head_oid": fields[1] if len(fields) > 1 else None, "policy_hash": fields[2] if len(fields) > 2 and fields[2] else "", "legacy": True})
        except OSError:
            pass
    events, malformed_event_lines, event_read_error = load_jsonl_report(state_dir / "events.jsonl")
    local_pr_url_set: set[str] = set()
    for item in dispatches + events:
        if isinstance(item, dict):
            url = item.get("pr_url")
            if isinstance(url, str) and url:
                local_pr_url_set.add(url)
    local_pr_urls = sorted(local_pr_url_set)
    pr_urls: list[str] = []
    for url in requested_pr_urls + local_pr_urls:
        if url and url not in pr_urls:
            pr_urls.append(url)

    github_ok = not bool(search_error)
    github_error = search_error
    code, viewer_output, viewer_stderr = run_command(["gh", "api", "user", "--jq", ".login"])
    viewer_login = viewer_output.rstrip("\n")
    if code:
        github_ok = False
        github_error = viewer_stderr
    elif not viewer_login:
        github_ok = False
        github_error = "GitHub returned an empty authenticated-user login"

    gc_status: Any = None
    gc_ok = True
    gc_error = ""
    code, gc_output, gc_stderr = run_command(["gc", "status", "--json"])
    if code:
        gc_ok = False
        gc_error = gc_stderr
    else:
        valid, value = parse_json(gc_output)
        if not valid:
            gc_ok = False
            gc_error = "Gas City returned invalid status JSON"
        else:
            gc_status = value

    gc_sessions: Any = None
    gc_sessions_ok = True
    gc_sessions_error = ""
    code, sessions_output, sessions_stderr = run_command(["gc", "session", "list", "--json"])
    if code:
        gc_sessions_ok = False
        gc_sessions_error = sessions_stderr
    else:
        valid, value = parse_json(sessions_output)
        if not valid:
            gc_sessions_ok = False
            gc_sessions_error = "Gas City returned invalid session JSON"
        else:
            gc_sessions = value

    prs: list[dict[str, Any]] = []
    for pr_url in pr_urls:
        detail_error = ""
        code, details_output, details_stderr = run_command(["gh", "pr", "view", pr_url, "--json", DETAIL_FIELDS])
        if code:
            detail_error = details_stderr
            details: dict[str, Any] = {}
            github_ok = False
        else:
            valid, parsed_details = parse_json(details_output)
            if not valid:
                detail_error = "GitHub returned invalid PR detail JSON"
                details = {}
                github_ok = False
            else:
                details = parsed_details if isinstance(parsed_details, dict) else {}
        head_oid = details.get("headRefOid") or ""
        requested: Any = None if search_error else (pr_url in requested_pr_urls)
        dispatch = latest_matching(dispatches, lambda item: item.get("pr_url") == pr_url and item.get("head_oid") == head_oid)
        failed = latest_matching(events, lambda item: item.get("event") == "failed" and item.get("pr_url") == pr_url and (item.get("head_oid") == head_oid or item.get("head_oid") == ""))
        reviewed = False
        reviews = details.get("reviews") if isinstance(details, dict) else None
        if isinstance(reviews, list):
            def review_matches(review: Any) -> bool:
                if not isinstance(review, dict) or not isinstance(review.get("author"), dict):
                    return False
                commit = review.get("commit")
                commit_oid = commit.get("oid") if isinstance(commit, dict) else None
                if not commit_oid:
                    commit_oid = review.get("commitOid", "")
                return review["author"].get("login", "") == viewer_login and (commit_oid or "") == head_oid

            reviewed = any(review_matches(review) for review in reviews)
        if detail_error or not viewer_login:
            reviewed = any(isinstance(item, dict) and item.get("event") == "reviewed" and item.get("pr_url") == pr_url and (item.get("head_oid") == head_oid or item.get("head_oid") == "") for item in events)
        review_state = "available"
        if requested is False:
            review_state = "no_longer_requested"
        if failed is not None:
            review_state = "failed"
        if dispatch is not None:
            review_state = "dispatched"
        if reviewed:
            review_state = "reviewed"
        readiness_state, readiness_reason = readiness(details, detail_error)
        prs.append({**details, "url": pr_url, "review_requested": requested, "review_state": review_state, "readiness": {"state": readiness_state, "reason": readiness_reason}, "dispatch": dispatch, "probe": {"ok": not bool(detail_error), "error": detail_error}})

    local_state_errors = []
    for filename, malformed_lines, read_error in (
        ("dispatches.jsonl", malformed_dispatch_lines, dispatch_read_error),
        ("events.jsonl", malformed_event_lines, event_read_error),
    ):
        if malformed_lines or read_error:
            local_state_errors.append(
                {"file": filename, "malformed_lines": malformed_lines, "error": read_error}
            )
    observability_defects = []
    if local_state_errors:
        observability_defects.append(
            {"code": "local_state_corrupt", "source": "local_state", "detail": local_state_errors}
        )
    if gc_ok != gc_sessions_ok:
        observability_defects.append(
            {
                "code": "gas_city_probe_inconsistent",
                "source": "gas_city",
                "detail": {"status_ok": gc_ok, "sessions_ok": gc_sessions_ok},
            }
        )
    result = {"generated_at": utc_timestamp(), "scope": {"repo": repository, "org": organization, "user": user}, "pull_requests": prs, "github": {"ok": github_ok, "viewer": viewer_login, "error": github_error or ""}, "review_request_watcher": {"heartbeat": heartbeat, "status": heartbeat_status, "stale": heartbeat_stale, "search_error": search_error or ""}, "local_state": {"ok": not local_state_errors, "path": str(state_dir), "errors": local_state_errors}, "gas_city": {"ok": gc_ok, "status": gc_status, "error": gc_error or "", "sessions": {"ok": gc_sessions_ok, "data": gc_sessions, "error": gc_sessions_error or ""}}, "observability": {"ok": not observability_defects, "defects": observability_defects}}
    if args.json_output:
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    else:
        for pr in prs:
            print(f"{pr.get('url', '')}\t{pr.get('review_state', '')}\t{pr.get('readiness', {}).get('state', '')}:{pr.get('readiness', {}).get('reason', '')}")
        print(f"review-request-watcher\t{heartbeat_status}{' (stale)' if heartbeat_stale else ''}\tgas-city={'ok' if gc_ok else 'degraded'}\tlocal-state={'ok' if not local_state_errors else 'degraded'}\tobservability={'ok' if not observability_defects else 'degraded'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

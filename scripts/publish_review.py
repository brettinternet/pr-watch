#!/usr/bin/env python3
"""Safely consume a review authorization before invoking ``gh pr review``."""

from __future__ import annotations

import subprocess
import sys

from review_safety import (
    SAFETY_EXIT_CODE,
    SafetyError,
    canonicalize_pr_url,
    consume_authorization,
    direct_reviewer_requested,
    requested_reviewers_endpoint,
)


USAGE = "Usage: scripts/publish-review.sh --authorization TOKEN --pr URL [--direct-reviewer LOGIN] -- [gh pr review flags]"


def parse_args(argv: list[str]) -> tuple[str, str, str, list[str]]:
    token = ""
    pr_url = ""
    direct_reviewer = ""
    index = 0
    while index < len(argv):
        option = argv[index]
        if option == "--":
            return token, pr_url, direct_reviewer, argv[index + 1 :]
        if option not in {"--authorization", "--pr", "--direct-reviewer"}:
            raise SafetyError(f"Unknown pre-separator option: {option}")
        if index + 1 >= len(argv) or argv[index + 1] == "--":
            raise SafetyError(f"Missing value for {option}")
        if option == "--authorization":
            token = argv[index + 1]
        elif option == "--pr":
            pr_url = argv[index + 1]
        else:
            direct_reviewer = argv[index + 1]
        index += 2
    raise SafetyError("A -- separator is required before gh pr review flags")


def main(argv: list[str]) -> int:
    try:
        token, pr_url, direct_reviewer, flags = parse_args(argv)
        if not token or not pr_url:
            raise SafetyError("Both --authorization and --pr are required")
        canonical = canonicalize_pr_url(pr_url)
        consume_authorization(token, canonical, direct_reviewer=direct_reviewer)
        if direct_reviewer:
            probe = subprocess.run(
                ["gh", "api", requested_reviewers_endpoint(canonical)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
            )
            if probe.returncode:
                raise SafetyError(probe.stderr.strip() or "Could not read requested reviewers")
            if not direct_reviewer_requested(probe.stdout, direct_reviewer):
                raise SafetyError("Direct review request was removed before publication")
    except SafetyError as exc:
        print(str(exc), file=sys.stderr)
        return SAFETY_EXIT_CODE
    try:
        result = subprocess.run(["gh", "pr", "review", canonical, *flags], check=False)
    except OSError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

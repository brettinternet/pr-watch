# Search Query Tokenization Design

## Goal

Ensure `--search-query` constrains review discovery and review status when it contains multiple GitHub search qualifiers.

## Root cause

The review watcher and status command build `gh search prs` with all raw qualifiers in one positional argument after `--`. GitHub CLI 2.97.0 interprets that argument incorrectly: `created:… draft:false author:…` does not constrain the search and can select unrelated PRs.

## Decision

For the two `gh search prs` call paths, parse the user-supplied query with `shlex.split()` and append its terms individually after `--`, following GitHub CLI’s raw-query argument contract. `shlex.split()` keeps a quoted multi-word value together as one argv term; GitHub CLI reconstructs it as a quoted search value.

The existing blocklist qualifiers already form individual terms and remain unchanged. `watch_owned_prs.py` remains unchanged because it passes a single query string to GitHub GraphQL, whose API contract differs from `gh search prs`.

## Files

- `scripts/watch_review_requests.py`: send review-discovery query terms individually.
- `scripts/status_review_requests.py`: send status query terms individually.
- `tests/test_python.py`: assert multi-qualifier and quoted-value argv construction for both paths.

## Validation

1. New unit tests fail against the joined-argument implementation and pass after tokenization.
2. A read-only `gh search prs` reproduction with the original author/draft query returns no candidates, while the former single-argument construction returns unrelated candidates.
3. Run `task check` and `task test` in the isolated workspace.

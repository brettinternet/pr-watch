# CLI PR link announcements

## Goal

Make the discovery CLIs visibly identify each pull request as its review or babysitter workflow begins.

## Scope

`task review:once` and `task babysit:once`, including their recurring `:watch` executions because all use the same Python watcher implementations.

## Behavior

After a PR has passed every existing eligibility and revalidation check, and immediately before the watcher invokes its dispatcher, the CLI writes one stdout line:

- `Starting review: <PR URL>` for requested-review discovery.
- `Starting babysitter: <PR URL>` for owned-PR discovery.

The line means dispatch is beginning, not that Gas City accepted the workflow. Existing dispatcher failures and stderr diagnostics remain unchanged. Candidates skipped for deduplication, CI, authentication, or eligibility reasons print nothing.

## Design

Add one shared announcement helper to `PollingWatcher` and call it at the final pre-dispatch point in each watcher. This keeps formatting and stdout behavior consistent, adds no configuration, state fields, GitHub calls, or alternate machine-output mode.

## Tests

Focused watcher tests will verify that each actual dispatcher invocation is preceded by its appropriate line and that skipped candidates produce no announcement.

## Non-goals

Do not change direct-dispatch CLI output, event records, persistent state, watcher eligibility, or error handling.

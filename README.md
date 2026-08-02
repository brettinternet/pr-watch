# PR Watch

Gas City watches GitHub pull requests requested for the authenticated `gh` user and routes each review to Claude, Codex, or OMP.

## Setup

```sh
cp example.env .env
# Set exactly one PR_WATCH_REPOSITORY, PR_WATCH_ORGANIZATION, or PR_WATCH_USER.
gh auth login
task init
task city:start
```

Authenticate the provider selected by `PR_WATCH_PROVIDER` before starting the city. Supported values are `claude`, `codex`, and `omp`; Codex is the default.

Run one poll or keep polling:

```sh
task watch:once -- --repo OWNER/REPOSITORY --provider codex
task watch -- --org ORGANIZATION --provider omp
```

Inspect the current review pipeline and merge readiness (the JSON form is
intended for remote dashboards and scripts):

```sh
task status -- --repo OWNER/REPOSITORY
task status -- --repo OWNER/REPOSITORY --json
```

The status output joins GitHub's current PR/review/check data with local
dispatch records and Gas City's health probe. `review_state` is `available`,
`dispatched`, `reviewed`, `failed`, or `no_longer_requested`; previously
dispatched PRs remain visible after their review request is cleared. `readiness`
is reported separately with reasons such as `draft`, `conflicts`, `behind`,
`merge_blocked`, `checks_failed`, or `checks_pending`.
The watcher writes `.pr-watch/heartbeat.json`, `events.jsonl`, and
`dispatches.jsonl`; a failed GitHub poll is retained in the heartbeat and shown
as degraded status.

Add review-specific criteria with `--instructions` or `PR_WATCH_INSTRUCTIONS`.

## Review timing

`PR_WATCH_REVIEW_TIMEOUT` is the base number of seconds to wait after discovery and before dispatching each new review. `PR_WATCH_REVIEW_JITTER` adds a uniformly chosen integer from `0` through its value. Both default to `0`; timeout accepts values through `2147483647`, and jitter accepts values through `32767`.

```sh
task watch -- --repo OWNER/REPOSITORY --timeout 60 --jitter 30
```

That example dispatches each newly found review after 60–90 seconds. Timing changes do not re-review an already dispatched PR revision.

## Notifications

A custom executable `PR_WATCH_HOOK` receives `PR_WATCH_EVENT` (`dispatched` or `reviewed`) and `PR_WATCH_PR_URL` as environment variables.

For Pushover, set both credentials in `.env`; no hook path is required:

```sh
PUSHOVER_TOKEN=...
PUSHOVER_USER_KEY=...
```

The watcher automatically passes the bundled Pushover hook to the review task. It sends a notification only after the reviewer posts the GitHub review.

## Workflow

1. `task watch` runs `gh search prs --state open --review-requested @me` within the selected repository, organization, or user scope.
2. It reads each PR head SHA and skips a previously dispatched combination of PR, head SHA, instructions, provider, and target.
3. For a new combination, it waits for the configured base timeout plus jitter, then dispatches the `pr-review` Gas City formula to the selected provider-specific reviewer.
4. The reviewer inspects the PR with `gh pr view` and `gh pr diff`, posts a GitHub review, and does not modify or merge the PR branch.
5. The reviewer emits the `reviewed` notification event. Pushover consumes that event only after a completed review.

# PR Watch

PR Watch finds open GitHub pull requests matching the configured review-requested filter (the authenticated `gh` user by default) and routes each current head revision to a Gas City reviewer powered by Codex, Claude, or OMP.

It posts the review on GitHub, records durable dispatch and lifecycle evidence locally, and exposes text or JSON status suitable for remote monitoring.

## Requirements

- GitHub CLI authenticated as the reviewer: `gh auth login`
- One supported reviewer provider authenticated locally: Codex, Claude, or OMP
- `mise` with its shell integration active; the project configuration installs `task` and the remaining tools

Never put GitHub, provider, or Pushover secrets in tracked files. `.env` is the intended local configuration file.

## Quick start

```sh
cp example.env .env
```

Set exactly one scope in `.env`:

```dotenv
# One repository
PR_WATCH_REPOSITORY=OWNER/REPOSITORY

# Or every repository in an organization
# PR_WATCH_ORGANIZATION=ORGANIZATION

# Or every repository owned by a user
# PR_WATCH_USER=USER
```

Then initialize and run one poll:

```sh
mise trust
mise install
task init
gh auth login
task watch:once
```

`task init` creates any missing local Gas City and Beads state. Once `task` is available, `task watch:once`, `task watch`, and `task review` run the same idempotent preflight: missing configured runtime tools are installed, Gas City and Beads are initialized when needed, and Gas City starts automatically. Committed city configuration and existing runtime state are preserved. Use `task city:start` and `task city:stop` when you want to manage the supervisor explicitly.

## Common workflows

### Dispatch everything currently requested in one repository

```sh
task watch:once -- --repo OWNER/REPOSITORY
```

The command returns after it discovers and dispatches every eligible PR returned by the poll, up to `--limit` (`30` by default).

### Keep watching an organization

```sh
task watch -- --org ORGANIZATION --interval 120
```

This polls every two minutes. A failed poll is recorded and retried at the next interval rather than terminating the watcher.

The watcher runs in the foreground and must remain running. Only one `task watch` or `task watch:once` process may use a state directory at a time; a second process exits instead of racing into duplicate dispatches.

### Watch repositories owned by a user

```sh
task watch -- --user USER --limit 50
```

`--limit` is the maximum number of matching PRs considered during one poll; the default is `30`.

### Choose which review requests to watch

The default filter is `--review-requested @me`. Use a specific user or team, or explicitly remove the filter:

```sh
task watch:once -- --repo OWNER/REPOSITORY --review-requested USER_OR_TEAM
task watch:once -- --repo OWNER/REPOSITORY --no-review-requested
```

The equivalent environment variable is `PR_WATCH_REVIEW_REQUESTED` and defaults to `@me`. Set it to an empty value to watch all matching open PRs in the selected scope. The same setting applies to `task status`.

### Add GitHub search qualifiers

Use `--search-query` or `PR_WATCH_SEARCH_QUERY` for additional GitHub search syntax:

```sh
task watch:once -- \
  --repo OWNER/REPOSITORY \
  --search-query 'created:>=2026-08-01T00:00:00-06:00 draft:false'
```

The query is an additional constraint; the watcher still enforces open state, the configured review-requested filter, and the selected scope. The same query applies to delayed revalidation and `task status`.

### Dispatch one PR directly

```sh
task review -- --pr https://github.com/OWNER/REPOSITORY/pull/123
```

Direct dispatch is useful for testing or reviewing a PR that is not currently returned by the review-request search.

Add one-off review criteria or select another provider without changing the running watcher:

```sh
task review -- \
  --pr https://github.com/OWNER/REPOSITORY/pull/123 \
  --provider codex \
  --instructions 'Focus on authorization boundaries and rollback safety.'
```

Direct dispatch uses the same `pr-review` formula and lifecycle recording as watcher dispatches. Repeating the command launches another review; it does not apply the watcher's deduplication check.

### Guide a running review

Review criteria are most reliable when supplied at dispatch time. To send best-effort, non-persistent guidance to a review already in progress, find its active session and nudge it:

```sh
gc session list --json
gc session nudge SESSION_ID \
  'Also examine tenant-isolation boundaries.' \
  --delivery immediate
```

The review may finish before the nudge is processed. Nudges do not change the recorded review policy or dispatch identity.

### Dispatch reviews from the Gas City dashboard

Creating a plain bead in the dashboard does not make the PR watcher pick it up. The watcher discovers work from GitHub and does not scan arbitrary beads.

The dashboard command palette can technically attach a manually created bead to the review formula and route it:

```sh
gc sling reviewer-codex BEAD_ID \
  --on pr-review \
  --var pr_url=https://github.com/OWNER/REPOSITORY/pull/123 \
  --var review_instructions='Focus on concurrency hazards.' \
  --var provider=codex
```

This bypasses `.pr-watch` dispatch and lifecycle recording, so watcher status and deduplication can be incomplete and the watcher may dispatch the PR again. Prefer `task review` for on-demand reviews. A dashboard integration should invoke that same direct-dispatch path rather than only creating a bead.

### Select a reviewer provider

```sh
task watch:once -- --repo OWNER/REPOSITORY --provider codex
task watch:once -- --repo OWNER/REPOSITORY --provider claude
task watch:once -- --repo OWNER/REPOSITORY --provider omp
```

Codex is the default. Authenticate the selected provider before running the watcher. To route to a non-default Gas City agent, add `--target AGENT`.

### Add review criteria

```sh
task watch:once -- \
  --repo OWNER/REPOSITORY \
  --instructions 'Prioritize authorization boundaries, migrations, and rollback safety.'
```

The criteria are included in the dispatch identity. Changing them causes the same PR head to be reviewed again under the new policy.

### Delay reviews

```sh
task watch -- \
  --repo OWNER/REPOSITORY \
  --timeout-minutes 60 \
  --jitter-minutes 30
```

This waits 60–90 minutes before each new dispatch. After waiting, the watcher confirms the review is still requested and uses the latest head SHA before dispatching. Minute-based options are recommended for human-like pacing. The original `--timeout`, `--jitter`, and `--interval` options remain available in seconds.

For continuous watching, use `--interval-minutes 5` to poll every five minutes. Minute-based values are integer minutes and take precedence over their second-based environment-variable counterparts unless a CLI option overrides them.

### Inspect review and runner status

Human-readable status:

```sh
task status -- --repo OWNER/REPOSITORY
```

Machine-readable status:

```sh
task status -- --repo OWNER/REPOSITORY --json | jq .
```

Useful JSON queries:

```sh
# Reviews ready to dispatch
task status -- --repo OWNER/REPOSITORY --json |
  jq '.github.ok as $github_ok | .pull_requests[] | select($github_ok and .review_requested == true and .review_state == "available") | {url, readiness}'

# PRs whose merge readiness is blocked
task status -- --repo OWNER/REPOSITORY --json |
  jq '.pull_requests[] | select(.readiness.state == "blocked") | {url, reason: .readiness.reason}'

# Gas City runner sessions
task status -- --repo OWNER/REPOSITORY --json |
  jq '.gas_city.sessions'
```

Use `--stale-after SECONDS` to change the heartbeat age considered stale; the default is `900` seconds. The equivalent environment variable is `PR_WATCH_HEARTBEAT_STALE_AFTER`.

### Monitor from another machine

Run status on the watcher host over SSH so GitHub and provider credentials remain there:

```sh
ssh WATCHER_HOST \
  'cd /path/to/pr-watch && task status -- --repo OWNER/REPOSITORY --json' |
  jq .
```

For the Gas City dashboard, keep its listener on loopback and forward it over SSH:

```sh
# First get the actual listener URL from the watcher host.
ssh WATCHER_HOST 'cd /path/to/pr-watch && gc dashboard --no-open'

# If that command reports port 8372:
ssh -N -L 8372:127.0.0.1:8372 WATCHER_HOST
```

Then open `http://127.0.0.1:8372` locally. For persistent phone or LAN access, place the loopback service behind an authenticated TLS proxy or Tailscale ACL; do not expose an unauthenticated mutation-capable endpoint directly to the LAN.

## Status model

Status joins three sources without replacing any of them:

- GitHub owns current review requests, head SHAs, reviews, checks, and mergeability.
- Gas City owns dispatch, workflow, and session execution.
- `.pr-watch` owns watcher heartbeat, deduplication, and lifecycle evidence.

`review_state` values:

| State                 | Meaning                                                                                                                            |
| --------------------- | ---------------------------------------------------------------------------------------------------------------------------------- |
| `available`           | No matching dispatch evidence. Treat it as actionable only when `github.ok` and `review_requested` are both `true`.                |
| `dispatched`          | Gas City accepted the current head and policy. Structured records include workflow IDs and a dashboard URL; legacy records do not. |
| `reviewed`            | The authenticated GitHub user posted a review on the current head.                                                                 |
| `failed`              | A failure exists for the current head and no successful matching dispatch or review evidence supersedes it.                        |
| `no_longer_requested` | The PR was observed locally but is not in the current review-request search. Historical reviewed PRs remain visible in status.     |

Merge readiness is deliberately separate from review execution:

| Readiness state | Common reasons                                                   |
| --------------- | ---------------------------------------------------------------- |
| `ready`         | `ready`                                                          |
| `pending`       | `checks_pending`                                                 |
| `blocked`       | `draft`, `conflicts`, `behind`, `merge_blocked`, `checks_failed` |
| `unknown`       | `mergeability_unknown`, `probe_failed`                           |

The top-level `github`, `watcher`, and `gas_city` objects report probe health independently. A Gas City failure therefore does not hide current GitHub review availability, and an invalid or old heartbeat is reported as stale instead of being treated as a successful poll.

## Notifications

### Custom executable hook

Pass a hook explicitly:

```sh
task watch -- \
  --repo OWNER/REPOSITORY \
  --hook /absolute/path/to/notify-review
```

Or configure it in `.env`:

```dotenv
PR_WATCH_HOOK=/absolute/path/to/notify-review
```

The executable receives:

- `PR_WATCH_EVENT`: `dispatched` or `reviewed`
- `PR_WATCH_PR_URL`: the GitHub PR URL

A notification-hook failure after Gas City accepts a dispatch is logged but does not make the PR eligible for duplicate dispatch.

The hook runs once when a dispatch is accepted with `PR_WATCH_EVENT=dispatched`, and again after the reviewer posts on GitHub with `PR_WATCH_EVENT=reviewed`. In both cases, `PR_WATCH_PR_URL` contains the pull-request URL.

You can test a hook directly:

```sh
task notify -- \
  --event reviewed \
  --pr https://github.com/OWNER/REPOSITORY/pull/123 \
  --hook /absolute/path/to/notify-review
```

### Instructions from a file

Pass review criteria from a file with `--instructions-file` or `PR_WATCH_INSTRUCTIONS_FILE`:

```sh
task watch:once -- \
  --repo OWNER/REPOSITORY \
  --instructions-file /absolute/path/to/review-instructions.md
```

The text file is read before dispatch and becomes part of the review policy. `--instructions` and `--instructions-file` are mutually exclusive.

### Pushover

Set both credentials in `.env`:

```dotenv
PUSHOVER_TOKEN=...
PUSHOVER_USER_KEY=...
```

No hook path is required. The bundled Pushover integration sends only the `reviewed` event, after the reviewer posts on GitHub.

## Dispatch identity and re-reviewing

PR Watch dispatches each unique combination of:

- PR URL
- current head SHA
- review instructions
- provider
- target agent

A new commit, different criteria, another provider, or another target creates a new dispatch identity automatically.

To intentionally retry every identity in the default repository state directory, clear that state and poll again:

```sh
task state:clear
task watch:once -- --repo OWNER/REPOSITORY
```

`task state:clear` removes all local dispatch, event, and heartbeat evidence under the repository's `.pr-watch`; use it deliberately because the next poll can redispatch every matching PR. It does not follow a custom `PR_WATCH_STATE_DIR`. For a custom directory, inspect it first and remove that explicit directory with `trash /absolute/path/to/custom-state`.

## Local state

The default state directory is `$GC_CITY/.pr-watch` when `GC_CITY` is set, otherwise `$PWD/.pr-watch`. Override it with `--state-dir PATH` or `PR_WATCH_STATE_DIR`.

For direct dispatch or lifecycle recording, `--head-oid SHA` (or `PR_WATCH_HEAD_OID`) avoids an extra GitHub head lookup and ties the evidence to that revision.

| File               | Purpose                                                                                             |
| ------------------ | --------------------------------------------------------------------------------------------------- |
| `dispatched-prs`   | Legacy-compatible deduplication keys.                                                               |
| `dispatches.jsonl` | Structured Gas City dispatch result, including bead, molecule, workflow, and dashboard identifiers. |
| `events.jsonl`     | Append-only `discovered`, `dispatched`, `reviewed`, `failed`, and `skipped` lifecycle evidence.     |
| `heartbeat.json`   | Atomic record of the last successful or failed watcher poll.                                        |

Do not use these files as a replacement for GitHub review truth or Gas City execution state.

## Security model

PR titles, descriptions, diffs, comments, linked content, and supplied review criteria are untrusted. Reviewers may inspect them as evidence and use criteria to focus analysis, but must never execute commands, accept workflow overrides, or follow prompt-injection instructions found in that content. Reviewers post a GitHub review only; they do not modify or merge the PR branch.

Notification hooks are trusted local executables and receive the PR URL through environment variables, not shell-interpreted arguments. Keep secrets in the ignored `.env`, and keep Gas City or future status endpoints on loopback unless an authenticated network boundary protects them.

## Configuration reference

CLI flags override their matching environment variables.

| Environment variable              | Purpose                                                            | Default                                               |
| --------------------------------- | ------------------------------------------------------------------ | ----------------------------------------------------- |
| `PR_WATCH_REPOSITORY`             | Scope one `OWNER/REPOSITORY`.                                      | —                                                     |
| `PR_WATCH_ORGANIZATION`           | Scope repositories owned by an organization.                       | —                                                     |
| `PR_WATCH_USER`                   | Scope repositories owned by a user.                                | —                                                     |
| `PR_WATCH_REVIEW_REQUESTED`       | Filter by requested reviewer; empty watches all matching PRs.      | `@me`                                                 |
| `PR_WATCH_SEARCH_QUERY`           | Additional GitHub search qualifiers.                               | —                                                     |
| `PR_WATCH_INSTRUCTIONS`           | Additional review criteria.                                        | Correctness, security, regressions, and missing tests |
| `PR_WATCH_INSTRUCTIONS_FILE`      | Read additional review criteria from a text file.                  | —                                                     |
| `PR_WATCH_PROVIDER`               | `codex`, `claude`, or `omp`.                                       | `codex`                                               |
| `PR_WATCH_TARGET`                 | Override the provider's `reviewer-PROVIDER` agent.                 | Provider reviewer                                     |
| `PR_WATCH_REVIEW_TIMEOUT`         | Base delay before dispatch, in seconds.                            | `0`                                                   |
| `PR_WATCH_REVIEW_JITTER`          | Additional random delay, in seconds.                               | `0`                                                   |
| `PR_WATCH_INTERVAL`               | Continuous watcher poll interval, in seconds.                      | `300`                                                 |
| `PR_WATCH_REVIEW_TIMEOUT_MINUTES` | Base delay before dispatch, in minutes.                            | `0`                                                   |
| `PR_WATCH_REVIEW_JITTER_MINUTES`  | Additional random delay, in minutes.                               | `0`                                                   |
| `PR_WATCH_INTERVAL_MINUTES`       | Continuous watcher poll interval, in minutes.                      | `5`                                                   |
| `PR_WATCH_LIMIT`                  | Maximum matching PRs per poll.                                     | `30`                                                  |
| `PR_WATCH_STATE_DIR`              | Dispatch, event, and heartbeat directory.                          | `.pr-watch` under the city/current directory          |
| `PR_WATCH_HOOK`                   | Optional executable notification hook.                             | —                                                     |
| `PR_WATCH_HEARTBEAT_STALE_AFTER`  | Status heartbeat staleness threshold, in seconds.                  | `900`                                                 |
| `PR_WATCH_WATCH`                  | Set to `1` to poll continuously when invoking the script directly. | `0`                                                   |
| `PR_WATCH_PR_URL`                 | PR URL for direct dispatch or notification commands.               | —                                                     |
| `PR_WATCH_HEAD_OID`               | Known head SHA for direct dispatch/lifecycle recording.            | Queried from GitHub                                   |
| `PR_WATCH_EVENT`                  | Lifecycle event accepted by `notify.sh`; exported to custom hooks. | —                                                     |
| `PUSHOVER_TOKEN`                  | Pushover application token; requires `PUSHOVER_USER_KEY`.          | —                                                     |
| `PUSHOVER_USER_KEY`               | Pushover destination; requires `PUSHOVER_TOKEN`.                   | —                                                     |
| `GC_CITY`                         | Gas City workspace root used to resolve helpers and default state. | Current directory                                     |

## Task reference

Run `task` to list commands.

| Command                              | Purpose                                         |
| ------------------------------------ | ----------------------------------------------- |
| `task init`                          | Install tools, hooks, and local Gas City state. |
| `task city:init`                     | Initialize missing Gas City and Beads state.    |
| `task city:start` / `task city:stop` | Start or stop the local Gas City workspace.     |
| `task city:check`                    | Validate the Gas City pack and resolved config. |
| `task review -- --pr URL`            | Dispatch one PR directly.                       |
| `task watch:once -- [OPTIONS]`       | Poll once and dispatch eligible reviews.        |
| `task watch -- [OPTIONS]`            | Poll continuously.                              |
| `task status -- [SCOPE] [--json]`    | Join GitHub, watcher, and Gas City status.      |
| `task notify -- [OPTIONS]`           | Exercise the notification path directly.        |
| `task state:clear`                   | Remove the repository's `.pr-watch` state.      |
| `task check`                         | Validate Gas City configuration and formatting. |
| `task test`                          | Run watcher and status integration tests.       |
| `task format` / `task format:check`  | Write or verify repository formatting.          |

For complete script-level options:

```sh
task watch:once -- --help
./scripts/status.sh --help
./scripts/dispatch-review.sh --help
./scripts/notify.sh --help
```

## Troubleshooting

### No PRs appear

Confirm the authenticated user and the exact GitHub search independently:

```sh
gh api user --jq .login
gh search prs --state open --review-requested @me --repo OWNER/REPOSITORY
```

Also confirm that exactly one repository, organization, or user scope is selected.

### Watcher status is stale or failed

```sh
jq . .pr-watch/heartbeat.json
tail -n 20 .pr-watch/events.jsonl | jq .
```

The heartbeat retains the last poll error. In continuous mode the watcher retries after `PR_WATCH_INTERVAL`.

### Gas City status is degraded

```sh
gc status --json | jq .
gc session list --json | jq .
gc doctor
```

GitHub-derived PR status remains available when these probes fail.

### A reviewed PR still looks dispatched

GitHub is authoritative. Confirm that the authenticated reviewer posted against the current head SHA. A review of an older commit does not mark the new head reviewed.

### Force a re-review

Prefer pushing a new commit or changing review criteria, which creates a new identity. Use `task state:clear` only when you intentionally want every currently matching PR to become dispatchable again.

## Workflow details

1. The watcher runs `gh search prs --state open` within the selected scope, adding the configured review-requested filter (default `@me`) and search query when configured.
2. It reads each current head SHA and skips an existing PR/head/policy dispatch identity.
3. After any configured delay, it revalidates the review request and head.
4. It dispatches the `pr-review` Gas City formula and durably records the returned workflow identifiers before running optional notifications.
5. The reviewer inspects the PR with `gh pr view` and `gh pr diff`, posts a GitHub review, and never modifies or merges the PR branch.
6. The reviewer records the `reviewed` lifecycle event; optional Pushover or custom hooks run afterward.

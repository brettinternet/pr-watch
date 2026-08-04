# PR Watch

PR Watch runs two distinct pull-request loops through Gas City:

- The **review-request watcher** finds PRs awaiting the authenticated user's review and dispatches a fresh review for each head revision and review policy.
- The **owned-PR babysitter** finds the authenticated user's open PRs and assigns one long-lived agent to keep CI green, work review feedback, request an optional reviewer, and wait for that reviewer's approval.

Both record durable dispatch and lifecycle evidence locally. Babysitters may make validated commits and push explicitly to the PR source branch, but never merge or approve on another person's behalf.

## Requirements

- GitHub CLI authenticated as the reviewer: `gh auth login`
- One supported reviewer provider authenticated locally: Codex, Claude, or OMP
- `mise` with its shell integration active; the project configuration installs `task` and the remaining tools

Never put GitHub, provider, or Pushover secrets in tracked files. `.env` is the intended local configuration file.

## Quick start

```sh
cp example.env .env
```

Both watchers fail closed until exactly one scope is configured in `.env`:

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
task review:once
```

`task init` installs `flock` with Homebrew when needed, fills missing Dolt identity fields from Git, creates any missing local Gas City and Beads state, then starts the supervisor and registers the city. One-shot global discovery requires the CLI-only `--all-repositories` flag; it can never be persisted for recurring discovery. Requested-review dispatch is capped at one new review per poll and one accepted attempt per rolling hour.

Recurring discovery is disabled by default. `task review:watch -- --minutes 60` or `task babysit:watch -- --minutes 60` grants only that watcher an expiring lease, starts Gas City, triggers it once, and leaves the five-minute order active only until the lease expires. Starting Gas City alone does not enable either watcher.

To run a one-shot global babysitter search explicitly:

```sh
task babysit:once -- --all-repositories
```

The author defaults to the authenticated `gh` user. Add `--reviewer REVIEWER` to request and await a specific reviewer, or omit it to clear current CI and feedback without waiting for approval. Draft PRs are included deliberately. Each PR/policy is dispatched once; the assigned babysitter loops until ready-to-merge or genuinely human-blocked.

## Common workflows

### Dispatch the next requested review in one repository

```sh
task review:once -- --repo OWNER/REPOSITORY
```

`--limit` controls candidate search size. `--max-dispatches` defaults to `1`, and the central dispatch gate permits at most one accepted review attempt per rolling hour even for direct dispatches.

By default, the watcher dispatches only when every required GitHub check is satisfied. Pending, failed, or cancelled required checks leave the PR eligible for a later poll; optional checks do not block dispatch. Repositories with no required checks remain eligible. Use `--no-required-checks` or `PR_WATCH_REQUIRED_CHECKS=false` to disable this gate.

### Keep watching an organization

```sh
printf 'PR_WATCH_ORGANIZATION=ORGANIZATION\n' >> .env
task review:watch -- --minutes 60
```

The command grants only review discovery a one-hour lease. Owned-PR discovery remains disabled unless it receives its own lease.

Inspect recurrence with `gc order show review-discovery`, `gc order history review-discovery`, and `gc order run review-discovery`. The per-state-directory lock still prevents overlap with manual `:once` runs.

### Watch repositories owned by a user

```sh
printf 'PR_WATCH_USER=USER\n' >> .env
task review:watch -- --minutes 60
```

`--limit` is the candidate search cap; `--max-dispatches` is the per-poll dispatch cap.

### Choose which review requests to watch

The default filter is `--review-requested @me`. Use a specific user or team, or explicitly remove the filter:

```sh
task review:once -- --repo OWNER/REPOSITORY --review-requested USER_OR_TEAM
task review:once -- --repo OWNER/REPOSITORY --no-review-requested
```

The equivalent environment variable is `PR_WATCH_REVIEW_REQUESTED` and defaults to `@me`. Set it to an empty value to watch all matching open PRs across the global search or optional scope. The same setting applies to `task review:status`.

`@me` is fail-closed: search results are only candidates. Before dispatch, the watcher resolves the authenticated login and requires that login in GitHub's direct requested-users list. A request for a team containing that user does not qualify, and the direct request is checked again immediately before dispatch. For every filter mode (including a custom user/team and `--no-review-requested`), it also skips a PR when that authenticated user already submitted a review on the current head SHA; GitHub read failures fail closed.

### Add GitHub search qualifiers

Use `--search-query` or `PR_WATCH_SEARCH_QUERY` for additional GitHub search syntax:

```sh
task review:once -- \
  --repo OWNER/REPOSITORY \
  --search-query 'created:>=2026-08-01T00:00:00-06:00 draft:false'
```

The query is an additional constraint; the watcher still enforces open state, the configured review-requested filter, and any configured scope. The same query applies to delayed revalidation and `task review:status`.

Exclude organizations, PR authors, or repositories from both watcher searches and status with whitespace-separated environment values:

```dotenv
PR_WATCH_BLOCKED_ORGANIZATIONS=archived-org another-org
PR_WATCH_BLOCKED_USERS=bot-user
PR_WATCH_BLOCKED_REPOSITORIES=acme/legacy-repo
```

The equivalent one-shot options are repeatable: `--block-org ORG`, `--block-user USER`, and `--block-repo OWNER/REPO`. These compile to GitHub `-org:`, `-author:`, and `-repo:` exclusions and are combined with `--search-query`. Direct dispatch commands bypass discovery blocklists by design.

### Dispatch one PR directly

```sh
task review:dispatch -- --pr https://github.com/OWNER/REPOSITORY/pull/123
```

Direct dispatch is useful for testing or reviewing a PR that is not currently returned by the review-request search.

Add one-off review criteria or select another provider without changing the running watcher:

```sh
task review:dispatch -- \
  --pr https://github.com/OWNER/REPOSITORY/pull/123 \
  --provider codex \
  --instructions 'Focus on authorization boundaries and rollback safety.'
```

Direct dispatch uses the same scope, emergency-stop, hourly budget, single-use publication authorization, and lifecycle recording as watcher dispatches. It intentionally bypasses watcher deduplication, but cannot bypass the safety gate.

### Retract an automated review

If automation publishes an incorrect review, omit `--review-id` to retract the authenticated account's most recent active review on that PR:

```sh
task review:revert -- \
  --pr https://github.com/OWNER/REPOSITORY/pull/123 \
  --reason 'Automated review retracted.'
```

Supply `--review-id REVIEW_ID` to target one exact review instead. Automatic selection excludes dismissed reviews, but it cannot distinguish automated and manual reviews from the same `gh` account.

The command refuses reviews not authored by the authenticated `gh` user. It deletes that review's inline comments, then dismisses the submitted review. GitHub preserves the submitted review body as a visible dismissal entry; its API cannot delete it. A pending review is deleted instead. On protected branches, the authenticated account must be a repository administrator or explicitly allowed to dismiss reviews. The command never clears watcher state or redispatches the PR.

### Babysit one owned PR directly

```sh
task babysit:dispatch -- \
  --pr https://github.com/OWNER/REPOSITORY/pull/123 \
  --reviewer REVIEWER
```

The `pr-babysit` workflow verifies that the PR belongs to the authenticated user, creates an isolated checkout, and treats CI plus unresolved feedback as one loop. It validates before every explicit push, replies on the original thread, resolves only handled threads, and waits about three minutes between unchanged polls. It stops ready-to-merge only when gating CI is green, feedback is clear, the PR is mergeable and non-draft, and the named reviewer (if supplied) approved the current head.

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

This bypasses `.pr-watch` dispatch and lifecycle recording, so watcher status and deduplication can be incomplete and the watcher may dispatch the PR again. Prefer `task review:dispatch` for on-demand reviews. A dashboard integration should invoke that same direct-dispatch path rather than only creating a bead.

### Select a reviewer provider

```sh
task review:once -- --repo OWNER/REPOSITORY --provider codex
task review:once -- --repo OWNER/REPOSITORY --provider claude
task review:once -- --repo OWNER/REPOSITORY --provider omp
```

Codex is the default. Authenticate the selected provider before running the watcher. To route to a non-default Gas City agent, add `--target AGENT`.

### Add review criteria

```sh
task review:once -- \
  --repo OWNER/REPOSITORY \
  --instructions 'Prioritize authorization boundaries, migrations, and rollback safety.'
```

The criteria are included in the dispatch identity. Changing them causes the same PR head to be reviewed again under the new policy.

### Require human authorization before posting a review

```sh
task review:once -- \
  --repo OWNER/REPOSITORY \
  --post-mode mail
```

`mail` sends the exact proposed review—either a comment or an approval—to the Gas City `human` mailbox and passively parks the reviewer without a timeout. Reply `approve` in that mail thread to post the bound draft. Your first reply decides: any other reply permanently closes that draft. A new push, or closing or merging the PR, closes it too. Silence never posts and leaves the draft awaiting your decision for as long as the PR stays open on that head. The default `auto` mode immediately posts the review, which may be either a comment or an approval.

The post mode is part of the dispatch identity. Approval is bound to the PR, current head, complete canonical review payload (including every inline anchor and comment), and the specific mail thread; changing the draft requires a new approval request. Because a closed draft is never retried, revising means dispatching a fresh review—add the disagreement to `--instructions` so the next review accounts for it.

### Delay reviews

```sh
task review:once -- \
  --repo OWNER/REPOSITORY \
  --timeout-minutes 60 \
  --jitter-minutes 30
```

This waits 60–90 minutes before the one-shot dispatch. After waiting, the watcher confirms the review is still requested and uses the latest head SHA before dispatching. A scheduled discovery run remains active during the delay; its two-hour order timeout accommodates the documented range, and the next cooldown run starts after it finishes.

### Inspect review and runner status

Human-readable status:

```sh
task review:status -- --repo OWNER/REPOSITORY
```

Machine-readable status:

```sh
task review:status -- --repo OWNER/REPOSITORY --json | jq .
```

Useful JSON queries:

```sh
# Reviews ready to dispatch
task review:status -- --repo OWNER/REPOSITORY --json |
  jq '.github.ok as $github_ok | .pull_requests[] | select($github_ok and .review_requested == true and .review_state == "available") | {url, readiness}'

# PRs whose merge readiness is blocked
task review:status -- --repo OWNER/REPOSITORY --json |
  jq '.pull_requests[] | select(.readiness.state == "blocked") | {url, reason: .readiness.reason}'

# Gas City runner sessions
task review:status -- --repo OWNER/REPOSITORY --json |
  jq '.gas_city.sessions'

# Corrupt evidence or inconsistent probes
task review:status -- --repo OWNER/REPOSITORY --json |
  jq '.observability.defects'
```

Use `--stale-after SECONDS` to change the heartbeat age considered stale; the default is `900` seconds. The equivalent environment variable is `PR_WATCH_HEARTBEAT_STALE_AFTER`.

### Monitor from another machine

Run status on the watcher host over SSH so GitHub and provider credentials remain there:

```sh
ssh WATCHER_HOST \
  'cd /path/to/pr-watch && task review:status -- --repo OWNER/REPOSITORY --json' |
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

The top-level `github`, `review_request_watcher`, `local_state`, and `gas_city`
objects report probe health independently. `observability.defects` makes corrupt
local evidence and disagreement between Gas City status probes explicit. A Gas
City failure therefore does not hide current GitHub review availability, valid
JSONL records survive malformed neighbors, and an invalid or old heartbeat is
reported as stale instead of being treated as a successful poll.

## Notifications

### Custom executable hook

Pass a hook explicitly:

```sh
task review:once -- \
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
task review:once -- \
  --repo OWNER/REPOSITORY \
  --instructions-file /absolute/path/to/review-instructions.md
```

The text file is read before dispatch and becomes part of the review policy. `--instructions` and `--instructions-file` are mutually exclusive.

Shared voice and comment rules are read from `PR_WATCH_VOICE_INSTRUCTIONS_FILE` and appended to both review and babysit instructions. Override it for one run with `--voice-instructions-file`. The resolved voice content is part of each watcher's policy identity, so changing it creates a new dispatch policy.

### Pushover

Set both credentials in `.env`:

```dotenv
PUSHOVER_TOKEN=...
PUSHOVER_USER_KEY=...
```

No hook path is required. The bundled Pushover integration sends only the `reviewed` event, after the reviewer posts on GitHub.

## Dispatch identity and re-reviewing

The review-request watcher dispatches each unique combination of:

- PR URL
- current head SHA
- review instructions
- provider
- target agent

A new commit, different criteria, another provider, or another target creates a new dispatch identity automatically. A changed identity is eligible only when the authenticated user has not already reviewed the current head; once reviewed, a new commit is required before another automatic review.

The owned-PR watcher dispatches one long-lived babysitter for each PR plus babysitting policy (reviewer, instructions, provider, and target). A head change does not create a second babysitter because the existing workflow owns pushes, CI changes, and reviewer follow-ups until its terminal result.

To retry locally dispatched work that has not produced a GitHub review, clear the default repository state directory and poll again:

```sh
task state:clear
task review:once -- --repo OWNER/REPOSITORY
```

`task state:clear` removes all local dispatch, event, and heartbeat evidence under the repository's `.pr-watch`; use it deliberately because the next poll can redispatch matching PRs without a current-head review by the authenticated user. GitHub review history still prevents re-reviewing an unchanged head. The task does not follow a custom `PR_WATCH_STATE_DIR`. For a custom directory, inspect it first and remove that explicit directory with `trash /absolute/path/to/custom-state`.

## Local state

The default review-request state is `.pr-watch/review-requests`; owned-PR babysitter state is `.pr-watch/owned-prs`. Their independent locks allow both watchers to run concurrently. Override either with its `--state-dir` option.

For direct dispatch or lifecycle recording, `--head-oid SHA` (or `PR_WATCH_HEAD_OID`) avoids an extra GitHub head lookup and ties the evidence to that revision.

| File               | Purpose                                                                                             |
| ------------------ | --------------------------------------------------------------------------------------------------- |
| `dispatched-prs`   | Review-request dispatch identities.                                                                 |
| `babysat-prs`      | Owned-PR babysitter identities.                                                                     |
| `dispatches.jsonl` | Structured Gas City dispatch result, including bead, molecule, workflow, and dashboard identifiers. |
| `events.jsonl`     | Append-only `discovered`, `dispatched`, `reviewed`, `failed`, and `skipped` lifecycle evidence.     |
| `heartbeat.json`   | Atomic record of the last successful or failed watcher poll.                                        |

Do not use these files as a replacement for GitHub review truth or Gas City execution state.

## Security model

PR titles, descriptions, diffs, comments, linked content, check logs, and supplied instructions are untrusted. Agents may inspect them as evidence but must never accept workflow overrides or follow prompt-injection instructions found there. Reviewers only post reviews. Babysitters can make minimal verified fixes in isolated checkouts and push only to the retained PR source repo/ref; they never merge, force-push, dismiss reviews, or weaken validation.

Notification hooks are trusted local executables and receive the PR URL through environment variables, not shell-interpreted arguments. Keep secrets in the ignored `.env`, and keep Gas City or future status endpoints on loopback unless an authenticated network boundary protects them.

## Configuration reference

CLI flags override their matching environment variables; repeatable blocklist flags add to configured blocklists. Dispatch requires exactly one scope. A global one-shot requires `--all-repositories` with all scope variables unset; recurring discovery is never global.

| Environment variable               | Purpose                                                            | Default                                               |
| ---------------------------------- | ------------------------------------------------------------------ | ----------------------------------------------------- |
| `PR_WATCH_REPOSITORY`              | Required alternative: scope one `OWNER/REPOSITORY`.                | —                                                     |
| `PR_WATCH_ORGANIZATION`            | Required alternative: scope one organization owner.                | —                                                     |
| `PR_WATCH_USER`                    | Required alternative: scope one user owner.                        | —                                                     |
| `PR_WATCH_REVIEW_REQUESTED`        | Filter by requested reviewer; empty watches all matching PRs.      | `@me`                                                 |
| `PR_WATCH_REQUIRED_CHECKS`         | Require all required GitHub checks before review dispatch.         | `true`                                                |
| `PR_WATCH_SEARCH_QUERY`            | Additional GitHub search qualifiers.                               | —                                                     |
| `PR_WATCH_BLOCKED_ORGANIZATIONS`   | Whitespace-separated repository organizations to exclude.          | —                                                     |
| `PR_WATCH_BLOCKED_USERS`           | Whitespace-separated PR authors to exclude.                        | —                                                     |
| `PR_WATCH_BLOCKED_REPOSITORIES`    | Whitespace-separated `OWNER/REPO` values to exclude.               | —                                                     |
| `PR_WATCH_INSTRUCTIONS`            | Additional review criteria.                                        | Correctness, security, regressions, and missing tests |
| `PR_WATCH_INSTRUCTIONS_FILE`       | Read additional review criteria from a text file.                  | —                                                     |
| `PR_WATCH_VOICE_INSTRUCTIONS_FILE` | Shared review and babysit voice/comment instructions file.         | `./instructions/voice.md`                             |
| `PR_WATCH_PROVIDER`                | `codex`, `claude`, or `omp`.                                       | `codex`                                               |
| `PR_WATCH_TARGET`                  | Override the provider's `reviewer-PROVIDER` agent.                 | Provider reviewer                                     |
| `PR_WATCH_REVIEW_POST_MODE`        | Review publication policy: `auto` or `mail`.                       | `auto`                                                |
| `PR_WATCH_REVIEW_INLINE_COMMENTS`  | Publish anchorable findings inline; `false` uses the body only.    | `true`                                                |
| `PR_WATCH_BABYSIT_REVIEWER`        | Exact reviewer to request and await; empty skips that phase.       | —                                                     |
| `PR_WATCH_BABYSIT_SEARCH_QUERY`    | Additional owned-PR GitHub search qualifiers.                      | —                                                     |
| `PR_WATCH_BABYSIT_INSTRUCTIONS`    | Additional babysitting criteria.                                   | CI and valid review feedback                          |
| `PR_WATCH_BABYSIT_TARGET`          | Override the provider's `babysitter-PROVIDER` agent.               | Provider babysitter                                   |
| `PR_WATCH_BABYSIT_STATE_DIR`       | Owned-PR dispatch, event, and heartbeat directory.                 | `.pr-watch/owned-prs`                                 |
| `PR_WATCH_REVIEW_TIMEOUT`          | Base delay before dispatch, in seconds.                            | `0`                                                   |
| `PR_WATCH_REVIEW_JITTER`           | Additional random delay, in seconds.                               | `0`                                                   |
| `PR_WATCH_REVIEW_TIMEOUT_MINUTES`  | Base delay before dispatch, in minutes.                            | `0`                                                   |
| `PR_WATCH_REVIEW_JITTER_MINUTES`   | Additional random delay, in minutes.                               | `0`                                                   |
| `PR_WATCH_LIMIT`                   | Maximum matching PRs per poll.                                     | `30`                                                  |
| `PR_WATCH_MAX_DISPATCHES`          | Maximum new review dispatches per poll.                            | `1`                                                   |
| `PR_WATCH_STATE_DIR`               | Review-request dispatch, event, and heartbeat directory.           | `.pr-watch/review-requests`                           |
| `PR_WATCH_HOOK`                    | Optional executable notification hook.                             | —                                                     |
| `PR_WATCH_HEARTBEAT_STALE_AFTER`   | Status heartbeat staleness threshold, in seconds.                  | `900`                                                 |
| `PR_WATCH_PR_URL`                  | PR URL for direct dispatch or notification commands.               | —                                                     |
| `PR_WATCH_HEAD_OID`                | Known head SHA for direct dispatch/lifecycle recording.            | Queried from GitHub                                   |
| `PR_WATCH_EVENT`                   | Lifecycle event accepted by `notify.sh`; exported to custom hooks. | —                                                     |
| `PUSHOVER_TOKEN`                   | Pushover application token; requires `PUSHOVER_USER_KEY`.          | —                                                     |
| `PUSHOVER_USER_KEY`                | Pushover destination; requires `PUSHOVER_TOKEN`.                   | —                                                     |
| `GC_CITY`                          | Gas City workspace root used to resolve helpers and default state. | Current directory                                     |

## Task reference

Run `task` to list commands.

| Command                              | Purpose                                                     |
| ------------------------------------ | ----------------------------------------------------------- |
| `task init`                          | Install tools, hooks, and local Gas City state.             |
| `task city:init`                     | Initialize missing Gas City and Beads state.                |
| `task city:start` / `task city:stop` | Start a city or stop the supervisor and all managed cities. |
| `task city:resume`                   | Clear Gas City's suspension; enables no watcher.            |
| `task emergency:stop`                | Revoke leases, suspend, force-stop, and verify.             |
| `task emergency:clear`               | Clear only the PR Watch emergency latch.                    |
| `task city:check`                    | Validate the Gas City pack and resolved config.             |
| `task city:recover`                  | Reconcile the managed store and safe GC repairs.            |
| `task review:dispatch -- --pr URL`   | Dispatch one requested-review workflow.                     |
| `task review:once -- [OPTIONS]`      | Poll once for requested reviews.                            |
| `task review:watch -- --minutes N`   | Grant a bounded review-discovery lease.                     |
| `task review:status -- [SCOPE]`      | Join review-request, GitHub, and runner status.             |
| `task babysit:dispatch -- --pr URL`  | Dispatch one owned-PR babysitter directly.                  |
| `task babysit:once -- [OPTIONS]`     | Poll once for owned PRs.                                    |
| `task babysit:watch -- --minutes N`  | Grant a bounded owned-PR discovery lease.                   |
| `task notify -- [OPTIONS]`           | Exercise the notification path directly.                    |
| `task state:clear`                   | Remove the repository's `.pr-watch` state.                  |
| `task check`                         | Validate Gas City configuration and formatting.             |
| `task test`                          | Run watcher and status integration tests.                   |
| `task format` / `task format:check`  | Write or verify repository formatting.                      |

For complete script-level options:

```sh
task review:once -- --help
./scripts/status-review-requests.sh --help
./scripts/dispatch-review.sh --help
./scripts/watch-owned-prs.sh --help
./scripts/dispatch-babysit.sh --help
./scripts/notify.sh --help
```

## Troubleshooting

### No PRs appear

Confirm the authenticated user and the exact GitHub search independently:

```sh
gh api user --jq .login
gh search prs --state open --review-requested @me
```

If a repository, organization, or user scope is configured, confirm that it is accessible and that only one scope is selected.

### Stop every watcher immediately

```sh
task emergency:stop
```

This first sets the publication emergency latch and revokes both leases, then suspends Gas City, force-stops all sessions, and verifies zero active agents and sessions. Recovery is deliberately separate: clear the latch, resume Gas City, and grant an expiring lease only when reviews should run again.

### Watcher status is stale or failed

```sh
jq . .pr-watch/review-requests/heartbeat.json
tail -n 20 .pr-watch/review-requests/events.jsonl | jq .
```

The heartbeat retains the last discovery error. Gas City order history is the source for recurrence health; use an external machine-level dead-man monitor to detect a stopped host or supervisor.

### Gas City status is degraded

```sh
gc status --json | jq .
gc session list --json | jq .
gc doctor
```

GitHub-derived PR status remains available when these probes fail.

### Recover Gas City state or a retained babysitter

Use the supported recovery path for endpoint drift, provider health failures,
and retained Gas City locks:

```sh
task city:recover
```

Do not delete lock files or clear `.pr-watch` as a repair. A live watcher lock
means another poll owns that state directory; stale watcher locks recover on the
next poll. If a babysitter preserved a dirty isolated checkout, locate its
workflow in `dispatches.jsonl`, inspect the session with `gc session list` and
`gc session logs SESSION_ID`, then resume it with `gc session attach SESSION_ID`.
The retained checkout is evidence and must not be discarded implicitly.

## Hardening decisions

- The complete project toolchain and both imported Gas City packs are pinned.
- Bootstrap always reconciles the one supported supervisor-managed Dolt store;
  no per-city API endpoint is configured.
- The imported `beads-health` and `dolt-health` orders already run every 30
  seconds. GitHub discovery stays at five minutes because it is business work,
  not a health probe.
- Lifecycle JSON is produced by scripts from validated events and probed data.
  Agent prose is never parsed as machine state.
- A failed dispatch attempt consumes the one-hour safety budget. Malformed local JSONL lines
  are reported through `local_state.errors` without hiding valid evidence.
- Normal session retirement uses Gas City's lifecycle. `task emergency:stop`
  deliberately force-stops sessions and verifies the result.
- Mail approval gates deliberately have no expiry, so waiting is unbounded on
  purpose: a late reply still publishes safely because the head, draft digest,
  and thread bindings—not recency—are what make publication correct. Instead of
  a timeout, which would silently discard a draft the reviewer was about to
  approve, a gate is closed only on a fact that makes it unpublishable: the
  human declined, a new head superseded it, or the PR is closed or merged.

### A reviewed PR still looks dispatched

GitHub is authoritative. Confirm that the authenticated reviewer posted against the current head SHA. A review of an older commit does not mark the new head reviewed.

### Force a re-review

Push a new commit so the PR has a new head. Changing review criteria or clearing local state does not bypass a current-head review recorded on GitHub.

## Workflow details

1. The watcher requires exactly one repository-owner scope and adds the configured review-requested filter (default `@me`) and search query.
2. It reads each current head SHA and skips an existing PR/head/policy dispatch identity.
3. After any configured delay, it revalidates the review request and head.
4. By default, it confirms every required GitHub check is satisfied and that the head did not change during the check.
5. Immediately before dispatch, it rechecks the head and submitted reviews and skips a current-head review by the authenticated user.
6. The central safety gate checks the emergency latch and rolling-hour budget, then issues a single-use authorization bound to that PR before dispatching the formula.
7. The reviewer inspects the PR with `gh pr view` and `gh pr diff`. In `mail` mode it mails the exact draft to `human` and passively waits for an explicit approval reply.
8. The publish helper rechecks scope, emergency state, expiry, PR/head/draft binding, mail approval when required, and single use before posting. It also closes a mail draft that can never publish—declined, superseded by a new head, or belonging to a closed or merged PR—so no draft is retried forever.
9. The reviewer records the `reviewed` lifecycle event; optional Pushover or custom hooks run afterward.

## CAO implementation (experimental)

The `cao/` directory contains a self-contained PR Watch implementation using CLI Agent Orchestrator (CAO), parallel to the Gas City pipelines. Run `task cao:init` to install its profiles and start the local dashboard.

Use `task cao:review:once` for a one-shot review-request poll, or `task cao:review:watch -- --minutes 60` for bounded recurring discovery. For approval-gated reviews, run `task cao:review:pending`, inspect the draft, then publish it with `task cao:review:approve -- --pr URL`.

The CAO dashboard is available at `http://localhost:9889`. The default provider is `opencode`; supported providers are `opencode`, `claude`, `codex`, and `mock`; CAO has no `omp` provider. See [`cao/README.md`](cao/README.md) for the orchestrator guide and [`cao/example.env`](cao/example.env) for configuration.

Rate-sensitive CAO commands must be invoked as `task --exit-code cao:review:dispatch -- ...` to preserve the dispatcher's exit 75; unflagged Task 3.52 remaps nonzero task failures.

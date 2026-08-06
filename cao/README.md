# CAO PR Watch

This directory is a self-contained implementation of PR Watch on [CLI Agent Orchestrator](https://github.com/awslabs/cli-agent-orchestrator) (CAO). It runs beside, not instead of, the Gas City implementation at the repository root. Its runtime configuration, CAO data, work directories, and watcher evidence remain under `cao/`, so either implementation can be removed independently.

## Architecture

`Taskfile.yaml` is the root-facing `task cao:*` facade. It starts `scripts/with-env.sh`, which strips inherited PR Watch configuration before starting `RuntimeTaskfile.yaml`. The runtime Taskfile owns `cao/.env` through Task's dotenv parser and anchors `CAO_HOME_DIR` at `cao/.cao`.

The implementation has two pipelines:

- **Review requests** discover eligible PRs, apply scope/check/direct-request gates, issue a head-bound authorization, then launch a `pr-watch-reviewer` CAO session.
- **Owned PR babysitting** discovers the authenticated user's PRs, applies the same scope and emergency-stop gates, and launches a `pr-watch-babysitter` session to work CI and review feedback. Babysitters never publish reviews; a new head is re-dispatched only after its prior session is no longer live.

Discovery state is JSONL plus heartbeat files in `cao/.pr-watch/`; CAO sessions and profiles are in `cao/.cao/`. Both pipelines use shared bare mirrors in `cao/.work/mirrors/` and per-dispatch checkouts in `cao/.work/checkouts/`; babysitter checkouts are branch-mode and committable. `task cao:sessions:reap` evicts unused checkouts after `PR_WATCH_WORK_GRACE_SECONDS` (24 hours by default), except `.pr-watch-pinned` blocked babysitter checkouts, which are released with `task cao:babysit:release -- --pr URL`. Set `PR_WATCH_LOCAL_CLONES` to colon-separated directories containing existing clones to seed mirrors with read-only hardlinks.

Changed-file static analysis is deliberately not run in review checkouts. Fresh checkouts lack each PR's dependencies, which makes type-analyzer absence unreliable and installing those dependencies would execute untrusted code. CI annotations were also measured as non-actionable for the configured repository. No analyzer or annotation result is used as negative evidence; only an existing diagnostic may suppress a duplicate finding.

## Setup

```sh
cp cao/example.env cao/.env
# Configure exactly one scope in cao/.env:
# PR_WATCH_REPOSITORY=OWNER/REPOSITORY

# From the repository root:
task cao:init
```

`cao:init` installs the two profiles into the project-local CAO home and starts the dashboard server. It is idempotent.

```sh
task cao:server:status
task cao:dashboard
```

The dashboard is `http://localhost:${CAO_SERVER_PORT:-9889}`. It is observability for sessions; publishing remains controlled by the safety gates and approval CLI.

## Providers

`opencode` is the default provider. `claude`, `codex`, and `mock` are explicit alternatives; `omp` is not a CAO provider.

```dotenv
# cao/.env
PR_WATCH_PROVIDER=opencode
```

Set an optional model value in `cao/.env` to pin that agent type; leave it empty (the default) to let its provider select its currently active model. With `opencode`, the model must be an exact `provider/model` value from `opencode models`.

OpenCode effort is a separate variant, not a colon suffix on the model. It requires an explicit corresponding model. `high` and `max` are common variants; available variants depend on the model and provider.

```dotenv
PR_WATCH_REVIEW_MODEL=anthropic/claude-sonnet-4-6
PR_WATCH_REVIEW_EFFORT=high
PR_WATCH_REVIEW_ESCALATION_MODEL=anthropic/claude-opus-4-6
PR_WATCH_REVIEW_ESCALATION_EFFORT=max
PR_WATCH_BABYSIT_MODEL=
PR_WATCH_BABYSIT_EFFORT=
PR_WATCH_BABYSIT_ESCALATION_MODEL=
PR_WATCH_BABYSIT_ESCALATION_EFFORT=
```

Effort settings require `PR_WATCH_PROVIDER=opencode`; CAO's other providers do not receive an OpenCode variant. `--model`, `--effort`, `--escalation-model`, and `--escalation-effort` override the corresponding values for one `review` or `babysit` command.

CAO maps these public names to its provider values:

| PR Watch value | CAO provider   |
| -------------- | -------------- |
| `opencode`     | `opencode_cli` |
| `claude`       | `claude_code`  |
| `codex`        | `codex`        |
| `mock`         | `mock_cli`     |

The selected provider must be installed and authenticated in the environment where `cao-server` creates its terminal. `mock` is intended for tests; it is not a replacement for a real provider binary when exercising a live CAO session.

## Terminal backend

CAO defaults to `herdr`. Every review and babysitter CAO session becomes a workspace in the single Herdr session named by `PR_WATCH_HERDR_SESSION` (default: `pr-watch`), keeping all PR Watch agents together while preserving their CAO session names. Install Herdr first:

```sh
brew install herdr
```

```dotenv
# cao/.env
PR_WATCH_TERMINAL_BACKEND=herdr
PR_WATCH_HERDR_SESSION=pr-watch
```

CAO starts the configured Herdr session when needed. Attach to its TUI with `herdr --session pr-watch`; each CAO agent session appears as a workspace. To retain CAO's traditional backend instead, set `PR_WATCH_TERMINAL_BACKEND=tmux`. Changing either setting restarts the project-local CAO server on its next `task cao:server:start`.

## Review requests

One-shot discovery uses the scope in `cao/.env`, or an explicit command scope:

```sh
task cao:review:once
task cao:review:once -- --repo OWNER/REPOSITORY
task cao:review:once -- --org ORGANIZATION
task cao:review:once -- --user USER
```

Bounded recurrence is foreground-only. It rejects `--all-repositories` and stops at the requested deadline:

```sh
task cao:review:watch -- --minutes 60
task cao:babysit:watch -- --minutes 60
```

Dispatch one known PR without polling:

```sh
task cao:review:dispatch -- \
  --pr https://github.com/OWNER/REPOSITORY/pull/NUMBER \
  --provider opencode \
  --post-mode approval
```

The review safety gate is fail-closed. It binds authorization to the canonical PR URL, current head, configured scope, policy, and optional direct reviewer; it enforces an emergency latch and a rolling hourly dispatch budget.

Task 3.52 normally maps failed commands to a generic Task error. To receive the review dispatcher's rate-limit exit code 75, use:

```sh
task --exit-code cao:review:dispatch -- --pr URL --provider opencode
```

## Approval workflow

`auto` publication posts a validated review directly. `approval` stages an immutable draft revision locally, notifies the configured hook, and keeps the detached CAO session available for human follow-up. Continue the same reviewer through the project-scoped CAO command. With the default Herdr backend, attach to the shared Herdr session; with `tmux`, attach to the named tmux session.

```sh
# List and inspect the latest locally staged revision.
task cao:review:pending
task cao:review:show -- --pr URL

# Ask the same reviewer to investigate or revise.
task cao:review:send -- SESSION_NAME "Re-check the fallback behavior"
herdr --session pr-watch
# Or when PR_WATCH_TERMINAL_BACKEND=tmux:
tmux attach -t SESSION_NAME

# Publish the latest revision, or pin the exact digest shown by review:show.
task cao:review:approve -- --pr URL
task cao:review:approve -- --pr URL --digest SHA256

# Close the approval and its CAO session without posting.
task cao:review:decline -- --pr URL
```

Each changed draft is retained by digest. Approval without `--digest` selects the latest staged revision; supplying a digest selects that exact staged revision. At approval time, PR state, head SHA, configured scope, optional direct reviewer, selected draft digest, emergency latch, and single-use authorization are rechecked. Approval, decline, a stale or closed PR, or a removed direct review request closes the CAO session. `sessions:reap` preserves live, healthy sessions while their approval remains pending; failed or orphaned sessions remain reapable.

## Babysitting

```sh
task cao:babysit:once
task cao:babysit:dispatch -- --pr URL --reviewer USERNAME
task cao:babysit:watch -- --minutes 60
```

A babysitter works in its CAO per-PR directory. It may make minimal, verified fixes and push to the PR source branch, but must not merge, force-push, dismiss reviews, or publish a review on anyone's behalf.

## Operations and safety controls

```sh
# Sessions and local service.
task cao:sessions
# Latest discovery result and the event history explaining rejected candidates.
task cao:review:heartbeat
task cao:review:events

task cao:sessions:reap
task cao:shutdown
task cao:server:stop

# Emergency stop prevents new review authorization and shuts down sessions.
task cao:emergency:stop
task cao:emergency:clear

# Clear the review dispatch rate-limit timestamp without clearing other state.
task cao:review:budget:clear

# Remove CAO-local watcher state only; profiles and root Gas City state remain.
task cao:review:state:clear
task cao:babysit:state:clear
task cao:state:clear
```

`sessions:reap` removes eligible completed, failed, stalled, and tmux-orphaned PR Watch sessions. It preserves live, healthy reviewer sessions with a pending approval. `shutdown` applies to the project-local CAO home, not another project's CAO data. An emergency clear does not restart the server or any watcher.

CAO prefixes live session names with `cao-`. Names identify work type, repository, pull request, and initial revision, for example `cao-review-acme-widgets-7-a1b2c3d4e5f6` or `cao-babysit-acme-widgets-7-a1b2c3d4e5f6`.

## Configuration and notifications

[`example.env`](example.env) is the complete CAO configuration reference. Keep credentials and `cao/.env` untracked.

`PR_WATCH_TERMINAL_BACKEND` accepts `herdr` (default) or `tmux`. For Herdr, `PR_WATCH_HERDR_SESSION` sets one shared multiplexer session for every CAO PR Watch agent; it defaults to `pr-watch`. Herdr must be installed, working, and on `PATH`; set the backend to `tmux` when it is unavailable.

`PR_WATCH_REVIEW_INSTRUCTIONS_FILE` is composed before `PR_WATCH_REVIEW_INSTRUCTIONS`; the inline value therefore takes precedence. The babysitter equivalents are `PR_WATCH_BABYSIT_INSTRUCTIONS_FILE` and `PR_WATCH_BABYSIT_INSTRUCTIONS`. `PR_WATCH_VOICE_INSTRUCTIONS_FILE` supplies shared voice rules for both pipelines, while `PR_WATCH_VOICE_INSTRUCTIONS` is appended afterward under an explicit precedence marker. The corresponding `--instructions`, `--instructions-file`, `--voice-instructions`, and `--voice-instructions-file` options follow the same order.

Set `PR_WATCH_NOTIFICATION_METHODS` to a comma-separated list of `hook`, `pushover`, and `macos`; methods run independently, so `pushover,macos` reaches both. `hook` invokes `PR_WATCH_HOOK`; `pushover` requires both `PUSHOVER_TOKEN` and `PUSHOVER_USER_KEY`; `macos` posts a local system notification through `osascript`. With no methods configured, CAO selects `hook` when `PR_WATCH_HOOK` is set or `pushover` when both Pushover credentials are set.

Every configured method receives `dispatched`, `approval-requested`, `reviewed`, `babysit-ready`, `babysit-blocked`, and `permission-required` lifecycle events. A `permission-required` event is emitted once when CAO reports a session as `waiting_user_answer`; it includes the local dashboard URL. Run a bounded watcher (which reaps sessions every `PR_WATCH_POLL_SECONDS`) or `task cao:sessions:reap` to observe and notify on prompts.

## Troubleshooting

- `Specify exactly one scope` — configure exactly one scope in `cao/.env`, or pass `--repo`, `--org`, or `--user` to a one-shot command.
- `PR_WATCH_TERMINAL_BACKEND=herdr requires a working herdr executable` — install it with `brew install herdr`, or set `PR_WATCH_TERMINAL_BACKEND=tmux` and run `task cao:server:start`.
- Provider startup/authentication failure — authenticate the selected provider in the terminal environment used by CAO, then restart with `task cao:server:stop` and `task cao:server:start`.
- Review dispatch rate limit — wait for the rolling hour or use the documented `--exit-code` Task invocation when automation needs exit 75.
- Dashboard unavailable — run `task cao:server:status`; if necessary, stop then start the CAO server and inspect `cao/.cao/server.log`.
- Pending draft cannot publish — inspect it with `review:show`; a changed head, closed PR, removed direct reviewer, scope change, or emergency stop intentionally prevents publication.

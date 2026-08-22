# Orchestrator Evaluation

Dated 2026-08-04. Compares the two PR Watch implementations (`gascity/` on Gas City,
`cao/` on AWS Labs CLI Agent Orchestrator), then evaluates alternatives against a
broader goal: orchestrating long-lived local agent work on local compute.

Evidence is cited as `path:line`. Claims not directly observed are marked `[INFERENCE]`.

For the portable, project-agnostic version of the CAO lessons here — including backlog
polling, scheduling, and a Temporal integration sketch — see
[`cao-orchestration-patterns.md`](cao-orchestration-patterns.md).
For the OpenHands feasibility assessment and bounded reviewer spike, see
[`openhands-evaluation-plan.md`](openhands-evaluation-plan.md).

## Evaluation context

This is not a product. The repository is a testbed for judging orchestrators so they
can be reused for other work:

- Ralph-looping a backlog.
- Long-lived background tasks (the PR babysitter here) where the _agent itself_ must
  not sit and poll, because idle polling burns tokens for nothing.
- Work tracked in whatever the project already uses: Backlog.md, Linear, GitHub
  Issues — not necessarily beads.

That last point matters. It means work-tracking must be pluggable, and an orchestrator
that hard-couples to its own tracker is a liability rather than a feature.

## Verdict

Keep **CAO**. Drop **Gas City**. Do not adopt a third orchestrator yet.

The decisive measurement: both implementations use their orchestrator for exactly one
verb — _launch a CLI agent with a prompt string_. Everything else is hand-written
Python that is ~80% byte-identical across the two trees.

|                                | Gas City                                                                                                                 | CAO                                                                                |
| ------------------------------ | ------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------- |
| Orchestrator CLI verbs invoked | ~25 (`sling`, `mail`, `bd`, `order`, `supervisor`, `beads`, `dolt`, `event`, `suspend`, …)                               | **6** (`launch`, `install`, `session list`, `shutdown`, `--version`, `cao-server`) |
| Local orchestrator state       | **173 MB** (`gascity/.beads`, Dolt)                                                                                      | 408 KB (`cao/.cao`)                                                                |
| Runtime deps                   | tmux, git, jq, pgrep, lsof, dolt >=2.1, bd, flock, ICU                                                                   | tmux, python, uv                                                                   |
| Bootstrap                      | supervisor daemon + Dolt identity + `brew install flock` + managed-store reconcile (`gascity/scripts/preflight.sh:7-49`) | `cao install` x2 + a local server                                                  |
| Hand-built regardless          | discovery, dedupe, policy hash, heartbeats, rate limit, authorization, publication, notification                         | identical                                                                          |

Measured duplication across the eight twin files: Gas City 2510 lines / 479 changed,
CAO 2562 / 475 — about 80% unchanged on both sides. Divergence concentrates in
`dispatch_*.py`, i.e. the launch call. Conservatively ~70-80% of each implementation
is orchestrator-agnostic `gh`/GitHub/state/safety logic that survives dropping either
runtime.

## Why Gas City loses

The lived experience (flimsy, beads hard to track, UI does not show where things hang,
weak opencode/omp support) is corroborated by the code.

**Beads is not load-bearing here.** Despite a 173 MB Dolt database and a managed
supervisor topology, the only bead writes in the whole pipeline are two prompt-embedded
lines telling the agent to close its own work item (`gascity/formulas/pr-review.toml:79-80`).
PR truth lives in local JSONL either way. A versioned SQL database is being paid for and
not used.

**Two reconcilers exist to patch orchestrator-induced failure modes.** The mailbox
approval gate strands:

> "Reviewer agents are singletons (`max_active_sessions = 1`), so the reconciler drains
> that session once demand reaches zero, and the human's reply bead stays addressed to
> the retired session's ephemeral ID. No live session then owns the reply, so the
> approval strands." — `gascity/scripts/reconcile_review_approvals.py:4-8`

Plus `reconcile_review_completions.py:4-6` for an agent exiting after publication.
Both reconcilers exist _because_ the work was pushed into orchestrator primitives.

**Session identity leaks.** Formula steps do not claim sessions, so metadata must be
hand-stamped or the dashboard reports `session_unresolved`
(`gascity/scripts/review_safety.py:256-269`). This is the "UI does not show what is
going wrong" complaint, in source form.

**A real safety defect.** Gas City swallows a corrupt rate-limit budget and proceeds to
dispatch:

```python
# gascity/scripts/review_safety.py:222-231
except (FileNotFoundError, json.JSONDecodeError, OSError):
    budget = {}          # -> previous is None -> no rate check -> dispatch allowed
```

CAO fails closed on every malformed variant — non-object, missing key, bool,
non-finite (`cao/scripts/review_safety.py:228-242`).

## Why CAO wins

Small surface, Python all the way down, and its human-approval design is structurally
better: write an immutable draft to disk, exit the session, let a human run
`task cao:review:approve` later. Zero reconcilers, no stranding failure mode. It is
better precisely because it used the orchestrator _less_.

CAO is a subprocess launcher with a session registry and a web UI. That is a fair trade
for this workload. Gas City's extra primitives (orders, leases, mailbox, nudge,
supervisor reconcile) are genuinely more capable, but every feature actually being used
is portable Python, and the primitives that are not portable produced the two
reconcilers.

## Can CAO's gaps be scripted around in Python?

Mostly yes. This was verified against the installed source at
`~/.local/share/uv/tools/cli-agent-orchestrator/lib/python3.14/site-packages/cli_agent_orchestrator`
(version 2.4.1) and the live server on port 9889.

### What CAO gives a reaper

`TerminalStatus` (`models/terminal.py:14-23`):

```
UNKNOWN | IDLE | PROCESSING | COMPLETED | WAITING_USER_ANSWER | ERROR
```

`WAITING_USER_ANSWER` is genuinely useful — it distinguishes "blocked on a prompt" from
"working", which is most of what a babysitter reaper needs.

HTTP surface (`api/main.py`), all localhost:

| Route                                               | Use                                      |
| --------------------------------------------------- | ---------------------------------------- |
| `GET /sessions`                                     | backend/tmux session records             |
| `GET /sessions/{name}/terminals`                    | terminals in a session                   |
| `GET /terminals/{id}`                               | metadata + live `status` + `last_active` |
| `GET /terminals/{id}/output?mode=full\|last`        | read agent output without attaching tmux |
| `POST /terminals/{id}/input?message=...`            | inject a prompt into a live session      |
| `POST /terminals/{id}/exit`                         | provider-specific graceful exit          |
| `DELETE /terminals/{id}`, `DELETE /sessions/{name}` | hard kill                                |
| `WS /terminals/{id}/ws`                             | raw PTY stream                           |

CLI equivalents include `cao session send SESSION MESSAGE [--terminal ID] [--async]`,
which means an external scheduler **can wake a parked agent instead of launching a new
one**. That is the single most important capability for token-efficient long-lived work.

### The two real gaps

1. **`cao session list --json` omits every timestamp.** It emits only
   `{session, conductor:{id, agent_profile, provider, status}, terminal_count}`
   (`cli/commands/session.py:72-105`). The current reaper
   (`cao/scripts/reap-sessions.sh:38-52`) keys off that shape and so can only ever see
   `COMPLETED`. Fix: stop using the CLI, poll
   `GET /sessions/{name}/terminals` then `GET /terminals/{id}`, which _does_ return
   `last_active` (`services/terminal_service.py:918`, `clients/database.py:922-923`).

2. **`last_active` is not an activity timestamp.** It is updated only on
   `send_input` / `send_special_key` (`services/terminal_service.py:1061`, `:1126`) —
   i.e. when _you_ talk to the agent, not when the agent does work. So it cannot measure
   agent-side staleness on its own.

Status is derived from provider-specific pattern matching over a rolling PTY buffer
(`services/status_monitor.py`), not process liveness or heartbeats. Consequently CAO
alone cannot distinguish "thinking quietly" from "hung", nor "idle" from "process dead".

### Reaper: built and verified

Compose three signals CAO already exposes, plus one it does not:

| Condition           | Detection                                                                                            |
| ------------------- | ---------------------------------------------------------------------------------------------------- |
| Completed           | `status == COMPLETED` -> `DELETE /sessions/{name}` (today's behavior)                                |
| Blocked on a prompt | `status == WAITING_USER_ANSWER` -> notify, or `POST /input` to unblock                               |
| Errored             | `status == ERROR` -> record + reap                                                                   |
| **Hung**            | hash `GET /terminals/{id}/output?mode=full`; unchanged hash across N polls + `PROCESSING` -> stalled |
| **Orphaned**        | tmux session or provider PID absent while a DB record persists -> reap                               |

The output-hash approach is the load-bearing addition: it synthesizes the activity
timestamp CAO does not keep. The plugin system (`plugins/events.py`:
`post_send_message`, `post_create_session`, `post_kill_session`,
`post_create_terminal`, `post_kill_terminal`) can record lifecycle timestamps, but
emits no output/status/idle event, so it cannot replace polling.

**This is no longer hypothetical — it is implemented in this repo.**
`cao/scripts/reap_sessions.py` polls the HTTP API, disposes of every state in the table
above, and persists stall evidence to `.pr-watch/control/session-activity.json`.
`cao/scripts/reap-sessions.sh` is now a thin wrapper, so `watch-loop.sh` and
`task cao:sessions:reap` are unchanged. The old CAO-2.4.1 CLI-JSON-shape coupling
flagged in that script's own comment is gone.

Two safety choices worth noting, both covered by tests:

- `WAITING_USER_ANSWER` is _never_ reaped. Killing an agent that is waiting on a human
  is the one unrecoverable mistake a reaper can make.
- An empty `tmux list-sessions` result is treated as "tmux unavailable", not "everything
  is orphaned", so a tmux hiccup cannot cascade into reaping every live session.

`cao/tests/test_reap_sessions_cao.py` covers all 10 cases (completed/error reaped,
blocked preserved, stall clock restarting on output change, stale reap, orphan reap,
tmux-unavailable safety, dry-run, state pruning, profile filtering, argument
validation). Full suite: 62 tests passing, `task check` clean.

**Answer to the question as asked:** yes — idle, orphaned, hung, blocked, and errored
sessions are all reapable in Python on supported surfaces. Nothing required forking CAO.
This is the strongest evidence for staying: the gap was real, and it closed in one file.

## gh-aw on local compute

`github/gh-aw` (4.9k stars, MIT, GitHub official) has the safety model this repo
hand-built: read-only by default, writes only through sanitized `safe-outputs`. Its
`submit-pull-request-review` and `create-pull-request-review-comment` outputs are
precisely this pipeline's contract — inline findings plus one consolidated review, with
the agent unable to write to GitHub directly
(`docs/src/content/docs/reference/safe-outputs.md:873-887`). That would delete most of
`review_safety.py`.

**But it cannot run on your Mac. This is a hard compile-time rejection, not a caveat.**

```go
// pkg/workflow/runs_on_validation.go:57-70
if strings.HasPrefix(lower, "macos-") || strings.EqualFold(lower, "macos") {
    return formatCompilerError(markdownPath, "error",
        fmt.Sprintf("%s includes unsupported runner '%s'.\n\n"+
            "Agentic workflows require Linux containers and container jobs. "+
            "Use a Linux runner label or runner-group configuration instead.\n\n"+
            "Example: runs-on: [self-hosted, linux, x64]\n\n"+ ...
```

The file header states why: "agentic workflows rely on containers to provide a secure
sandbox, and GitHub-hosted macOS runners do not support container jobs which are
required for the Agent Workflow Firewall"
(`pkg/workflow/runs_on_validation.go:1-10`). Validation covers `runs-on`,
`runs-on-slim`, `safe-outputs.runs-on`, and
`safe-outputs.threat-detection.runs-on` — every escape hatch is closed.

`runs-on: [self-hosted, linux, x64]` _is_ supported, so self-hosted local compute works
— on Linux. Your options are therefore a Linux box or VM, not the M4 Pro directly.

There is also no local execution mode:

- `gh aw compile` only emits Actions lock YAML.
- `gh aw run` dispatches to GitHub and monitors the run.
- `gh aw trial` creates a _temporary private GitHub repo_ and runs there
  (`pkg/cli/trial_command.go:18-31`); only `--dry-run` stays local, and it merely
  previews.
- `gh aw mcp-server` exposes CLI commands (status, compile, logs, audit) to MCP clients
  (`pkg/cli/mcp_server_command.go:10-35`). It is a control surface, not an execution
  engine.

Two further constraints:

- Actions jobs are bounded (GitHub-hosted max 6h; self-hosted max 5 days). A multi-day
  "babysit until merged" agent must become many short event/schedule-triggered runs with
  state carried between them via repo-memory, which persists files on a Git branch and
  auto-commits after each run (`docs/src/content/docs/reference/repo-memory.md:8-19`).
  That is a redesign of the babysitter, not a port.
- Inference cost is unchanged. Free runner minutes do not make model calls free.

Verdict: **ruled out for local Mac compute.** Revisit only if you acquire a Linux
host, in which case it is the best home for stateless event-triggered work
(review-on-push, triage, scheduled hygiene) — never for a resident babysitter.

## Temporal for local agent orchestration

Temporal is the only option here that directly solves the durability problem, and the
answer to "can I script local setups easily" is yes.

Local setup:

```sh
brew install temporal
temporal server start-dev --db-filename ~/.temporal/pr-watch.db
# gRPC 7233, Web UI 8233
```

Without `--db-filename`, executions are lost when the process dies; with it, state
survives restarts. Docs warn the dev server is not a production deployment, but for a
single developer on one machine it is sufficient. A worker is a separate process you
must also run.

The shape for this exact workload:

```python
@workflow.defn
class BabysitPR:
    def __init__(self) -> None:
        self._approved = False

    @workflow.signal
    def approve(self) -> None:          # human gate; unbounded wait
        self._approved = True

    @workflow.query
    def status(self) -> dict: ...        # visible in the Web UI

    @workflow.run
    async def run(self, pr_url: str) -> None:
        while True:
            snap = await workflow.execute_activity(
                check_github, pr_url,
                start_to_close_timeout=timedelta(seconds=30),
            )
            if snap.delta:               # only spend tokens on a real change
                await workflow.execute_activity(
                    run_agent, snap,
                    start_to_close_timeout=timedelta(hours=12),
                    heartbeat_timeout=timedelta(minutes=2),   # <- hang detection
                )
            if snap.needs_approval:
                await workflow.wait_condition(lambda: self._approved)
            await asyncio.sleep(timedelta(minutes=5))          # durable timer
```

What each primitive buys, mapped to a current hand-rolled part:

| Temporal primitive                           | Replaces                                    |
| -------------------------------------------- | ------------------------------------------- |
| `heartbeat_timeout` + `activity.heartbeat()` | the hang detection CAO cannot do            |
| durable `asyncio.sleep` timer                | `watch-loop.sh` deadline loop, cron orders  |
| `wait_condition` on a Signal                 | mail gate **and both Gas City reconcilers** |
| `RetryPolicy`                                | hand-rolled retry/backoff                   |
| Workflow history                             | `events.jsonl`, `heartbeat.json`            |
| Workflow ID uniqueness                       | `watch.lock`, dedupe identity files         |

Token efficiency is exactly the model wanted: cheap `gh` activities on a durable timer,
expensive agent activity only on a delta. The agent never polls, so it never burns
tokens waiting.

Honest costs:

- **Workflow code must be deterministic.** No network I/O, no filesystem, no clock, no
  global mutation in workflow bodies; all of that moves into Activities. The SDK sandbox
  fails the Workflow Task on nondeterministic calls. Existing `gh` calls, JSONL writes,
  and locks all become Activities.
- **Activities are at-least-once.** A worker crash after success but before reporting
  re-runs the Activity, so launching an agent must be idempotent or dedupe-guarded.
- **Cancellation is cooperative.** `heartbeat_timeout` detects the hang; your Activity
  code must observe `activity.is_cancelled()` and `proc.terminate()` the child itself.
  Temporal will not reap a subprocess for you.
- **History limits.** Warnings at 10,240 events, termination past 51,200; a
  months-long babysitter needs `continue_as_new` (guarded by
  `workflow.info().is_continue_as_new_suggested()`).
- Learning curve is real: determinism, versioning/patching for long-running workflows,
  and a worker process to supervise.

The Web UI genuinely delivers what is wanted: list and filter executions, full history
timeline, pending activities, worker polling status, call-stack queries; and from the UI
you can send a Signal or Update, request cancellation, reset, or terminate. Approvals
can be clicked from the UI, or scripted:

```sh
temporal workflow signal --workflow-id babysit-pr-123 --name approve
```

Verdict: Temporal is the right tool for **durable long-lived** work and the honest
answer for the babysitter. It is a heavier commitment and it is _not_ an agent
orchestrator — it schedules and durably tracks; CAO still launches the agent. They
compose: Temporal as the control plane, CAO as the launcher.

## Recommendations

**Now — consolidate on CAO.**

1. Delete `gascity/`. Every safety fix currently has to land twice and already did not
   (the budget-parse divergence). Port forward first: status join, review revert,
   blocklists, jitter/delay, `--all-repositories`. All are orchestrator-agnostic Python.
2. ~~Rewrite the reaper against the HTTP API.~~ **Done** — `cao/scripts/reap_sessions.py`
   handles `COMPLETED`, `ERROR`, `WAITING_USER_ANSWER`, output-hash staleness, and
   orphans. The "hung sessions never die" gap is closed without leaving CAO.
3. Put the launcher behind one function — `launch(profile, prompt, workdir) -> session_id`
   — which is approximately all either orchestrator provides today. That is the entire
   cost of switching later, and it makes the Temporal question cheap to answer.
4. `PR_WATCH_SESSION_STALL_SECONDS` is consumed as the reaper terminal-stall threshold.

**Next — one spike each, time-boxed.**

- _Ralph-looping a backlog_: this is a scheduler problem, not an orchestrator problem.
  Try it on the CAO adapter plus a tracker adapter (Backlog.md / Linear / GitHub Issues)
  behind one `next_task()` interface. Do not adopt a tracker-coupled orchestrator; that
  is the Gas City/beads mistake repeated.
- _gh-aw_: **no spike.** Ruled out by `pkg/workflow/runs_on_validation.go:57-70` until
  you have a Linux host. Reconsider only then, and only for stateless event-triggered
  automation alongside CAO.
- _Temporal_: one workflow — babysit a single PR — using `heartbeat_timeout` and a
  Signal approval gate. If durability and the UI feel worth the determinism tax, promote
  it to the control plane and keep CAO as the launcher.

**Do not adopt** LangGraph, CrewAI, or Microsoft Agent Framework. They orchestrate LLM
graph steps; this workload orchestrates whole CLI agent processes. Wrong layer.

`sortie-ai/sortie` (Apache-2.0, Go, SQLite) is the closest single-binary domain match —
tracker to session, stall detection, timeout enforcement, retries, CI-feedback and
review-comment contracts already specified. Small project; read
`docs/architecture/19-failure-model-and-recovery-strategy.md` before betting on it. It
is the fallback if Temporal's determinism tax proves too high.

## Summary

The orchestration layer is thin by nature: a launcher, a scheduler, and durable state.
CAO is a good launcher. Temporal is a good scheduler with durable state. Gas City tried
to be all three plus a work tracker, and the cost showed up as 173 MB of Dolt, nine
runtime dependencies, two reconcilers, and a dashboard that could not say where things
were stuck.

Stay on CAO, keep the Python core — it _is_ the product — and put the launcher behind
one function so the next decision costs a day instead of a rewrite.

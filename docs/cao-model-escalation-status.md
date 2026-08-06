# CAO Model Escalation Status

## Implemented

Commit `c25be86` adds optional stronger-model consultations to both CAO pipelines.

- `pr-watch-reviewer` and `pr-watch-babysitter` receive the CAO MCP server.
- `pr-watch-consultant` is read-only and has no MCP server grant, so it cannot write, publish, delegate, or escalate.
- `--escalation-model` and the matching `PR_WATCH_*_ESCALATION_MODEL` variables flow through dispatchers and watchers.
- An empty value renders as `Escalation model: none`, installs no consultant, and leaves escalation disabled.
- A configured value installs the consultant, is included in the policy hash, and is passed to `handoff` at runtime.
- Profile installation explicitly passes the mapped CAO provider. `cao:init` now installs all three PR Watch profiles through `scripts/install_profiles.py`.

`task cao:test` and `task check` passed after the implementation.

## Verified installation behavior

`task cao:init` installed all three profiles under `~/.aws/opencode/agents/`. The generated OpenCode configuration enabled `cao-mcp-server` and granted it only to reviewer and babysitter. A standalone `opencode run --agent pr-watch-consultant` resolved the profile and returned `READY` without fallback.

## Blocked live verification

Live OpenCode `handoff` is blocked by CAO 2.4.1. The consultant terminal is created in the reviewer's session, but it stays at the OpenCode welcome screen and never receives the handoff question. The caller retries once, then continues without consultation as instructed by its profile.

CAO logs show this sequence:

```text
Failed to get output from terminal <id>: No completion marker found after last user message
POST /terminals/run-step HTTP/1.1" 404 Not Found
```

The live OpenAPI schema includes `/terminals/run-step`; the 404 comes from CAO's failure mapping after output extraction, not from a missing route. The worker process received an OpenCode `--model claude-opus-4-6` argument after the handoff requested `anthropic/claude-opus-4-6`. The model normalization is observed but its cause and relation to the lost prompt are unconfirmed.

Upstream report: [awslabs/cli-agent-orchestrator#562](https://github.com/awslabs/cli-agent-orchestrator/issues/562).

Smoke sessions were deleted without publishing anything. `task cao:sessions:reap -- --dry-run` then reported no PR Watch terminals.

## Resume checklist

1. Upgrade CAO or apply an upstream fix for OpenCode `handoff` prompt delivery. Re-run a minimal OpenCode handoff before testing PR Watch.
2. Run `task cao:init` to materialize the three current profiles.
3. Run `task cao:review:dispatch -- --pr <PR_URL> --post-mode approval --escalation-model <MODEL>`. Use an authorized, disposable review request. Approval mode prevents publication.
4. Wait until the reviewer is ready, then request one narrowly scoped consultant handoff with exact checkout paths and line references.
5. Confirm server logs show `POST /terminals/run-step` returning 200, the worker uses `pr-watch-consultant`, and its answer is relayed to the reviewer.
6. While the worker is alive, run `task cao:sessions:reap -- --dry-run`. The consultant must not appear because `reap_sessions.PROFILES` deliberately excludes it.
7. Close the approval-gated smoke session with `task cao:review:decline -- --pr <PR_URL>`. If no draft was created, delete only that CAO session through the local CAO API.

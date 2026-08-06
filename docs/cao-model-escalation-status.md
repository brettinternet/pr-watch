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

## Verified Claude Code fallback

The same end-to-end handoff succeeds with a Claude Code reviewer. A live approval-mode dispatch used `--provider claude` and `--escalation-model opus`. Its task message carried `Escalation model: opus`; the reviewer called `handoff` with the read-only consultant; and CAO logged `POST /terminals/run-step HTTP/1.1" 200 OK`.

The reviewer relayed the consultant's path-and-line evidence and verdict back to the follow-up command. The worker was automatically torn down after the successful handoff, as requested by CAO's `teardown=True` behavior. No review was published.

The reaper's inclusion filter was verified while a Claude consultant terminal was present: it examined only the reviewer and did not report the consultant. That run exposed a separate Herdr bug: because the configured backend creates no tmux session, the reaper saw an unrelated tmux session and misclassified the reviewer as orphaned. `live_tmux_sessions()` now returns an empty set under Herdr, preserving the existing fail-safe behavior that skips orphan detection when tmux liveness is unavailable. `test_herdr_backend_skips_tmux_orphan_detection` covers the safeguard.

The first Claude dispatch exceeded CAO's default 30-second client request timeout while the provider initialized, even though CAO later created the session. Use `CAO_MCP_REQUEST_TIMEOUT=120` for this live Claude smoke test until CAO makes asynchronous launch creation return promptly.

## Resume checklist

1. Upgrade CAO or apply an upstream fix for OpenCode `handoff` prompt delivery. Re-run a minimal OpenCode handoff before testing PR Watch.
2. For a Claude Code smoke test, install the profiles with `./scripts/install_profiles.py claude` and use `--provider claude --escalation-model opus`.
3. Run a fresh approval-mode dispatch with `CAO_MCP_REQUEST_TIMEOUT=120` when Claude Code startup may exceed CAO's default client timeout.
4. Confirm server logs show `POST /terminals/run-step` returning 200, the worker uses `pr-watch-consultant`, and its answer is relayed to the reviewer.
5. `task cao:sessions:reap -- --dry-run` now skips tmux orphan detection under the default Herdr backend. Keep `pr-watch-consultant` out of `reap_sessions.PROFILES`.
6. Close the approval-gated smoke session with `task cao:review:decline -- --pr <PR_URL>`. If no draft was created, delete only that CAO session through the local CAO API.

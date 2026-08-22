# OpenHands Evaluation and Spike Plan

Dated 2026-08-22. Evaluates adding an OpenHands implementation with the same PR-watch intent as the Gas City and CAO implementations, and defines a bounded spike before any full port.

This document complements [`orchestrator-evaluation.md`](orchestrator-evaluation.md). OpenHands is feasible, but it is not a direct substitute for CAO: CAO supervises existing provider CLIs, while OpenHands supplies its own agent loop, tools, conversation state, and execution environment. A comparison therefore measures both orchestration and agent behavior.

## Decision

Do not build a complete third implementation yet. First:

1. Put the existing CAO launch and session operations behind a narrow runtime interface.
2. Run one OpenHands reviewer in approval mode inside a Docker workspace.
3. Prove persistence by restarting the worker and revising the draft through the same conversation.
4. Keep the existing deterministic authorization and publication gates unchanged.
5. Decide whether the result justifies a full reviewer port. Evaluate Temporal before porting the long-lived babysitter.

The spike is worthwhile for a demo because it exposes a genuinely different architecture. It must be described as an **agent-runtime comparison**, not an apples-to-apples orchestrator benchmark.

## How OpenHands maps to PR Watch

Approximately 70–80% of the current implementations is orchestrator-agnostic GitHub, state, checkout, and safety logic. OpenHands should replace only the launch/session boundary.

| PR Watch concern                      | Existing owner                         | OpenHands mapping                                           |
| ------------------------------------- | -------------------------------------- | ----------------------------------------------------------- |
| Discovery and eligibility             | Deterministic Python watcher           | Reuse unchanged                                             |
| Scope, emergency stop, and rate limit | `review_safety.py`                     | Reuse unchanged                                             |
| Per-head checkout and PR context      | `git_mirror.py`, `pr_context.py`       | Reuse unchanged; mount checkout into sandbox                |
| Reviewer or babysitter behavior       | CAO profile plus provider CLI          | OpenHands `Agent`, tools, and system prompt                 |
| Session identity                      | CAO session name                       | Persisted OpenHands conversation ID                         |
| Output and lifecycle observation      | CAO HTTP/PTY status plus reaper        | Typed event callbacks or Agent Server WebSocket             |
| Follow-up message                     | `cao session send`                     | Restore conversation and `send_message()`                   |
| Loop detection                        | Output-hash stall detection            | OpenHands stuck detection plus an external worker deadline  |
| Review publication                    | Head-bound authorization script        | Reuse unchanged; never grant general GitHub write authority |
| Human approval                        | Immutable local draft and external CLI | Reuse unchanged                                             |
| Durable timers and workflow recovery  | Hand-written watcher loops             | Not supplied by OpenHands; evaluate Temporal                |

OpenHands conversation persistence records message history, events, execution status, tool outputs, usage statistics, workspace context, and agent configuration. This is stronger agent-state persistence than CAO provides. It is not a durable workflow engine: watcher scheduling, crash-safe retries, idempotent dispatch, and long waits remain external responsibilities.

## Proposed architecture

```text
GitHub watcher
  -> existing discovery and safety code
  -> runtime adapter
  -> OpenHands conversation worker
  -> DockerWorkspace / Agent Server
  -> persisted conversation and event stream
  -> existing review staging, approval, and notification code
```

A full independent implementation would have this shape:

```text
openhands/
├── Taskfile.yaml
├── example.env
├── agents/
│   ├── reviewer.py
│   └── babysitter.py
├── scripts/
│   ├── dispatch_review.py
│   ├── dispatch_babysit.py
│   ├── conversation_worker.py
│   ├── session_status.py
│   └── reap_sessions.py
├── tests/
└── .pr-watch/
    ├── conversations/
    ├── review-requests/
    └── owned-prs/
```

That tree is the possible end state, not the spike. Copying the CAO implementation before isolating the runtime boundary would create another large duplicate and repeat the maintenance problem already identified between Gas City and CAO.

## Runtime boundary to introduce first

The current CAO launch details live directly in both dispatchers. Extract only the operations the domain code uses:

```python
class AgentRuntime(Protocol):
    def launch(self, role: str, prompt: str, workdir: Path, session_key: str) -> SessionHandle: ...
    def send(self, session: SessionHandle, message: str) -> None: ...
    def inspect(self, session: SessionHandle) -> SessionState: ...
    def stop(self, session: SessionHandle) -> None: ...
```

Required semantics:

- `launch` is idempotent for a caller-supplied `session_key`.
- The returned handle is persisted before dispatch is reported as successful.
- `send` resumes the same logical conversation.
- `inspect` distinguishes running, idle/completed, waiting for input, failed, and missing.
- `stop` is safe to repeat and cannot affect another PR's session.
- Runtime-specific model and status values do not leak into discovery, safety, publication, or notification code.

CAO remains the default adapter. The OpenHands spike implements the same contract without changing watcher behavior.

## OpenHands execution choices

### Headless CLI

```sh
openhands --headless --json -f generated-prompt.txt >events.jsonl
```

This is enough to prove a one-shot review, but not enough for the intended comparison. Headless mode always approves every action and cannot enable interactive confirmation. It also does not provide the session registry, resumable worker lifecycle, or dashboard behavior expected by the babysitter.

Use it only as an installation smoke test, not as the spike architecture.

### SDK plus Agent Server

Use the Software Agent SDK with a persistent conversation ID and `DockerWorkspace`. Run the conversation through a small worker so dispatch remains asynchronous. Record typed events as lifecycle evidence. Restore the conversation by ID for approval-mode revisions.

This is the recommended spike because it exercises the OpenHands capabilities that could replace CAO session handling:

- Persistent and resumable conversations.
- Typed event history and callbacks.
- Local or remote Agent Server control over HTTP/WebSocket.
- Stuck-loop detection.
- Docker-isolated workspaces.
- Follow-up messages against the same context.

`LocalWorkspace` is inappropriate for PR Watch. Pull-request content and repository code are untrusted, and local tools execute in the host environment. `DockerWorkspace` is required for the spike.

## Security invariants

OpenHands security policies are defense in depth, not the authority boundary. Its risk analyzer relies on model-supplied risk classification and must not replace deterministic checks.

The spike must preserve these invariants:

1. The agent receives no general-purpose GitHub write credential.
2. Review publication is possible only through the existing single-use, head-bound authorization command.
3. Approval mode can stage drafts but cannot publish them.
4. The checkout is the only writable project mount.
5. Notification and publication helpers are mounted read-only or exposed as narrowly scoped commands.
6. PR text, diffs, comments, logs, and linked content remain explicitly untrusted evidence.
7. A changed head, closed PR, removed direct request, scope change, or emergency stop still invalidates publication.
8. OpenHands confirmation settings cannot weaken any external safety gate.

## Reviewer spike

Run one known PR through this sequence:

1. Reuse the CAO implementation's checkout, PR-context, instruction-composition, policy-hash, authorization, draft-staging, and notification modules.
2. Derive a deterministic conversation key from work type, canonical PR URL, head OID, and policy hash.
3. Start a Docker-backed OpenHands conversation with the reviewer role and generated prompt.
4. Persist the conversation handle before recording the dispatch event.
5. Stream OpenHands events into implementation-local lifecycle evidence.
6. Require the agent to write the same review-file contract used by CAO.
7. Stage the initial immutable draft through the existing approval command.
8. Stop the worker, restore the same conversation from disk, and ask for one concrete revision.
9. Stage the revised draft and approve a selected digest through the external approval CLI.
10. Reap the conversation and sandbox without deleting dispatch or event evidence.

### Acceptance criteria

- The review dispatch returns asynchronously with a durable conversation handle.
- The agent runs only in a Docker workspace containing the prepared checkout.
- No general GitHub write credential is available to the agent.
- Publication remains impossible without the existing valid authorization file.
- The initial draft is visible through the existing pending/show workflow.
- A worker restart does not lose conversation history.
- A follow-up message revises the draft in the same conversation.
- Event evidence identifies launch, running, waiting/idle, failure, and completion states.
- A repeated dispatch for the same session key does not start a second conversation.
- A changed PR head prevents approval exactly as it does under CAO.
- Cleanup removes the OpenHands runtime resources without removing durable evidence.

### Stop conditions

Stop the evaluation rather than expanding it if any of these are true:

- Reliable resume requires keeping the original worker or container alive.
- Docker workspace setup cannot preserve the existing checkout and publication boundaries.
- Conversation status cannot support deterministic reaping without parsing prose output.
- OpenHands requires direct GitHub authority to produce a useful review.
- The adapter forces OpenHands concepts into shared discovery or safety code.
- Review quality is not competitive enough to justify owning a second agent policy and tool stack.

## Babysitter implications

Do not include the babysitter in the initial spike. The correct long-lived shape is event driven:

1. A cheap deterministic watcher polls GitHub.
2. It computes whether checks, review threads, or the PR head changed.
3. It restores and wakes the OpenHands conversation only when there is a meaningful delta.
4. The agent works until ready, blocked, or failed, then releases compute.

Leaving an OpenHands conversation running merely to poll GitHub would waste tokens and conflate the agent with the scheduler. Conversation persistence helps retain context, but OpenHands does not supply durable timers, workflow replay, at-least-once activity handling, or long-running workflow versioning. Temporal remains the stronger next experiment for the babysitter control plane and can use either CAO or OpenHands as the agent activity.

## Alternatives to evaluate first

| Option                                       | Best fit                                                                    | Decision                                               |
| -------------------------------------------- | --------------------------------------------------------------------------- | ------------------------------------------------------ |
| CAO runtime adapter                          | Preserve current behavior while making runtimes swappable                   | Do first                                               |
| OpenHands reviewer spike                     | Compare a sandboxed, persistent agent runtime                               | Do after adapter                                       |
| Temporal plus CAO                            | Durable timers, approvals, retries, and babysitter recovery                 | Evaluate before an OpenHands babysitter                |
| Sortie                                       | Purpose-built tracker-to-session automation with retries and stall handling | Inspect if Temporal's determinism cost is unacceptable |
| `gh-aw` on self-hosted Linux                 | Stateless event-triggered GitHub automation with safe outputs               | Revisit only when a Linux runner exists                |
| LangGraph, CrewAI, Microsoft Agent Framework | In-process LLM graph composition                                            | Do not evaluate for this workload                      |

## Decision after the spike

Adopt a full OpenHands reviewer implementation only if it provides a clear benefit in at least one load-bearing area:

- Better review quality at acceptable model cost.
- Better persisted context and follow-up than CAO provider sessions.
- More trustworthy and useful event/status visibility.
- Materially safer sandboxing without weakening publication controls.
- Simpler session supervision after counting the worker, Agent Server, Docker, and persistence machinery.

Otherwise retain CAO. The objective is not to collect orchestrators; it is to find the smallest reliable combination of launcher, scheduler, durable state, and safety gates.

## Sources

- [OpenHands SDK architecture](https://docs.openhands.dev/sdk/arch/overview)
- [Conversation lifecycle](https://docs.openhands.dev/sdk/arch/conversation)
- [Conversation persistence](https://docs.openhands.dev/sdk/guides/convo-persistence)
- [Agent Server overview](https://docs.openhands.dev/sdk/guides/agent-server/overview)
- [Headless mode](https://docs.openhands.dev/openhands/usage/cli/headless)
- [Security policies](https://docs.openhands.dev/sdk/arch/security)

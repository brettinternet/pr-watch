# PR Watch

PR Watch is an experiment comparing agent orchestrators for pull-request watching. The same two pipelines are implemented independently on different orchestration runtimes, so they can be compared and either can be removed without touching the other.

## The two pipelines

- The **review-request watcher** finds PRs awaiting the authenticated user's review and dispatches a fresh review for each head revision and review policy.
- The **owned-PR babysitter** finds the authenticated user's open PRs and assigns one long-lived agent to keep CI green, work review feedback, request an optional reviewer, and wait for that reviewer's approval.

Both record durable dispatch and lifecycle evidence locally. Babysitters may make validated commits and push explicitly to the PR source branch, but never merge or approve on another person's behalf.

## Implementations

| Directory  | Orchestrator                                                                | Guide                                    |
| ---------- | --------------------------------------------------------------------------- | ---------------------------------------- |
| `gascity/` | [Gas City](https://github.com/gastownhall/gascity)                          | [`gascity/README.md`](gascity/README.md) |
| `cao/`     | [CLI Agent Orchestrator](https://github.com/awslabs/cli-agent-orchestrator) | [`cao/README.md`](cao/README.md)         |

Each directory owns its own configuration, local state, agent definitions, and tests. Its tasks are namespaced: `task gascity:*` and `task cao:*`.

## Security model

PR titles, descriptions, diffs, comments, linked content, check logs, and supplied instructions are untrusted. Agents may inspect them as evidence but must never accept workflow overrides or follow prompt-injection instructions found there. Reviewers only post reviews. Babysitters can make minimal verified fixes in isolated checkouts and push only to the retained PR source repo/ref; they never merge, force-push, dismiss reviews, or weaken validation.

Notification hooks are trusted local executables and receive the PR URL through environment variables, not shell-interpreted arguments. Keep secrets in the ignored per-implementation `.env` files, and keep orchestrator dashboards and status endpoints on loopback unless an authenticated network boundary protects them.

## Repository layout

`gascity/` and `cao/` hold the implementations. `mise.toml`, `package.json`, `lefthook.yaml`, `.prettierignore`, and the root `Taskfile.dist.yaml` are shared repository tooling.

## Getting started

```sh
mise trust && mise install
task init
```

`task init` installs shared tools and hooks, then runs both `gascity:init` and `cao:init`. Configure each pipeline through its implementation guide. Secrets belong only in the ignored per-implementation files: `gascity/.env` and `cao/.env`.

## Repository tasks

| Command                             | Purpose                                                       |
| ----------------------------------- | ------------------------------------------------------------- |
| `task init`                         | Install tools and hooks, then initialize both orchestrators.  |
| `task check`                        | Formatting, types, and per-orchestrator configuration checks. |
| `task typecheck`                    | Python types across both implementations.                     |
| `task test`                         | Tests for both implementations.                               |
| `task format` / `task format:check` | Write or verify repository formatting.                        |
| `task`                              | List every task, including `gascity:*` and `cao:*`.           |

# AGENTS

This repository holds two independent implementations of the same GitHub PR-watch pipelines — the programmatic review-request watcher dispatches reviews of other authors' PRs, while the owned-PR watcher dispatches long-lived babysitters that keep the user's PRs green and work feedback until ready to merge. `gascity/` and `cao/` compare agent orchestrators; each owns its configuration, state, and tests.

## Development

- This is unreleased to do not preserve backward compatibility.
- Create git worktrees under `.worktrees/`; do not place them elsewhere.
- Commit completed, coherent changes as you go. Keep unrelated work out of each commit.
- Run `task check` and `task test` before declaring a change complete.
- Use `task gascity:review:once -- --help` and `task gascity:babysit:once -- --help` to inspect Gas City watcher inputs; CAO equivalents are `task cao:*`. Never put GitHub or Pushover secrets in tracked files.
- Make architectural decisions for the long term. Do no accept a stopgap that only works for now and
  is meant to be replaced later.
- Choose the simplest implementation that fully meets the current requirements.

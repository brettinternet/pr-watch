# AGENTS

This tool runs two explicit GitHub PR pipelines: the programmatic review-request watcher dispatches reviews of other authors' PRs, while the owned-PR watcher dispatches long-lived babysitters that keep the user's PRs green and work feedback until ready to merge. Gas City owns the agent workflows.

## Development

- This is unreleased to do not preserve backward compatibility.
- Create git worktrees under `.worktrees/`; do not place them elsewhere.
- Commit completed, coherent changes as you go. Keep unrelated work out of each commit.
- Run `task check` and `task test` before declaring a change complete.
- Use `task review-requests:once -- --help` and `task babysit:once -- --help` to inspect watcher inputs. Never put GitHub or Pushover secrets in tracked files.
- Make architectural decisions for the long term. Do no accept a stopgap that only works for now and
  is meant to be replaced later.
- Choose the simplest implementation that fully meets the current requirements.

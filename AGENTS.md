# AGENTS

This is a tool to help users watch certain github PRs to review them given the custom instructions. The PR watch loop is programmatic and the rest of the flow is in a Gas City orchestration.

## Development

- Create git worktrees under `.worktrees/`; do not place them elsewhere.
- Commit completed, coherent changes as you go. Keep unrelated work out of each commit.
- Run `task check` and `task test` before declaring a change complete.
- Use `task watch:once -- --help` to inspect watcher inputs. Never put GitHub or Pushover secrets in tracked files.

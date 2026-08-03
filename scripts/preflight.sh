#!/usr/bin/env bash
set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd)
cd "$root"

if ! sh -c 'command -v gc >/dev/null && command -v gh >/dev/null && command -v jq >/dev/null'; then
  mise install
fi

if ! command -v flock >/dev/null; then
  if ! command -v brew >/dev/null; then
    printf '%s\n' 'flock is required, but Homebrew is not installed.' >&2
    exit 1
  fi
  brew install flock
fi

dolt_name=$(dolt config --global --get user.name 2>/dev/null || true)
dolt_email=$(dolt config --global --get user.email 2>/dev/null || true)
if [[ -z $dolt_name || -z $dolt_email ]]; then
  git_name=$(git config --get user.name || true)
  git_email=$(git config --get user.email || true)
  if [[ -z $git_name || -z $git_email ]]; then
    printf '%s\n' 'Git user.name and user.email are required to configure Dolt.' >&2
    exit 1
  fi

  if [[ -z $dolt_name ]]; then
    dolt config --global --add user.name "$git_name"
  fi
  if [[ -z $dolt_email ]]; then
    dolt config --global --add user.email "$git_email"
  fi
fi

if [[ ! -f .gc/site.toml ]]; then
  gc init --file city.toml --preserve-existing --no-start .
fi

if ! gc supervisor status >/dev/null; then
  gc supervisor start
fi
gc start

# This city supports one store topology: the supervisor-managed Dolt endpoint.
# Reconcile drift after the city is registered with its supervisor.
gc beads city use-managed
gc beads health --quiet

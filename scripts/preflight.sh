#!/usr/bin/env bash
set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd)
cd "$root"

if ! sh -c 'command -v gc >/dev/null && command -v gh >/dev/null && command -v jq >/dev/null'; then
  mise install
fi

if [[ ! -f .gc/site.toml || ! -f .beads/metadata.json ]]; then
  gc init --file city.toml --preserve-existing --no-start .
fi

# This city supports one store topology: the supervisor-managed Dolt endpoint.
# Reconcile drift instead of trusting the presence of generated files.
gc beads city use-managed
gc beads health --quiet

#!/usr/bin/env bash
set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd)
cd "$root"

if ! mise exec -- sh -c 'command -v gc >/dev/null && command -v gh >/dev/null && command -v jq >/dev/null'; then
  mise install
fi

if [[ -f .gc/site.toml && -f .beads/metadata.json ]]; then
  exit 0
fi

mise exec -- gc init --file city.toml --preserve-existing --no-start .

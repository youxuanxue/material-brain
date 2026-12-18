#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
cd "$PROJECT_DIR"

PREFLIGHT_BASE="${PREFLIGHT_BASE:-origin/main}" bash .cc-switch/governance/templates/preflight.sh

git diff --check
git diff --cached --check
uv sync --frozen --all-groups
uv run ruff format --check .
uv run ruff check .
uv run pytest -q

#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
cd "$PROJECT_DIR"

if git rev-parse --verify refs/remotes/origin/main >/dev/null 2>&1; then
  bash dev-rules/templates/preflight.sh "$@"
elif git rev-parse --verify HEAD >/dev/null 2>&1; then
  PREFLIGHT_BASE=HEAD bash dev-rules/templates/preflight.sh "$@"
else
  echo "preflight: initial repo before first commit; skipping git-diff gates"
fi

git diff --check
git diff --cached --check
uv sync --frozen --all-groups
uv run ruff format --check .
uv run ruff check .
uv run pytest -q

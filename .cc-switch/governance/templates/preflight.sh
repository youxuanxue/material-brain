#!/usr/bin/env bash
# Platform governance preflight: offline, self-contained, no legacy sync or scheduler.
set -u
if [ -n "${PREFLIGHT_REPO_ROOT:-}" ] && [ -d "$PREFLIGHT_REPO_ROOT" ]; then
    REPO_ROOT="$PREFLIGHT_REPO_ROOT"
elif REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null)"; then
    :
else
    printf '%s\n' 'preflight: project root required' >&2
    exit 2
fi
GOVERNANCE_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 2>/dev/null || command -v python 2>/dev/null)}"
[ -n "$PYTHON_BIN" ] || { printf '%s\n' 'preflight: Python not found' >&2; exit 2; }
cd "$REPO_ROOT" || exit 2
errors=0
run_check() {
    name="$1"
    shift
    if PYTHONDONTWRITEBYTECODE=1 "$PYTHON_BIN" -B "$GOVERNANCE_ROOT/scripts/$name" "$@"; then
        printf 'ok: %s\n' "$name"
    else
        printf 'FAIL: %s\n' "$name" >&2
        errors=$((errors + 1))
    fi
}
run_check check_workflow_yaml.py
run_check check_codex_skill_limits.py --root "$REPO_ROOT"
run_check check_deleted_file_refs.py
if [ "$errors" -ne 0 ]; then
    printf 'preflight: FAIL (%s checks)\n' "$errors" >&2
    exit 1
fi
printf '%s\n' 'preflight: PASS'

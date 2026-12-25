#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"

if [ -f "$PROJECT_DIR/.git" ] && [ "${ALLOW_WORKTREE_DEPLOY:-0}" != "1" ]; then
  echo "Error: refusing to deploy from a git worktree (${PROJECT_DIR}). Run from the main checkout or set ALLOW_WORKTREE_DEPLOY=1." >&2
  exit 1
fi

HOST="127.0.0.1"
PORT="8768"
DATA_DIR="${MB_DATA_DIR:-$HOME/.local/share/material-brain-8768}"
SOCKET_DIR="${DATA_DIR}/socket"
DSN="${MATERIALSPACE_DSN:-host=${SOCKET_DIR} dbname=postgres user=materialspace}"
PUBLIC_URL="${MB_PUBLIC_URL:-https://mb.moneytipshub.com}"

WEB_LABEL="local.materialbrain.8768.web"
PG_LABEL="local.materialbrain.8768.postgres"
TUNNEL_LABEL="local.materialbrain.8768.cloudflared"

LAUNCH_AGENTS_DIR="$HOME/Library/LaunchAgents"
WEB_PLIST="${LAUNCH_AGENTS_DIR}/${WEB_LABEL}.plist"
PG_PLIST="${LAUNCH_AGENTS_DIR}/${PG_LABEL}.plist"
TUNNEL_PLIST="${LAUNCH_AGENTS_DIR}/${TUNNEL_LABEL}.plist"
UID_NUM="$(id -u)"

find_pg_isready() {
  if command -v pg_isready >/dev/null 2>&1; then
    command -v pg_isready
  elif [ -x /opt/homebrew/opt/postgresql@16/bin/pg_isready ]; then
    echo "/opt/homebrew/opt/postgresql@16/bin/pg_isready"
  else
    return 1
  fi
}

reload_launch_agent() {
  local label="$1"
  local plist="$2"
  launchctl bootout "gui/${UID_NUM}/${label}" 2>/dev/null || true # preflight-allow: swallow
  for _ in $(seq 1 20); do
    if ! launchctl print "gui/${UID_NUM}/${label}" >/dev/null 2>&1; then
      break
    fi
    sleep 0.5
  done
  local attempt
  for attempt in 1 2 3; do
    if launchctl bootstrap "gui/${UID_NUM}" "$plist" 2>/dev/null; then
      return 0
    fi
    sleep 1
  done
  launchctl bootstrap "gui/${UID_NUM}" "$plist"
}

PG_ISREADY="$(find_pg_isready || true)"
if [ -z "$PG_ISREADY" ]; then
  echo "Error: pg_isready not found in PATH or /opt/homebrew/opt/postgresql@16/bin" >&2
  exit 1
fi

cd "$PROJECT_DIR"
echo "==> Syncing Python dependencies (uv sync --frozen)"
uv sync --frozen

echo "==> Checking PostgreSQL readiness at ${SOCKET_DIR}"
if ! "$PG_ISREADY" -h "$SOCKET_DIR" -U materialspace >/dev/null 2>&1; then
  if [ -f "$PG_PLIST" ]; then
    echo "==> Bootstrapping ${PG_LABEL}"
    reload_launch_agent "$PG_LABEL" "$PG_PLIST"
    for _ in $(seq 1 10); do
      if "$PG_ISREADY" -h "$SOCKET_DIR" -U materialspace >/dev/null 2>&1; then
        break
      fi
      sleep 1
    done
  fi
fi

if ! "$PG_ISREADY" -h "$SOCKET_DIR" -U materialspace >/dev/null 2>&1; then
  echo "Error: PostgreSQL is not ready at ${SOCKET_DIR}" >&2
  exit 1
fi

echo "==> Running database schema init"
MATERIALSPACE_DSN="$DSN" uv run python -m material_brain init

echo "==> Writing ${WEB_PLIST} (bound to ${HOST}:${PORT}, MATERIALSPACE_HTTPS=1)"
mkdir -p "$LAUNCH_AGENTS_DIR" "$DATA_DIR"
cat > "$WEB_PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>EnvironmentVariables</key>
	<dict>
		<key>MATERIALSPACE_DSN</key>
		<string>${DSN}</string>
		<key>MATERIALSPACE_HTTPS</key>
		<string>1</string>
		<key>PATH</key>
		<string>${HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
	</dict>
	<key>KeepAlive</key>
	<true/>
	<key>Label</key>
	<string>${WEB_LABEL}</string>
	<key>ProgramArguments</key>
	<array>
		<string>${PROJECT_DIR}/.venv/bin/python</string>
		<string>-m</string>
		<string>material_brain</string>
		<string>serve</string>
		<string>--host</string>
		<string>${HOST}</string>
		<string>--port</string>
		<string>${PORT}</string>
	</array>
	<key>RunAtLoad</key>
	<true/>
	<key>StandardErrorPath</key>
	<string>${DATA_DIR}/web.log</string>
	<key>StandardOutPath</key>
	<string>${DATA_DIR}/web.log</string>
	<key>WorkingDirectory</key>
	<string>${PROJECT_DIR}</string>
</dict>
</plist>
EOF
chmod 600 "$WEB_PLIST"

echo "==> Reloading ${WEB_LABEL}"
reload_launch_agent "$WEB_LABEL" "$WEB_PLIST"

if [ -f "$TUNNEL_PLIST" ]; then
  if ! launchctl print "gui/${UID_NUM}/${TUNNEL_LABEL}" >/dev/null 2>&1; then
    echo "==> Bootstrapping ${TUNNEL_LABEL}"
    launchctl bootstrap "gui/${UID_NUM}" "$TUNNEL_PLIST"
  fi
fi

echo "==> Verifying local endpoint http://${HOST}:${PORT}/login"
LOCAL_OK=0
for _ in $(seq 1 10); do
  if curl -fsSI "http://${HOST}:${PORT}/login" >/dev/null 2>&1; then
    LOCAL_OK=1
    break
  fi
  sleep 1
done
if [ "$LOCAL_OK" -ne 1 ]; then
  echo "Error: local MB failed health check at http://${HOST}:${PORT}/login" >&2
  exit 1
fi

if [ -n "$PUBLIC_URL" ] && [ -f "$TUNNEL_PLIST" ]; then
  echo "==> Verifying public endpoint ${PUBLIC_URL}/login"
  PUBLIC_OK=0
  for _ in $(seq 1 5); do
    if curl -fsSI "${PUBLIC_URL}/login" >/dev/null 2>&1; then
      PUBLIC_OK=1
      break
    fi
    sleep 2
  done
  if [ "$PUBLIC_OK" -ne 1 ]; then
    echo "Error: public endpoint failed health check at ${PUBLIC_URL}/login" >&2
    exit 1
  fi
fi

echo "Deploy complete: local=http://${HOST}:${PORT} public=${PUBLIC_URL}"

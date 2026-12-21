#!/usr/bin/env bash
#
# Start the Match Tracks backend for local device/app testing.
#
#   scripts/dev-server.sh
#
# What it does, in order:
#   1. Ensures a Python venv with the locked deps exists (creates it if not,
#      since pipenv isn't installed on this machine).
#   2. Ensures mongod is listening on :27017 (starts it on a fresh 8.0 data dir
#      if nothing is up — avoids the old 6.0 readthis data dir).
#   3. Prints the URL + API key to enter in the app's Settings.
#   4. Runs the Flask dev server in the foreground with ENV=dev and the local
#      testing opt-ins exported below (any APIKey is accepted, App Attest is
#      skipped, secret-less devices are tolerated). Ctrl-C stops the server;
#      mongod keeps running.
#
# Overridable via env: MONGO_DBPATH, MONGO_PORT, FLASK_PORT, FLASK_HOST, and the
# three opt-ins DEV_ACCEPT_ANY_API_KEY, ATTEST_ALLOW_UNVERIFIED,
# DEVICE_SECRET_DUAL_ACCEPT (set to 0 to turn one off). ENV=dev alone leaves the
# first two OFF. Flask listens on 127.0.0.1 only (simulator, same Mac). For a
# physical device on the LAN run FLASK_HOST=0.0.0.0 scripts/dev-server.sh —
# anyone on that network then gets the dev auth bypasses against your local database.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"

MONGO_DBPATH="${MONGO_DBPATH:-/opt/homebrew/var/mongodb-8}"
MONGO_PORT="${MONGO_PORT:-27017}"
FLASK_PORT="${FLASK_PORT:-8080}"
FLASK_HOST="${FLASK_HOST:-127.0.0.1}"
VENV_DIR="$REPO_ROOT/.venv"
VENV_PY="$VENV_DIR/bin/python"

log() { printf '\033[1;36m▶ %s\033[0m\n' "$*"; }
die() { printf '\033[1;31m✗ %s\033[0m\n' "$*" >&2; exit 1; }

# Real connectivity check: ask the same driver the app uses (pymongo) to run a
# ping, rather than just probing whether the TCP port is open. Confirms mongod
# is actually accepting queries. Returns non-zero if it can't reach it quickly.
mongo_ready() {
  MONGO_PORT="$MONGO_PORT" "$VENV_PY" - <<'PY' >/dev/null 2>&1
import os, sys
from pymongo import MongoClient
port = int(os.environ.get("MONGO_PORT", "27017"))
try:
    MongoClient("mongodb://127.0.0.1:%d/" % port,
                serverSelectionTimeoutMS=1500).admin.command("ping")
except Exception:
    sys.exit(1)
PY
}

# --- 1. venv ---------------------------------------------------------------
if [[ ! -x "$VENV_PY" ]]; then
  log "No venv found — creating $VENV_DIR from Pipfile.lock (one-time)…"
  command -v pipenv >/dev/null || die "pipenv not found (brew install pipenv)"
  # sync installs exactly the committed lock and never rewrites it.
  PIPENV_VENV_IN_PROJECT=1 pipenv sync --dev
  log "venv ready."
fi

# --- 2. mongod -------------------------------------------------------------
if mongo_ready; then
  log "mongod is up and answering on :$MONGO_PORT."
else
  command -v mongod >/dev/null || die "mongod not installed (brew install mongodb-community)"
  log "mongod not reachable on :$MONGO_PORT — starting it (dbpath: $MONGO_DBPATH)…"
  mkdir -p "$MONGO_DBPATH"
  mongod --dbpath "$MONGO_DBPATH" --port "$MONGO_PORT" \
         --fork --logpath "$MONGO_DBPATH/mongod.log" >/dev/null \
    || die "mongod failed to start — is something else on :$MONGO_PORT? see $MONGO_DBPATH/mongod.log"
  # --fork returns once initialized, but confirm we can actually query it.
  mongo_ready || die "mongod started but is not answering a ping — see $MONGO_DBPATH/mongod.log"
  log "mongod started (background; stop with: pkill mongod)."
fi

# --- 3. connection info ----------------------------------------------------
if [[ "$FLASK_HOST" == "127.0.0.1" ]]; then
  BACKEND_HOST="127.0.0.1"
else
  BACKEND_HOST="$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || echo '<your-LAN-IP>')"
fi
cat <<INFO

  In the app's Settings, use:
    Backend URL : http://$BACKEND_HOST:$FLASK_PORT
    Auth        : register normally (this script skips Apple attestation
                  checks), or send X-Device-ID + any "APIKey" (dual-accept
                  and accept-any-key are on via this script)

  Health check : curl http://127.0.0.1:$FLASK_PORT/health

INFO

# --- 4. Flask (foreground) -------------------------------------------------
if [[ "$FLASK_HOST" != "127.0.0.1" ]]; then
  printf '\033[1;33m! Listening on %s: every device on this network can act as any device or operator.\033[0m\n' "$FLASK_HOST"
fi
log "Starting Flask dev server on $FLASK_HOST:$FLASK_PORT (Ctrl-C to stop)…"
exec env ENV=dev DEVICE_SECRET_DUAL_ACCEPT="${DEVICE_SECRET_DUAL_ACCEPT:-1}" \
  DEV_ACCEPT_ANY_API_KEY="${DEV_ACCEPT_ANY_API_KEY:-1}" \
  ATTEST_ALLOW_UNVERIFIED="${ATTEST_ALLOW_UNVERIFIED:-1}" \
  PYTHONPATH=. BIND_HOST="$FLASK_HOST" PORT="$FLASK_PORT" "$VENV_PY" run.py

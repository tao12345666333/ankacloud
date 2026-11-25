#!/usr/bin/env bash
# Update ankacloud to the latest code on this machine, restart, and verify.
# Rolls back to the previous commit automatically if the service fails its
# health check after the restart.
#
# Usage (as root):  sudo ./update.sh [branch]   # default: main

set -euo pipefail

APP_NAME=ankacloud
INSTALL_DIR=${INSTALL_DIR:-/opt/ankacloud}
CONFIG_DIR=${CONFIG_DIR:-/etc/ankacloud}
# First argument is a branch or tag name to deploy (default: main).
# Tags arrive via `git fetch origin <tag>` (landed in FETCH_HEAD, and the
# local tag ref is created), branches via origin/<branch>.
REF=${1:-main}

log() { echo "[update] $*"; }
die() { echo "[update] ERROR: $*" >&2; exit 1; }

[[ $(id -u) -eq 0 ]] || die "run as root (sudo ./update.sh)"

if command -v uv >/dev/null; then UV=uv; else UV=/root/.local/bin/uv; fi
[[ -x "$UV" ]] || command -v uv >/dev/null || die "uv not found"

# Port/host for the health check come from the deployed env file.
PORT=$(grep -E '^ANKACLOUD_PORT=' "$CONFIG_DIR/env" | cut -d= -f2 || true)
HOST=$(grep -E '^ANKACLOUD_HOST=' "$CONFIG_DIR/env" | cut -d= -f2 || true)
# /api/health sits behind the bearer-auth middleware too, so send the token.
TOKEN=$(grep -E '^ANKACLOUD_WEB_TOKEN=' "$CONFIG_DIR/env" | cut -d= -f2- || true)
PORT=${PORT:-8000}
HOST=${HOST:-127.0.0.1}
HEALTH_URL="http://${HOST}:${PORT}/api/health"

CURL=(curl -fsS --max-time 5)
if [[ -n ${TOKEN:-} ]]; then CURL+=(-H "Authorization: Bearer $TOKEN"); fi

check_health() {
    "${CURL[@]}" "$HEALTH_URL" >/dev/null 2>&1
}

cd "$INSTALL_DIR"
PREV=$(git rev-parse HEAD)
log "current commit: $PREV"

# A tag may be force-updated between runs, so never trust a cached local
# tag ref: FETCH_HEAD always holds exactly what this fetch returned.
git fetch origin "$REF"
git reset --hard FETCH_HEAD
NEW=$(git rev-parse HEAD)
if [[ "$PREV" == "$NEW" ]]; then
    log "already up to date at $NEW; restarting anyway"
fi

"$UV" sync --frozen --no-dev

log "restarting $APP_NAME"
systemctl restart "$APP_NAME"

ok=false
for _ in $(seq 1 30); do
    if check_health; then ok=true; break; fi
    sleep 2
done

if $ok; then
    log "healthy: $HEALTH_URL ($("${CURL[@]}" "$HEALTH_URL"))"
    log "deployed $NEW"
    exit 0
fi

# ── rollback ──
log "health check failed; rolling back to $PREV"
git reset --hard "$PREV"
"$UV" sync --frozen --no-dev
systemctl restart "$APP_NAME"

sleep 5
if check_health; then
    log "rollback succeeded, still on $PREV"
else
    log "rollback did not help either; investigate:"
    log "  journalctl -u $APP_NAME -n 100 --no-pager"
fi
exit 1

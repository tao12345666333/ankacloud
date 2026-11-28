#!/usr/bin/env bash
# One-time setup of ankacloud on a bare-metal Linux machine (systemd + uv).
#
# Usage (as root):
#   sudo ./install.sh [repo-url]
#
# Env overrides (all optional):
#   INSTALL_DIR=/opt/ankacloud  DATA_DIR=/var/lib/ankacloud
#   CONFIG_DIR=/etc/ankacloud   SERVICE_USER=ankacloud
#   PYTHON_VERSION=3.12
#
# After it finishes: edit /etc/ankacloud/env, then
#   systemctl enable --now ankacloud

set -euo pipefail

APP_NAME=ankacloud
INSTALL_DIR=${INSTALL_DIR:-/opt/ankacloud}
DATA_DIR=${DATA_DIR:-/var/lib/ankacloud}
CONFIG_DIR=${CONFIG_DIR:-/etc/ankacloud}
SERVICE_USER=${SERVICE_USER:-ankacloud}
PYTHON_VERSION=${PYTHON_VERSION:-3.12}
REPO_URL=${1:-https://github.com/tao12345666333/ankacloud.git}

log() { echo "[install] $*"; }
die() { echo "[install] ERROR: $*" >&2; exit 1; }

[[ $(id -u) -eq 0 ]] || die "run as root (sudo ./install.sh)"
command -v git >/dev/null || die "git is required (apt install git)"
command -v systemctl >/dev/null || die "systemd is required"

# ── uv (manages Python + deps; only needed for install/update, not at runtime) ──
if ! command -v uv >/dev/null && [[ ! -x /root/.local/bin/uv ]]; then
    log "installing uv ..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
fi
if command -v uv >/dev/null; then UV=uv; else UV=/root/.local/bin/uv; fi
"$UV" --version >/dev/null || die "uv is not runnable"

# ── service user ──
if ! id "$SERVICE_USER" >/dev/null 2>&1; then
    log "creating system user $SERVICE_USER"
    useradd --system --home-dir "$DATA_DIR" --create-home --shell /usr/sbin/nologin "$SERVICE_USER"
fi

mkdir -p "$INSTALL_DIR" "$DATA_DIR" "$CONFIG_DIR"

# ── source code ──
if [[ ! -d "$INSTALL_DIR/.git" ]]; then
    log "cloning $REPO_URL into $INSTALL_DIR"
    git clone "$REPO_URL" "$INSTALL_DIR"
else
    log "$INSTALL_DIR already contains a checkout; run update.sh to refresh"
fi

cd "$INSTALL_DIR"
"$UV" python install "$PYTHON_VERSION"
"$UV" sync --frozen --no-dev
[[ -x .venv/bin/ankacloud ]] || die ".venv/bin/ankacloud not found after uv sync"

# ── env file ──
if [[ ! -f "$CONFIG_DIR/env" ]]; then
    cp deploy/env.example "$CONFIG_DIR/env"
    chmod 600 "$CONFIG_DIR/env"
    chown root:root "$CONFIG_DIR/env"
    log "created $CONFIG_DIR/env from template -- optional: fill in credentials, or add them in the Web UI"
else
    log "keeping existing $CONFIG_DIR/env"
fi

# ── systemd unit ──
sed -e "s|__INSTALL_DIR__|$INSTALL_DIR|g" \
    -e "s|__DATA_DIR__|$DATA_DIR|g" \
    -e "s|__CONFIG_DIR__|$CONFIG_DIR|g" \
    -e "s|__SERVICE_USER__|$SERVICE_USER|g" \
    deploy/ankacloud.service > /etc/systemd/system/${APP_NAME}.service
chmod 644 /etc/systemd/system/${APP_NAME}.service

# ── permissions ──
chown -R "$SERVICE_USER:$SERVICE_USER" "$DATA_DIR"
chmod 750 "$DATA_DIR"

systemctl daemon-reload
systemctl enable "$APP_NAME" >/dev/null

log "done. next steps:"
log "  1) nano $CONFIG_DIR/env        # optional: credentials, or add them in the Web UI"
log "  2) systemctl enable --now $APP_NAME"
log "  3) journalctl -u $APP_NAME -f  # follow the logs"
log "  4) curl http://127.0.0.1:\${ANKACLOUD_PORT:-8000}/api/health"

#!/usr/bin/env bash
# One-time setup of KAVACH on a fresh Ubuntu 24.04 VM (x86_64), so the live link no longer depends on a laptop.
# Run as the normal login user (not root), from anywhere:
#   bash cloud-setup.sh
# Before it: copy the host laptop's .env to ~/kavach.env on the VM (scp). After it: whitelist the VM's public IP on the
# Delta testnet key (the script prints it), then:  sudo systemctl restart kavach
set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/Deven1305/quantshield-kavach.git}"
BRANCH="${BRANCH:-main}"
DIR="${DIR:-$HOME/kavach}"
TS_NAME="${TS_NAME:-kavach}"   # Funnel URL becomes https://$TS_NAME.<tailnet>.ts.net

sudo apt-get update -qq
sudo apt-get install -y -qq git curl ca-certificates build-essential

# Node 22 (the web app needs 20.19 or newer; Ubuntu's own package is older)
if ! node --version 2>/dev/null | grep -qE '^v(2[2-9]|[3-9][0-9])'; then
  curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
  sudo apt-get install -y -qq nodejs
fi

# uv
if ! command -v uv >/dev/null; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi
export PATH="$HOME/.local/bin:$PATH"

# Tailscale: sign in with the same tailnet as the laptop (the link printed below)
if ! command -v tailscale >/dev/null; then
  curl -fsSL https://tailscale.com/install.sh | sh
fi
sudo tailscale up --hostname="$TS_NAME"
sudo tailscale set --operator="$USER"   # lets the launcher open the Funnel without sudo

# Code, Python environments, web app
if [ ! -d "$DIR/.git" ]; then git clone "$REPO_URL" "$DIR"; fi
cd "$DIR"
git fetch -q origin && git checkout -q "$BRANCH" && git pull -q --ff-only || true
uv sync --locked
uv sync --project forecast_worker            # Toto 2 on CPU; the watch falls back to EWMA without it
uv run --project forecast_worker python forecast_worker/toto_worker.py --check || echo "Toto check failed: EWMA will be used"
(cd dashboard && npm ci && npm run build)

if [ -f "$HOME/kavach.env" ] && [ ! -f .env ]; then cp "$HOME/kavach.env" .env; fi
[ -f .env ] || { echo "No .env: copy the laptop's .env to $DIR/.env and re-run."; exit 1; }

# systemd service: starts at boot, restarts on any exit
UV_BIN="$(command -v uv)"
sudo tee /etc/systemd/system/kavach.service >/dev/null <<UNIT
[Unit]
Description=KAVACH live link
After=network-online.target tailscaled.service
Wants=network-online.target

[Service]
User=$USER
WorkingDirectory=$DIR
Environment=PATH=$(dirname "$UV_BIN"):/usr/local/bin:/usr/bin:/bin
ExecStart=$UV_BIN run python -m kavach.tools.serve --tunnel tailscale --skip-build
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable --now kavach

echo
echo "Public IP to whitelist on the Delta testnet key: $(curl -fsS https://api.ipify.org || echo unknown)"
echo "Funnel host: $(tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')"
echo "Logs: journalctl -u kavach -f   and   $DIR/data/logs/"

#!/usr/bin/env bash
# Installs and starts oci-claimer as a persistent systemd service on Ubuntu EC2
# so it automatically restarts on crashes or instance reboots.

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="$PROJECT_DIR/.venv/bin/python"
SERVICE_NAME="oci-claimer"
SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"
RUN_USER="${SUDO_USER:-$USER}"

if [[ ! -x "$PYTHON_BIN" ]]; then
  echo "Error: Python venv not found at $PYTHON_BIN" >&2
  exit 1
fi

echo "Installing systemd service '$SERVICE_NAME' for user '$RUN_USER' in '$PROJECT_DIR'..."

sudo tee "$SERVICE_FILE" > /dev/null <<EOF
[Unit]
Description=OCI Always Free Ampere A1 Capacity Claimer
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$PROJECT_DIR
ExecStart=$PYTHON_BIN main.py --live --yes
Restart=always
RestartSec=10
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable "$SERVICE_NAME"
sudo systemctl restart "$SERVICE_NAME"
sudo systemctl status "$SERVICE_NAME" --no-pager

echo ""
echo "Useful commands:"
echo "  Logs:   tail -f $PROJECT_DIR/logs/claimer.log"
echo "  Status: sudo systemctl status $SERVICE_NAME"
echo "  Stop:   sudo systemctl stop $SERVICE_NAME"

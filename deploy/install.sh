#!/usr/bin/env bash
# Installed on the server; registers and (re)starts the user-level systemd unit.
set -euo pipefail

SERVICE_NAME="who-to-follow.service"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"

mkdir -p "$REPO_DIR/.run" "$UNIT_DIR"

# The site is served by the login user, but keep it readable for anyone on the box.
find "$REPO_DIR" -type d -exec chmod 755 {} +
find "$REPO_DIR" -type f -exec chmod 644 {} +
chmod 755 "$REPO_DIR/deploy/install.sh" "$REPO_DIR/deploy/sync.sh"

install -m 644 "$REPO_DIR/deploy/$SERVICE_NAME" "$UNIT_DIR/$SERVICE_NAME"

systemctl --user daemon-reload
systemctl --user enable "$SERVICE_NAME" >/dev/null
systemctl --user restart "$SERVICE_NAME"

for _ in 1 2 3 4 5; do
  if curl -fsS -o /dev/null "http://127.0.0.1:8794/"; then
    echo "who-to-follow is live on port 8794"
    systemctl --user --no-pager --lines=0 status "$SERVICE_NAME" | head -5
    exit 0
  fi
  sleep 1
done

echo "Service did not come up; recent logs:" >&2
journalctl --user -u "$SERVICE_NAME" -n 50 --no-pager >&2 || true
exit 1

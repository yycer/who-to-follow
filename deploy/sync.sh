#!/usr/bin/env bash
# Publish this checkout to jxzh001 from the local machine.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOST="${WHO_TO_FOLLOW_HOST:-yichen@100.67.77.31}"
SSH_KEY="${WHO_TO_FOLLOW_SSH_KEY:-$HOME/.ssh/fy_tcfb_monitor_deploy}"
REMOTE_DIR="${WHO_TO_FOLLOW_REMOTE_DIR:-/home/yichen/projects/who-to-follow}"
SSH_OPTS=(-i "$SSH_KEY" -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=8)

rsync -az --delete \
  --exclude=.git --exclude=.DS_Store --exclude=.run \
  --chmod=Du=rwx,Dgo=rx,Fu=rw,Fgo=r \
  -e "ssh ${SSH_OPTS[*]}" \
  "$REPO_DIR/" "$HOST:$REMOTE_DIR/"

ssh "${SSH_OPTS[@]}" "$HOST" "bash '$REMOTE_DIR/deploy/install.sh'"

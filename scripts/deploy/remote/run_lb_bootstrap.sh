#!/usr/bin/env bash
# Runs ON vm-lb-mon as root: export the host-bootstrap variables from the lb .env (written by push_env.sh) and run
# deploy/ncp/lb-mon/scripts/bootstrap-lb-mon.sh. Only the four variables the bootstrap reads are exported.
set -euo pipefail
ROOT="${WA_REMOTE_ROOT:-/opt/waralarm}"
cd "$ROOT/deploy/ncp/lb-mon"
[[ -f .env ]] || { echo ".env missing (push_env.sh lb)" >&2; exit 1; }
g() { sed -nE "s/^$1=(.*)\$/\\1/p" .env | tail -1; }
for v in ADMIN_SSH_CIDR LOADTEST_CIDR BACKUP_VOLUME_DEVICE NGINX_CERTS_DIR; do
  val="$(g "$v")"
  [[ -n "$val" ]] && export "$v=$val"
done
exec bash scripts/bootstrap-lb-mon.sh

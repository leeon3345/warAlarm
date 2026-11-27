#!/usr/bin/env bash
# Copy deploy/ncp/<host>/ (compose files, nginx/tinyproxy/prometheus config, bootstrap scripts) to /opt/waralarm.
#
#   scripts/deploy/sync_config.sh <lb|web01|web02> [--dry-run]
#
# * Path standard: /opt/waralarm/deploy/ncp/<lb-mon|web01|web02-data>/ (same as run_ncp_benchmark.sh REMOTE_REPO_DIR).
# * The local .env is NEVER copied (tar --exclude '*/.env'); .env.example is. The remote .env (push_env.sh) is untouched.
# * Uses tar over ssh instead of rsync: the stock VM image is not guaranteed to ship rsync and the VMs have no way to
#   install it before Docker/proxy exist. Re-running overwrites config but never deletes the remote .env.
set -euo pipefail
# shellcheck source=lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

wa_parse_flags "$@"
HOST="${WA_ARGS[0]:-}"
wa_require_host "$HOST"
DIR="$(wa_host_dir "$HOST")"
ALIAS="$(wa_host_alias "$HOST")"
SRC="$WA_REPO/deploy/ncp"
[[ -d "$SRC/$DIR" ]] || die "missing $SRC/$DIR"

wa_init_log "sync_config_${HOST}"
log "sync deploy/ncp/$DIR -> $HOST:$WA_REMOTE_ROOT/deploy/ncp/$DIR (excluding .env)"
wa_ssh "$HOST" "sudo mkdir -p $WA_REMOTE_ROOT/deploy/ncp && sudo chown -R $WA_SSH_USER:$WA_SSH_USER $WA_REMOTE_ROOT"
if [[ "$WA_DRY_RUN" == "1" ]]; then
  printf '[dry-run] COPYFILE_DISABLE=1 tar -C deploy/ncp --exclude %q -czf - %s | ssh %s "tar -xzf - -C %s/deploy/ncp"\n' "*/.env" "$DIR" "$ALIAS" "$WA_REMOTE_ROOT"
  exit 0
fi
# shellcheck disable=SC2086
COPYFILE_DISABLE=1 tar -C "$SRC" --exclude '*/.env' -czf - "$DIR" | ssh $WA_SSH_OPTS "$ALIAS" "tar -xzf - -C $WA_REMOTE_ROOT/deploy/ncp"
wa_ssh "$HOST" "ls -1 $WA_REMOTE_ROOT/deploy/ncp/$DIR && test ! -e $WA_REMOTE_ROOT/deploy/ncp/$DIR/.env.local"
log "[OK] $HOST config synced"

#!/usr/bin/env bash
# One-off work after the first successful deployment (read-only on the data).
#
#   scripts/deploy/post_deploy.sh [--dry-run]
#
# 1. `war-alarm incidents recheck-corrections --hours 168` in DRY-RUN mode (no --apply) -> evidence file; applying it is
#    your decision after reading the output (the same dry-run on the local data showed which cards would be relabelled).
# 2. Source seed check: row counts of `sources` (seeded by the worker at start-up) via psql in the db container.
set -euo pipefail
# shellcheck source=lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

wa_parse_flags "$@"
wa_init_log post_deploy
OUT="$WA_EVIDENCE_DIR/recheck_corrections_dryrun_168h.txt"

log "1/2 recheck-corrections dry-run (no --apply)"
if [[ "$WA_DRY_RUN" == "1" ]]; then
  wa_ssh web02 "sudo docker exec waralarm_web02_api war-alarm incidents recheck-corrections --hours 168"
  log "[dry-run] output -> ${OUT#"$WA_REPO"/}"
else
  alias_name="$(wa_host_alias web02)"
  # shellcheck disable=SC2086
  ssh $WA_SSH_OPTS "$alias_name" "sudo docker exec waralarm_web02_api war-alarm incidents recheck-corrections --hours 168" 2>&1 | wa_mask | tee "$OUT"
  log "saved ${OUT#"$WA_REPO"/} - to apply: run the same command with --apply (human decision)"
fi

log "2/2 source seed check"
wa_ssh web02 "sudo docker exec waralarm_web02_db sh -c 'psql -U \"\$POSTGRES_USER\" -d \"\${POSTGRES_DB:-war_alarm}\" -At -c \"select count(*) as sources, count(*) filter (where is_enabled) as enabled from sources\"'"
log "expect: sources > 0 (the worker seeds them at start-up); 0 means the worker has not started - check 'docker compose logs worker' on web02"

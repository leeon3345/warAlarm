#!/usr/bin/env bash
# Runs ON vm-web02-data as root (started by scripts/deploy/measure.sh drill):
#   start the drill PostgreSQL -> run `orchestrator --job restore_drill` (timed) -> row-count check -> remove the drill DB.
# Prints KEY=VALUE lines (and the row-count table) on stdout; the caller turns them into the evidence file.
# The drill cluster is always stopped and its volume removed on exit (also on failure), so nothing is left running.
#
# Cluster identifiers: the two system identifiers are read from the running clusters and passed per run (-e); they are
# not stored in the .env. The app still refuses the drill when they are equal, missing, or when the "drill" cluster hosts a
# database named war_alarm (src/war_alarm/backup/restorer.py verify_isolated_drill_server).
set -uo pipefail

ROOT="${WA_REMOTE_ROOT:-/opt/waralarm}"
cd "$ROOT/deploy/ncp/web02-data" || { echo "ERROR=compose dir missing"; exit 2; }
DC=(docker compose --profile drill)
now() { date -u +%s.%N; }
elapsed() { awk -v a="$1" -v b="$2" 'BEGIN { printf "%.3f", b - a }'; }

# shellcheck disable=SC2329 # invoked through the EXIT trap
cleanup() {
  "${DC[@]}" rm -sf db-drill >/dev/null 2>&1
  local vol
  vol="$(docker volume ls -q --filter label=com.docker.compose.volume=pg_drill_data)"
  if [[ -n "$vol" ]]; then docker volume rm "$vol" >/dev/null 2>&1 || echo "WARNING=drill volume could not be removed: $vol"; fi
  if docker ps -a --format '{{.Names}}' | grep -qx waralarm_web02_db_drill; then echo "CLEANUP=FAILED (container still present)"; else echo "CLEANUP=OK (drill container and volume removed)"; fi
}
trap cleanup EXIT

if ! "${DC[@]}" ps --status running --format '{{.Service}}' | grep -qx orchestrator; then
  echo "ERROR=orchestrator container is not running (bring_up.sh data)"; exit 2
fi

echo "HOST_UTC_NOW=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
latest="$("${DC[@]}" exec -T orchestrator cat /app/backups/backup_latest.json 2>/dev/null | tr -d '\n')"
[[ -n "$latest" ]] || { echo "ERROR=no backup_latest.json: run measure.sh backup first"; exit 2; }
echo "BACKUP_LATEST_JSON=$latest"
echo "BACKUP_SCHEDULE_INTERVAL_SEC=$("${DC[@]}" exec -T orchestrator python -c 'from war_alarm.config import get_settings; print(get_settings().backup_schedule_interval_sec)' 2>/dev/null | tr -d '[:space:]')"

t0="$(now)"
"${DC[@]}" up -d --no-build db-drill >/dev/null 2>&1 || { echo "ERROR=db-drill could not be started"; exit 2; }
healthy=0
for _ in $(seq 1 60); do
  if [[ "$("${DC[@]}" ps --format '{{.Health}}' db-drill)" == "healthy" ]]; then healthy=1; break; fi
  sleep 2
done
[[ "$healthy" == "1" ]] || { echo "ERROR=db-drill did not become healthy in 120 s"; "${DC[@]}" logs --no-color --tail 30 db-drill; exit 2; }
t1="$(now)"
echo "DRILL_DB_START_SECONDS=$(elapsed "$t0" "$t1")"

# shellcheck disable=SC2016 # $POSTGRES_USER must expand inside the container
op_id="$("${DC[@]}" exec -T db sh -c 'psql -U "$POSTGRES_USER" -d postgres -Atc "select system_identifier from pg_control_system()"' | tr -d '[:space:]')"
dr_id="$("${DC[@]}" exec -T db-drill psql -U war_alarm -d postgres -Atc 'select system_identifier from pg_control_system()' | tr -d '[:space:]')"
echo "OPERATIONAL_CLUSTER_ID=$op_id"
echo "DRILL_CLUSTER_ID=$dr_id"
[[ -n "$op_id" && -n "$dr_id" && "$op_id" != "$dr_id" ]] || { echo "ERROR=cluster identifiers missing or identical (drill DB is not a separate cluster)"; exit 2; }
ENVARGS=(-e "WAR_ALARM_OPERATIONAL_CLUSTER_SYSTEM_IDENTIFIER=$op_id" -e "WAR_ALARM_RESTORE_DRILL_EXPECTED_CLUSTER_ID=$dr_id")

echo "=== restore_drill job"
t2="$(now)"
job_out="$("${DC[@]}" exec -T "${ENVARGS[@]}" orchestrator python -m war_alarm.orchestrator.cli --job restore_drill 2>&1)"
job_rc=$?
t3="$(now)"
printf '%s\n' "$job_out" | tail -8
echo "DRILL_JOB_EXIT=$job_rc"
echo "DRILL_JOB_START_EPOCH=$t2"
echo "DRILL_JOB_SECONDS=$(elapsed "$t2" "$t3")"

echo "=== row-count check (second restore, drill DB dropped afterwards)"
"${DC[@]}" exec -T "${ENVARGS[@]}" orchestrator python - < scripts/drill_rowcount.py
echo "ROWCOUNT_EXIT=$?"
exit "$job_rc"

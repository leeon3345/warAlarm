#!/usr/bin/env bash
# Runs ON vm-web02-data as root (started by scripts/deploy/measure.sh backup):
#   `orchestrator --job backup` (encrypt, local retention, SFTP offload when WAR_ALARM_BACKUP_SFTP_ENABLED=true), timed.
# Prints KEY=VALUE lines on stdout. The lb side (file landed in /incoming or already archived) is checked by the caller.
set -uo pipefail

ROOT="${WA_REMOTE_ROOT:-/opt/waralarm}"
cd "$ROOT/deploy/ncp/web02-data" || { echo "ERROR=compose dir missing"; exit 2; }
DC=(docker compose)
now() { date -u +%s.%N; }
elapsed() { awk -v a="$1" -v b="$2" 'BEGIN { printf "%.3f", b - a }'; }

if ! "${DC[@]}" ps --status running --format '{{.Service}}' | grep -qx orchestrator; then
  echo "ERROR=orchestrator container is not running (bring_up.sh data)"; exit 2
fi
echo "BACKUP_SFTP_ENABLED=$("${DC[@]}" exec -T orchestrator python -c 'from war_alarm.config import get_settings; print(get_settings().backup_sftp_enabled)' 2>/dev/null | tr -d '[:space:]')"
echo "BACKUP_SCHEDULE_INTERVAL_SEC=$("${DC[@]}" exec -T orchestrator python -c 'from war_alarm.config import get_settings; print(get_settings().backup_schedule_interval_sec)' 2>/dev/null | tr -d '[:space:]')"

t0="$(now)"
echo "BACKUP_START_UTC=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
out="$("${DC[@]}" exec -T orchestrator python -m war_alarm.orchestrator.cli --job backup 2>&1)"
rc=$?
t1="$(now)"
echo "BACKUP_END_UTC=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
printf '%s\n' "$out" | tail -8
echo "BACKUP_JOB_EXIT=$rc"
echo "BACKUP_JOB_SECONDS=$(elapsed "$t0" "$t1")"
latest="$("${DC[@]}" exec -T orchestrator cat /app/backups/backup_latest.json 2>/dev/null | tr -d '\n')"
echo "BACKUP_LATEST_JSON=$latest"
id="$(printf '%s' "$latest" | sed -nE 's/.*"backup_id": *"([^"]+)".*/\1/p')"
echo "BACKUP_ID=$id"
if [[ -n "$id" ]]; then
  "${DC[@]}" exec -T orchestrator sh -c "ls -l /app/backups/$id.enc /app/backups/$id.meta.json | awk '{print \"BACKUP_FILE=\" \$5 \" bytes \" \$9}'"
fi
exit "$rc"

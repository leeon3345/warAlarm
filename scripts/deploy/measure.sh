#!/usr/bin/env bash
# Deploy-day measurements with the environment variables already assembled (T26). Run from the operator PC.
#
#   scripts/deploy/measure.sh bench      [--dry-run]   k6 baseline -> cache_on -> failover (run_ncp_benchmark.sh all)
#   scripts/deploy/measure.sh backup     [--dry-run]   backup job on web02 + proof that the set reached the lb
#   scripts/deploy/measure.sh drill      [--dry-run]   drill DB up -> restore_drill (RTO) -> row counts -> drill DB removed
#   scripts/deploy/measure.sh ratelimit  [--dry-run]   exempt line off -> 429 distribution -> exempt line restored (verified)
#
# Results: evidence/measure/<item>_<date>.txt (a second run the same day gets a _HHMMSS suffix). Public IPs are masked
# (x.x.x.x) in every file and in the console log (evidence/infra/deploy_<date>/measure_<item>.log). The lb public IP is read
# from `terraform output` and never printed. Needs: ~/.ssh/config.d/waralarm aliases (ssh_config.sh), key-only SSH done
# (harden_ssh.sh), the stack up (bring_up.sh) and, for backup/drill, setup_backup_sftp.sh done.
#
# Definitions written into the result headers (so the report can quote them):
#   RTO  = duration of `orchestrator --job restore_drill`: from start of the restore job (ephemeral drill DB created) to the
#          end of the verification (SHA-256 of ciphertext and plaintext, pg_restore, catalog/privilege audit, drill DB dropped).
#          The drill PostgreSQL start-up time is reported separately. A full VM loss adds rebuild time (wiki/OPERATIONS.md section 4).
#   RPO (data)  = age of the newest backup at the start of the drill  (drill start - backup created_at)
#   RPO (bound) = max(backup schedule interval, RPO data): the worst data-loss window the schedule allows, because a failure
#          right before the next scheduled backup loses a full interval of rows.
set -euo pipefail
# shellcheck source=lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

wa_parse_flags "$@"
ITEM="${WA_ARGS[0]:-}"
case "$ITEM" in bench | backup | drill | ratelimit) ;; *) die "usage: $0 <bench|backup|drill|ratelimit> [--dry-run]" ;; esac
wa_require_cmds ssh python3

OUT_DIR="${WA_MEASURE_DIR:-$WA_REPO/evidence/measure}"
OPS_KEY="${WA_OPS_KEY:-$HOME/.ssh/waralarm_ops_ed25519}"
EXEMPT_CONF="/etc/waralarm/certs/rate_limit_exempt.conf"
R="$WA_REMOTE_ROOT/deploy/ncp"

wa_init_log "measure_$ITEM"

result_file() {  # unique path for this run's result file
  local f="$OUT_DIR/${ITEM}_${WA_DATE}.txt"
  [[ -e "$f" ]] && f="$OUT_DIR/${ITEM}_${WA_DATE}_$(date +%H%M%S).txt"
  printf '%s' "$f"
}
RESULT=""
start_result() {  # start_result <title> <definition lines...>
  local title="$1"
  shift
  if [[ "$WA_DRY_RUN" == "1" ]]; then
    log "[dry-run] result file: evidence/measure/${ITEM}_${WA_DATE}.txt (masked)"
    return 0
  fi
  mkdir -p "$OUT_DIR"
  RESULT="$(result_file)"
  {
    printf '# %s\n# measured: %s (UTC)   host: operator PC -> NCP\n' "$title" "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    printf '# %s\n' "$@"
    printf '\n'
  } | wa_mask > "$RESULT"
  log "result file: ${RESULT#"$WA_REPO"/}"
}
append_result() { if [[ -z "$RESULT" ]]; then cat > /dev/null; else wa_mask >> "$RESULT"; fi; }
# tee_result: masked copy of stdin to the result file, stdin passed through to the (already masked) console
tee_result() { if [[ -z "$RESULT" ]]; then cat; else wa_mask | tee -a "$RESULT"; fi; }

lb_public_ip() {
  if [[ "$WA_DRY_RUN" == "1" ]]; then printf '<lb-public-ip>'; return 0; fi
  wa_source_ncp_env
  wa_tf_output lb_mon_public_ip
}

# remote_capture <host-alias> <remote command>: run, show masked output on the console and keep it for the result file
remote_capture() {
  local alias_name="$1" cmd="$2"
  # shellcheck disable=SC2086
  ssh $WA_SSH_OPTS "$alias_name" "$cmd"
}

kv() { sed -nE "s/^$2=(.*)\$/\\1/p" <<< "$1" | tail -1; }

# ------------------------------------------------------------------------------------------------------------------
do_backup() {
  start_result "Backup job on vm-web02-data and offload to the lb" \
    "Backup = orchestrator --job backup: pg_dump, AES-256-GCM, manifest, local retention, SFTP offload to the lb chroot (/incoming)." \
    "BACKUP_JOB_SECONDS = job wall clock including docker exec start-up; the lb copy is looked up in incoming/ and the archive."
  if [[ "$WA_DRY_RUN" == "1" ]]; then
    log "[dry-run] ssh $WA_SSH_WEB02 'cd $R/web02-data && sudo env WA_REMOTE_ROOT=$WA_REMOTE_ROOT bash scripts/measure-backup.sh'"
    log "[dry-run] ssh $WA_SSH_LB 'sudo ls -l /var/backups/waralarm_jail/incoming /var/backups/waralarm_archive | grep <backup_id>'  (poll 12 x 10 s)"
    return 0
  fi
  local out rc=0
  out="$(remote_capture "$WA_SSH_WEB02" "cd $R/web02-data && sudo env WA_REMOTE_ROOT=$WA_REMOTE_ROOT bash scripts/measure-backup.sh")" || rc=$?
  printf '%s\n' "$out" | tee_result
  [[ "$rc" == "0" ]] || die "backup job failed (exit $rc) - see output above"
  local id sftp
  id="$(kv "$out" BACKUP_ID)"
  sftp="$(kv "$out" BACKUP_SFTP_ENABLED)"
  [[ -n "$id" ]] || die "no backup id reported"
  if [[ "$sftp" != "True" ]]; then
    log "WARNING: SFTP offload is disabled (WAR_ALARM_BACKUP_SFTP_ENABLED=$sftp): nothing was sent to the lb"
    printf 'LB_COPY=skipped (SFTP disabled)\n' | append_result
    return 0
  fi
  log "looking for $id on the lb (incoming/ or archive; the archive timer runs every 15 min)"
  local found=""
  for _ in $(seq 1 12); do
    # shellcheck disable=SC2086
    found="$(ssh $WA_SSH_OPTS "$WA_SSH_LB" "sudo sh -c 'ls -l /var/backups/waralarm_jail/incoming /var/backups/waralarm_archive 2>/dev/null | grep -F $id || true'" || true)"
    [[ -n "$found" ]] && break
    sleep 10
  done
  if [[ -z "$found" ]]; then
    printf 'LB_COPY=NOT FOUND after 120 s\n' | append_result
    die "backup $id not found on the lb: check 'sudo journalctl -u waralarm-archive -n 50' and the SFTP step (setup_backup_sftp.sh)"
  fi
  printf '%s\n' "$found" | sed 's/^/LB_COPY: /' | tee_result
  log "[OK] backup $id is on the lb"
}

# ------------------------------------------------------------------------------------------------------------------
do_drill() {
  start_result "Restore drill (RTO / RPO / row counts)" \
    "RTO = duration of 'orchestrator --job restore_drill' (restore start -> verification passed -> drill DB dropped); DB start-up is separate." \
    "RPO (data) = drill start - newest backup created_at.   RPO (bound) = max(backup schedule interval, RPO data)." \
    "Restored from the local copy in the orchestrator backup volume (the lb copy is proven by 'measure.sh backup'). The drill cluster is removed afterwards."
  if [[ "$WA_DRY_RUN" == "1" ]]; then
    log "[dry-run] ssh $WA_SSH_WEB02 'cd $R/web02-data && sudo env WA_REMOTE_ROOT=$WA_REMOTE_ROOT bash scripts/measure-drill.sh'"
    log "[dry-run]   = compose --profile drill up db-drill -> read both cluster system identifiers -> exec --job restore_drill (timed)"
    log "[dry-run]     -> exec drill_rowcount.py (second restore, counts, drop) -> rm db-drill + volume (trap, also on failure)"
    log "[dry-run] compute RTO / RPO from the KEY=VALUE output and append the summary to the result file"
    return 0
  fi
  local out rc=0
  out="$(remote_capture "$WA_SSH_WEB02" "cd $R/web02-data && sudo env WA_REMOTE_ROOT=$WA_REMOTE_ROOT bash scripts/measure-drill.sh")" || rc=$?
  printf '%s\n' "$out" | tee_result
  local summary
  summary="$(OUT="$out" python3 - <<'PY'
import json, os, re
from datetime import datetime, timezone

out = os.environ["OUT"]
def kv(key):
    m = re.findall(rf"^{key}=(.*)$", out, flags=re.M)
    return m[-1].strip() if m else ""
try:
    created = json.loads(kv("BACKUP_LATEST_JSON"))["created_at_utc"]
    created_dt = datetime.fromisoformat(created)
    start = datetime.fromtimestamp(float(kv("DRILL_JOB_START_EPOCH")), tz=timezone.utc)
    rto = float(kv("DRILL_JOB_SECONDS"))
    interval = float(kv("BACKUP_SCHEDULE_INTERVAL_SEC"))
except Exception as exc:  # incomplete output: say so instead of inventing numbers
    print(f"SUMMARY=unavailable ({type(exc).__name__}: output incomplete)")
    raise SystemExit(0)
age = (start - created_dt).total_seconds()
print("SUMMARY (definitions in the header)")
print(f"RTO_SECONDS={rto:.1f}  (drill DB start-up {kv('DRILL_DB_START_SECONDS')} s, reported separately)")
print(f"RPO_DATA_SECONDS={age:.0f}  (newest backup {created} -> drill start)")
print(f"RPO_BOUND_SECONDS={max(interval, age):.0f}  (backup schedule interval {interval:.0f} s)")
print(f"DRILL_JOB_EXIT={kv('DRILL_JOB_EXIT')}  ROWCOUNT_RESULT={kv('ROWCOUNT_RESULT')}  CLEANUP={kv('CLEANUP')}")
PY
)"
  printf '\n%s\n' "$summary" | tee_result
  [[ "$rc" == "0" ]] || die "drill failed (exit $rc) - the drill DB was removed; see output above and the function of each guard in src/war_alarm/backup/restorer.py"
  grep -q '^ROWCOUNT_RESULT=PASS' <<< "$out" || die "row-count check did not pass"
  grep -q '^CLEANUP=OK' <<< "$out" || die "drill cluster cleanup did not complete - check 'docker ps -a' on web02"
  log "[OK] drill passed; drill DB removed"
}

# ------------------------------------------------------------------------------------------------------------------
pc_public_ip() {
  if [[ -n "${K6_PC_IP:-}" ]]; then printf '%s' "$K6_PC_IP"; return 0; fi
  # Learns only this PC's own public address (set K6_PC_IP to skip the lookup).
  curl -fsS --max-time 8 https://checkip.amazonaws.com | tr -d '[:space:]'
}

# exempt_conf_covers <ip> <conf-text>: exit 0 when an active (uncommented) line of rate_limit_exempt.conf covers the IP
exempt_conf_covers() {
  IPADDR="$1" CONF="$2" python3 - <<'PY'
import ipaddress, os, re, sys
ip = ipaddress.ip_address(os.environ["IPADDR"])
for line in os.environ["CONF"].splitlines():
    m = re.match(r"^\s*([0-9a-fA-F:.]+(?:/\d{1,3})?)\s+1\s*;", line)
    if m and ip in ipaddress.ip_network(m.group(1), strict=False):
        sys.exit(0)
sys.exit(1)
PY
}

do_bench() {
  wa_require_cmds k6 curl
  start_result "k6 benchmark (baseline -> cache_on -> failover)" \
    "Command: scripts/loadtest/run_ncp_benchmark.sh all  (BASE_URL and SSH aliases wa-lb/wa-web01/wa-web02; no public IP is printed)." \
    "Detailed per-mode evidence is written by run_ncp_benchmark.sh under evidence/ (k6 summaries, Prometheus deltas, failover_drill_summary.json)."
  local ip insecure=false conf pc
  ip="$(lb_public_ip)"
  if [[ "$WA_DRY_RUN" == "1" ]]; then
    log "[dry-run] curl https://$ip/health/live (without -k; falls back to -k and sets INSECURE_SKIP_TLS_VERIFY=true for a self-signed cert)"
    log "[dry-run] ssh $WA_SSH_LB 'sudo cat $EXEMPT_CONF'  -> abort unless this PC's public IP is covered by an active line (else k6 gets 429)"
    log "[dry-run] BASE_URL=https://$ip LB_MON_SSH=$WA_SSH_LB WEB01_SSH=$WA_SSH_WEB01 WEB02_DATA_SSH=$WA_SSH_WEB02 PROXY_JUMP=none REMOTE_REPO_DIR=$WA_REMOTE_ROOT SSH_KEY=$(wa_tilde "$OPS_KEY") INSECURE_SKIP_TLS_VERIFY=<auto> scripts/loadtest/run_ncp_benchmark.sh all"
    return 0
  fi
  if ! curl -fsS --max-time 10 -o /dev/null "https://$ip/health/live" 2>/dev/null; then
    curl -fsSk --max-time 10 -o /dev/null "https://$ip/health/live" || die "lb does not answer https://<lb>/health/live (bring_up.sh edge?)"
    insecure=true
    log "TLS certificate is self-signed: INSECURE_SKIP_TLS_VERIFY=true"
  fi
  pc="$(pc_public_ip)" || die "could not determine this PC's public IP; set K6_PC_IP=<ip>"
  # shellcheck disable=SC2086
  conf="$(ssh $WA_SSH_OPTS "$WA_SSH_LB" "sudo cat $EXEMPT_CONF")"
  if ! exempt_conf_covers "$pc" "$conf"; then
    die "this PC is not in $EXEMPT_CONF on the lb (active lines only), so k6 would be rate-limited (429) and the numbers would be wrong. Put this PC's /32 into LOADTEST_CIDR in ~/.waralarm/env/lb.env, run push_env.sh lb and bring_up.sh egress, then retry. If a previous 'measure.sh ratelimit' was interrupted, restore the line (see its output)."
  fi
  log "this PC is rate-limit exempt on the lb: OK"
  BASE_URL="https://$ip" LB_MON_SSH="$WA_SSH_LB" WEB01_SSH="$WA_SSH_WEB01" WEB02_DATA_SSH="$WA_SSH_WEB02" PROXY_JUMP=none \
    REMOTE_REPO_DIR="$WA_REMOTE_ROOT" SSH_KEY="$OPS_KEY" SSH_USER="$WA_SSH_USER" INSECURE_SKIP_TLS_VERIFY="$insecure" \
    "$WA_REPO/scripts/loadtest/run_ncp_benchmark.sh" all 2>&1 | tee_result
  [[ "${PIPESTATUS[0]}" == "0" ]] || die "run_ncp_benchmark.sh failed - see output above (it rolls the 3 VMs back where it can)"
  log "[OK] benchmark finished"
}

# ------------------------------------------------------------------------------------------------------------------
do_ratelimit() {
  wa_require_cmds curl
  start_result "Rate-limit evidence (nginx limit_req 10r/s burst 30 -> HTTP 429)" \
    "Procedure: (1) comment out the exempt line(s) covering this PC in $EXEMPT_CONF and reload nginx, (2) scripts/evidence_rate_limit.sh," \
    "(3) restore the original file and reload nginx, then verify by checksum. Only status codes are recorded."
  local ip
  ip="$(lb_public_ip)"
  if [[ "$WA_DRY_RUN" == "1" ]]; then
    log "[dry-run] 1/3 ssh $WA_SSH_LB: keep a local copy of $EXEMPT_CONF, comment out the line(s) covering this PC, nginx -t && nginx -s reload"
    log "[dry-run] 2/3 scripts/evidence_rate_limit.sh https://$ip --insecure   (RATE=${RATE:-30} req/s for ${DURATION:-20} s)"
    log "[dry-run] 3/3 restore the saved file, nginx -t && nginx -s reload, sha256 must equal the original; otherwise print a big WARNING and exit 1"
    return 0
  fi
  local pc tmp orig_sha restored=0
  local -a insecure_flag=()
  tmp="$(mktemp -d)"
  pc="$(pc_public_ip)" || die "could not determine this PC's public IP; set K6_PC_IP=<ip>"
  curl -fsS --max-time 10 -o /dev/null "https://$ip/health/live" 2>/dev/null || insecure_flag=(--insecure)

  # shellcheck disable=SC2086
  ssh $WA_SSH_OPTS "$WA_SSH_LB" "sudo cat $EXEMPT_CONF" > "$tmp/orig.conf"
  orig_sha="$(shasum -a 256 "$tmp/orig.conf" | awk '{print $1}')"
  IPADDR="$pc" python3 - "$tmp/orig.conf" "$tmp/open.conf" <<'PY'
import ipaddress, os, re, sys
ip = ipaddress.ip_address(os.environ["IPADDR"])
changed = 0
out = []
for line in open(sys.argv[1], encoding="utf-8").read().splitlines():
    m = re.match(r"^\s*([0-9a-fA-F:.]+(?:/\d{1,3})?)\s+1\s*;", line)
    if m and ip in ipaddress.ip_network(m.group(1), strict=False):
        out.append("# DISABLED-BY-MEASURE-RATELIMIT " + line)
        changed += 1
    else:
        out.append(line)
open(sys.argv[2], "w", encoding="utf-8").write("\n".join(out) + "\n")
print(f"lines commented out: {changed}")
PY

  push_conf() {  # push_conf <local file>
    # shellcheck disable=SC2086
    ssh $WA_SSH_OPTS "$WA_SSH_LB" "sudo install -m 0644 -o root -g root /dev/stdin $EXEMPT_CONF && sudo docker exec waralarm_lb_nginx nginx -t && sudo docker exec waralarm_lb_nginx nginx -s reload" < "$1"
  }
  restore() {
    [[ "$restored" == "1" ]] && return 0
    log "restoring $EXEMPT_CONF on the lb"
    local after=""
    if push_conf "$tmp/orig.conf"; then
      # shellcheck disable=SC2086
      after="$(ssh $WA_SSH_OPTS "$WA_SSH_LB" "sudo sha256sum $EXEMPT_CONF" | awk '{print $1}')" || after=""
    fi
    if [[ "$after" == "$orig_sha" ]]; then
      restored=1
      log "[OK] exempt list restored (sha256 matches the original)"
      printf 'RESTORE=OK (sha256 %s)\n' "$orig_sha" | append_result
    else
      printf '\n!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n' >&2
      printf '!!  RESTORE FAILED: %s on the lb is NOT back to the original.\n' "$EXEMPT_CONF" >&2
      printf '!!  k6 will get 429 until it is fixed. On the lb run:\n' >&2
      printf '!!    sudo sed -i "s/^# DISABLED-BY-MEASURE-RATELIMIT //" %s\n' "$EXEMPT_CONF" >&2
      printf '!!    sudo docker exec waralarm_lb_nginx nginx -t && sudo docker exec waralarm_lb_nginx nginx -s reload\n' >&2
      printf '!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n' >&2
      printf 'RESTORE=FAILED\n' | append_result
    fi
  }
  trap 'restore; rm -rf "$tmp"' EXIT
  trap 'exit 130' INT TERM

  log "1/3 disabling this PC's exempt line(s) on the lb"
  push_conf "$tmp/open.conf" || die "could not update the exempt list"
  sleep 2
  log "2/3 measuring (status codes only)"
  local rc=0
  "$WA_REPO/scripts/evidence_rate_limit.sh" "https://$ip" "${insecure_flag[@]+"${insecure_flag[@]}"}" 2>&1 | tee_result || rc=$?
  log "3/3 restoring"
  restore
  [[ "$restored" == "1" ]] || exit 1
  grep -q 'rate limit engaged' "${RESULT:-/dev/null}" 2>/dev/null || log "NOTE: no 429 was observed - see the RESULT line above"
  log "[OK] rate-limit evidence recorded; the exempt list is back to normal"
}

case "$ITEM" in
  bench) do_bench ;;
  backup) do_backup ;;
  drill) do_drill ;;
  ratelimit) do_ratelimit ;;
esac

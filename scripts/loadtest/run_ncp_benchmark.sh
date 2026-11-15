#!/usr/bin/env bash
# Unified 3-VM NCP benchmark & failover orchestrator for WarAlarm.
#
# Prevents mixed-state benchmark runs across vm-web01, vm-web02-data (FastAPI +
# Redis L2), and vm-lb-mon (Nginx L1) by applying configuration sequentially,
# verifying each container + direct backend HTTP header + Nginx endpoint before
# k6 starts, rolling back baseline failures automatically, capturing Prometheus
# interval deltas / query_range timelines / timestamped polls, and correlating
# post-stop k6 probes (probe_start_epoch_ms >= fault_done_epoch_ms) after
# container stop completes.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
K6_SCRIPT="${SCRIPT_DIR}/k6_waralarm_loadtest.js"

BASE_URL="${BASE_URL:-}"
LB_MON_SSH="${LB_MON_SSH:-}"
SSH_USER="${SSH_USER:-ubuntu}"
WEB01_SSH="${WEB01_SSH:-${SSH_USER}@10.30.2.11}"
WEB02_DATA_SSH="${WEB02_DATA_SSH:-${SSH_USER}@10.30.2.12}"
PROXY_JUMP="${PROXY_JUMP:-${LB_MON_SSH}}"
REMOTE_REPO_DIR="${REMOTE_REPO_DIR:-/opt/waralarm}"
EVIDENCE_DIR="${EVIDENCE_DIR:-${REPO_ROOT}/evidence}"
SSH_KEY="${SSH_KEY:-}"
INSECURE_SKIP_TLS_VERIFY="${INSECURE_SKIP_TLS_VERIFY:-false}"
VERIFY_HTTP_PROBES="${VERIFY_HTTP_PROBES:-12}"
K6_BIN="${K6_BIN:-k6}"
PYTHON_BIN="${PYTHON_BIN:-python3}"

TARGET_VUS="${TARGET_VUS:-20}"
BENCH_DURATION="${DURATION:-60s}"
FAILOVER_VUS="${FAILOVER_VUS:-10}"
FAILOVER_DURATION="${FAILOVER_DURATION:-120s}"
RECOVERY_STREAK="${RECOVERY_STREAK:-5}"
FAULT_WARMUP_SEC="${FAULT_WARMUP_SEC:-20}"
FAULT_HOLD_SEC="${FAULT_HOLD_SEC:-75}"
PROM_POLL_INTERVAL_SEC="${PROM_POLL_INTERVAL_SEC:-10}"
PROM_RANGE_STEP_SEC="${PROM_RANGE_STEP_SEC:-5}"
PROM_SCRAPE_INTERVAL_SEC="${PROM_SCRAPE_INTERVAL_SEC:-15}"
PROM_EVAL_INTERVAL_SEC="${PROM_EVAL_INTERVAL_SEC:-15}"
DEGRADED_LATENCY_MS="${DEGRADED_LATENCY_MS:-500}"
KEEP_BASELINE="${KEEP_BASELINE:-false}"
ROLLBACK_CACHE_ON_TO_BASELINE="${ROLLBACK_CACHE_ON_TO_BASELINE:-false}"

ROLLBACK_CACHE_ON_FAIL="false"
SWITCH_IN_PROGRESS_MODE=""
RESTORE_CACHE_ON_NEEDED="false"
RESTORE_WEB01_NEEDED="false"

usage() {
  cat <<'EOF'
Usage:
  BASE_URL="https://<DOMAIN_OR_IP>" LB_MON_SSH="ubuntu@<LB_PUBLIC_IP>" \
    ./scripts/loadtest/run_ncp_benchmark.sh <command>

Commands:
  switch <baseline|cache_on>      Sequentially switch all 3 VMs, verify runtime & direct backends.
                                  - switch baseline failure: auto-rolls back to cache_on (+3-VM diagnostic on failure).
                                  - switch cache_on failure: runs 3-VM state diagnostic & manual recovery guide
                                    (set ROLLBACK_CACHE_ON_TO_BASELINE=true to opt into rolling back to baseline).
  verify-state <baseline|cache_on>
                                  Verify 3-VM container env/mounts, direct backends, + Nginx probes
  baseline                        Switch all 3 VMs to cache-OFF, verify, run k6 baseline,
                                  capture Prometheus interval deltas & ranges, and restore cache_on
  cache_on                        Switch all 3 VMs to cache-ON, verify, run k6 cache_on,
                                  and compute Prometheus Redis L2 hit ratio + interval RPS
  failover                        Verify cache_on, run k6 failover + stop waralarm_web01_api
                                  mid-run, correlate post-stop probes (>= fault_done_epoch_ms),
                                  capture Prometheus polls & query_range timeline, and summarize
  all                             Run baseline -> cache_on -> failover sequentially

Optional Environment Variables:
  WEB01_SSH=ubuntu@10.30.2.11     WEB02_DATA_SSH=ubuntu@10.30.2.12
  PROXY_JUMP=$LB_MON_SSH          Set to "none" if running directly inside VPC
  REMOTE_REPO_DIR=/opt/waralarm   SSH_KEY=/path/to/key.pem
  VERIFY_HTTP_PROBES=12           INSECURE_SKIP_TLS_VERIFY=false
  DURATION=60s                    TARGET_VUS=20
  FAILOVER_DURATION=120s          FAILOVER_VUS=10
  RECOVERY_STREAK=5               FAULT_WARMUP_SEC=20
  FAULT_HOLD_SEC=75               PROM_POLL_INTERVAL_SEC=10
  PROM_RANGE_STEP_SEC=5           PROM_SCRAPE_INTERVAL_SEC=15
  PROM_EVAL_INTERVAL_SEC=15       DEGRADED_LATENCY_MS=500
  KEEP_BASELINE=false             ROLLBACK_CACHE_ON_TO_BASELINE=false
EOF
}

log() {
  printf '[%s] %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$*"
}

die() {
  log "ERROR: $*" >&2
  exit 1
}

require_cmd() {
  local bin="$1"
  command -v "$bin" >/dev/null 2>&1 || die "Required command not found: ${bin}"
}

require_target_env() {
  [[ -n "${BASE_URL}" ]] || die "BASE_URL must be set (e.g. https://waralarm.example.com)"
  [[ -n "${LB_MON_SSH}" ]] || die "LB_MON_SSH must be set (e.g. ubuntu@203.0.113.10)"
  BASE_URL="${BASE_URL%/}"
}

run_ssh_lb() {
  local cmd="$1"
  local -a args=(-o BatchMode=yes -o ConnectTimeout=10)
  if [[ -n "${SSH_KEY}" ]]; then
    args+=(-i "${SSH_KEY}")
  fi
  ssh "${args[@]}" "${LB_MON_SSH}" "${cmd}"
}

run_ssh_private() {
  local target="$1"
  local cmd="$2"
  local -a args=(-o BatchMode=yes -o ConnectTimeout=10)
  if [[ -n "${SSH_KEY}" ]]; then
    args+=(-i "${SSH_KEY}")
  fi
  if [[ -n "${PROXY_JUMP}" && "${PROXY_JUMP}" != "none" ]]; then
    args+=(-J "${PROXY_JUMP}")
  fi
  ssh "${args[@]}" "${target}" "${cmd}"
}

report_cluster_state_diagnostic() {
  local reason="${1:-unknown_failure}"
  mkdir -p "${EVIDENCE_DIR}" 2>/dev/null || true

  local lb_raw="" w1_raw="" w2_raw=""
  lb_raw="$(run_ssh_lb "docker inspect --format '{{.State.Running}}|{{range .Mounts}}{{if eq .Destination \"/etc/nginx/nginx.conf\"}}{{.Source}}{{end}}{{end}}' waralarm_lb_nginx" 2>/dev/null || printf 'UNREACHABLE')"
  w1_raw="$(run_ssh_private "${WEB01_SSH}" "docker inspect --format '{{println .State.Running}}{{range .Config.Env}}{{println .}}{{end}}' waralarm_web01_api" 2>/dev/null || printf 'UNREACHABLE')"
  w2_raw="$(run_ssh_private "${WEB02_DATA_SSH}" "docker inspect --format '{{println .State.Running}}{{range .Config.Env}}{{println .}}{{end}}' waralarm_web02_api" 2>/dev/null || printf 'UNREACHABLE')"

  local diag_path="${EVIDENCE_DIR}/cluster_state_diagnostic.json"
  "${PYTHON_BIN}" - "${reason}" "${diag_path}" "${lb_raw}" "${w1_raw}" "${w2_raw}" <<'PYEOF'
from datetime import datetime, timezone
import json
import sys

reason, out_path, lb_raw, w1_raw, w2_raw = sys.argv[1:6]

def classify_lb(raw):
    if raw == "UNREACHABLE" or not raw.strip():
        return {"status": "unreachable", "running": False, "mode": "unknown", "nginx_source": None}
    parts = raw.strip().split("|", 1)
    running = parts[0].strip() == "true"
    src = parts[1].strip() if len(parts) > 1 else ""
    if not running:
        mode = "stopped"
    elif src.endswith("/nginx.baseline.conf"):
        mode = "baseline"
    elif src.endswith("/nginx.conf"):
        mode = "cache_on"
    else:
        mode = "unknown"
    return {"status": "ok" if running else "stopped", "running": running, "mode": mode, "nginx_source": src}

def classify_api(raw):
    if raw == "UNREACHABLE" or not raw.strip():
        return {"status": "unreachable", "running": False, "mode": "unknown", "redis_cache_enabled": None}
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    running = lines[0] == "true" if lines else False
    redis_val = None
    for line in lines[1:]:
        if line.startswith("WAR_ALARM_REDIS_CACHE_ENABLED="):
            redis_val = line.split("=", 1)[1].strip()
            break
    if not running:
        mode = "stopped"
    elif redis_val == "true":
        mode = "cache_on"
    elif redis_val == "false":
        mode = "baseline"
    else:
        mode = "unknown"
    return {"status": "ok" if running else "stopped", "running": running, "mode": mode, "redis_cache_enabled": redis_val}

hosts = {
    "vm-lb-mon": classify_lb(lb_raw),
    "vm-web01": classify_api(w1_raw),
    "vm-web02-data": classify_api(w2_raw),
}
observed_modes = {info["mode"] for info in hosts.values()}
mixed_state = len(observed_modes) > 1 or not observed_modes.issubset({"cache_on", "baseline"})

payload = {
    "captured_iso": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "reason": reason,
    "mixed_state_detected": mixed_state,
    "hosts": hosts,
    "recommended_manual_actions": [
        "./scripts/loadtest/run_ncp_benchmark.sh verify-state cache_on",
        "./scripts/loadtest/run_ncp_benchmark.sh switch cache_on",
    ],
}
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump(payload, fh, indent=2, ensure_ascii=False)

summary_parts = [f"{name}={info['mode']}" for name, info in hosts.items()]
print(
    f"DIAGNOSTIC ({reason}): mixed_state={mixed_state}; "
    + ", ".join(summary_parts)
    + f" -> saved {out_path}",
    file=sys.stderr,
)
print(
    "MANUAL RECOVERY REQUIRED: inspect live state with './scripts/loadtest/run_ncp_benchmark.sh verify-state cache_on' "
    "and converge all 3 VMs with './scripts/loadtest/run_ncp_benchmark.sh switch cache_on'.",
    file=sys.stderr,
)
PYEOF
}

cleanup_on_exit() {
  local exit_code=$?
  set +e
  if [[ "${RESTORE_WEB01_NEEDED}" == "true" ]]; then
    RESTORE_WEB01_NEEDED="false"
    log "Cleanup trap: ensuring waralarm_web01_api is started on ${WEB01_SSH}..." >&2
    run_ssh_private "${WEB01_SSH}" "docker start waralarm_web01_api" >&2 \
      || log "WARN: failed to start waralarm_web01_api during cleanup trap" >&2
  fi

  local active_switch="${SWITCH_IN_PROGRESS_MODE}"
  SWITCH_IN_PROGRESS_MODE=""

  if [[ "${exit_code}" -ne 0 && ( "${ROLLBACK_CACHE_ON_FAIL}" == "true" || "${RESTORE_CACHE_ON_NEEDED}" == "true" || "${active_switch}" == "baseline" ) ]]; then
    ROLLBACK_CACHE_ON_FAIL="false"
    RESTORE_CACHE_ON_NEEDED="false"
    log "Cleanup trap: rolling back failed baseline transition/benchmark to production cache_on across all 3 hosts..." >&2
    if ! apply_cache_mode "cache_on" "true" >&2; then
      log "ERROR: automatic cache_on rollback failed; inspecting 3-VM state for manual recovery." >&2
      report_cluster_state_diagnostic "rollback_to_cache_on_failed" >&2 || true
      exit_code=1
    fi
  elif [[ "${exit_code}" -ne 0 && "${active_switch}" == "cache_on" ]]; then
    if [[ "${ROLLBACK_CACHE_ON_TO_BASELINE}" == "true" ]]; then
      log "Cleanup trap: ROLLBACK_CACHE_ON_TO_BASELINE=true; rolling back failed cache_on transition to baseline..." >&2
      if ! apply_cache_mode "baseline" "true" >&2; then
        log "ERROR: automatic rollback to baseline failed; inspecting 3-VM state for manual recovery." >&2
        report_cluster_state_diagnostic "rollback_to_baseline_failed" >&2 || true
        exit_code=1
      fi
    else
      log "WARN: cache_on transition failed mid-sequence (no silent cache-OFF downgrade; inspecting live 3-VM state)." >&2
      report_cluster_state_diagnostic "switch_cache_on_failed" >&2 || true
    fi
  elif [[ "${exit_code}" -eq 0 && "${RESTORE_CACHE_ON_NEEDED}" == "true" && "${KEEP_BASELINE}" != "true" ]]; then
    RESTORE_CACHE_ON_NEEDED="false"
    log "Cleanup trap: restoring production cache_on state across all 3 hosts..." >&2
    if ! apply_cache_mode "cache_on" "true" >&2; then
      log "ERROR: automatic cache_on restore failed; run './scripts/loadtest/run_ncp_benchmark.sh switch cache_on' manually." >&2
      report_cluster_state_diagnostic "post_run_restore_cache_on_failed" >&2 || true
      exit_code=1
    fi
  fi
  exit "${exit_code}"
}
trap cleanup_on_exit EXIT

prom_query() {
  local expr="$1"
  local out_file="$2"
  local encoded_cmd
  encoded_cmd="$("${PYTHON_BIN}" -c '
import sys, urllib.parse
q = urllib.parse.quote(sys.argv[1], safe="")
print(f"curl -fsS \"http://127.0.0.1:9090/api/v1/query?query={q}\"")
' "${expr}")"
  run_ssh_lb "${encoded_cmd}" > "${out_file}"
}

prom_query_range() {
  local expr="$1"
  local start_s="$2"
  local end_s="$3"
  local step_s="$4"
  local out_file="$5"
  local encoded_cmd
  encoded_cmd="$("${PYTHON_BIN}" -c '
import sys, urllib.parse
q = urllib.parse.quote(sys.argv[1], safe="")
s, e, st = sys.argv[2], sys.argv[3], sys.argv[4]
print(f"curl -fsS \"http://127.0.0.1:9090/api/v1/query_range?query={q}&start={s}&end={e}&step={st}\"")
' "${expr}" "${start_s}" "${end_s}" "${step_s}")"
  run_ssh_lb "${encoded_cmd}" > "${out_file}"
}

snapshot_prometheus() {
  local prefix="$1"
  mkdir -p "${EVIDENCE_DIR}"
  prom_query 'up{job="waralarm-api"}' "${EVIDENCE_DIR}/${prefix}_up.json"
  prom_query 'war_alarm_map_cache_requests_total' "${EVIDENCE_DIR}/${prefix}_map_cache.json"
  prom_query 'war_alarm_http_requests_total' "${EVIDENCE_DIR}/${prefix}_http_requests.json"
  prom_query 'ALERTS{alertname="WarAlarmApiDown"}' "${EVIDENCE_DIR}/${prefix}_alerts.json"
}

poll_prometheus_timeline_step() {
  local out_jsonl="$1"
  local poll_ms poll_iso up_json alerts_json
  poll_ms="$("${PYTHON_BIN}" -c 'import time; print(int(time.time() * 1000))')"
  poll_iso="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
  up_json="$(run_ssh_lb "curl -fsS 'http://127.0.0.1:9090/api/v1/query?query=up%7Bjob%3D%22waralarm-api%22%7D'" 2>/dev/null || printf '{"status":"error"}')"
  alerts_json="$(run_ssh_lb "curl -fsS 'http://127.0.0.1:9090/api/v1/query?query=ALERTS%7Balertname%3D%22WarAlarmApiDown%22%7D'" 2>/dev/null || printf '{"status":"error"}')"
  "${PYTHON_BIN}" - "${out_jsonl}" "${poll_ms}" "${poll_iso}" "${up_json}" "${alerts_json}" <<'PYEOF'
import json, sys

path, poll_ms, poll_iso, raw_up, raw_alerts = sys.argv[1:6]
try:
    up_res = json.loads(raw_up).get("data", {}).get("result", [])
except Exception:
    up_res = []
try:
    alert_res = json.loads(raw_alerts).get("data", {}).get("result", [])
except Exception:
    alert_res = []

entry = {
    "poll_epoch_ms": int(poll_ms),
    "poll_iso": poll_iso,
    "up": {
        item.get("metric", {}).get("instance", "unknown"): item.get("value", [None, None])[1]
        for item in up_res
    },
    "alerts": [
        {
            "instance": item.get("metric", {}).get("instance", "unknown"),
            "alertstate": item.get("metric", {}).get("alertstate", "unknown"),
            "value": item.get("value", [None, None])[1],
        }
        for item in alert_res
    ],
}
with open(path, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
PYEOF
}

wait_for_api_container() {
  local target="$1"
  local container="$2"
  local expected_flag="$3"
  local api_bind_ip="$4"
  local attempt=0
  while (( attempt < 24 )); do
    local output
    output="$(run_ssh_private "${target}" "docker inspect --format '{{println .State.Running}}{{range .Config.Env}}{{println .}}{{end}}' ${container} 2>/dev/null || true")"
    if printf '%s\n' "${output}" | head -n 1 | grep -q '^true$' \
      && printf '%s\n' "${output}" | grep -q "^WAR_ALARM_REDIS_CACHE_ENABLED=${expected_flag}$"; then
      if run_ssh_lb "curl -fsS --noproxy '*' --max-time 2 http://${api_bind_ip}:8000/health/ready >/dev/null 2>&1"; then
        return 0
      fi
    fi
    attempt=$((attempt + 1))
    sleep 2
  done
  die "Timed out waiting for ${container} (${target}, ${api_bind_ip}:8000) with WAR_ALARM_REDIS_CACHE_ENABLED=${expected_flag}"
}

verify_container_state() {
  local mode="$1"
  local expected_redis expected_nginx_suffix
  case "${mode}" in
    baseline)
      expected_redis="false"
      expected_nginx_suffix="/nginx.baseline.conf"
      ;;
    cache_on)
      expected_redis="true"
      expected_nginx_suffix="/nginx.conf"
      ;;
    *)
      die "Unsupported mode '${mode}' (expected baseline or cache_on)"
      ;;
  esac

  log "Verifying 3-VM container configuration for mode=${mode}..."

  local lb_mount
  lb_mount="$(run_ssh_lb "docker inspect --format '{{.State.Running}}|{{range .Mounts}}{{if eq .Destination \"/etc/nginx/nginx.conf\"}}{{.Source}}{{end}}{{end}}' waralarm_lb_nginx")"
  local lb_running="${lb_mount%%|*}"
  local lb_src="${lb_mount#*|}"
  [[ "${lb_running}" == "true" ]] || die "waralarm_lb_nginx is not running on ${LB_MON_SSH}"
  [[ "${lb_src}" == *"${expected_nginx_suffix}" ]] || die "waralarm_lb_nginx mount mismatch: got '${lb_src}', expected suffix '${expected_nginx_suffix}'"
  run_ssh_lb "docker exec waralarm_lb_nginx nginx -t >/dev/null" || die "nginx -t failed inside waralarm_lb_nginx"

  local target container api_bind_ip
  for triple in "${WEB01_SSH}:waralarm_web01_api:10.30.2.11" "${WEB02_DATA_SSH}:waralarm_web02_api:10.30.2.12"; do
    target="${triple%%:*}"
    local rest="${triple#*:}"
    container="${rest%%:*}"
    api_bind_ip="${rest##*:}"
    local info
    info="$(run_ssh_private "${target}" "docker inspect --format '{{println .State.Running}}{{range .Config.Env}}{{println .}}{{end}}' ${container}")"
    if ! printf '%s\n' "${info}" | head -n 1 | grep -q '^true$'; then
      die "${container} on ${target} is not running"
    fi
    if ! printf '%s\n' "${info}" | grep -q "^WAR_ALARM_REDIS_CACHE_ENABLED=${expected_redis}$"; then
      die "Mixed state detected on ${target} (${container}): expected WAR_ALARM_REDIS_CACHE_ENABLED=${expected_redis}"
    fi

    # Verify each private API backend HTTP X-Redis-Cache header individually from vm-lb-mon
    local direct_headers direct_redis_hdr
    direct_headers="$(run_ssh_lb "curl -fsS -D - -o /dev/null --noproxy '*' --max-time 5 'http://${api_bind_ip}:8000/api/v1/map/incidents?days=7&severity=critical,high,caution'")" \
      || die "Direct backend probe to ${api_bind_ip}:8000 failed"
    direct_redis_hdr="$(printf '%s\n' "${direct_headers}" | awk -F': *' 'tolower($1)=="x-redis-cache"{gsub(/\r/,"",$2); print tolower($2); exit}')"
    if [[ "${mode}" == "baseline" && "${direct_redis_hdr}" != "disabled" ]]; then
      die "Direct backend ${api_bind_ip}:8000 returned X-Redis-Cache='${direct_redis_hdr}', expected 'disabled'"
    elif [[ "${mode}" == "cache_on" && "${direct_redis_hdr}" != "hit" && "${direct_redis_hdr}" != "miss" ]]; then
      die "Direct backend ${api_bind_ip}:8000 returned X-Redis-Cache='${direct_redis_hdr}', expected 'hit' or 'miss'"
    fi
  done

  log "Container & direct backend verification passed on all 3 hosts (Nginx=${lb_src}, Redis=${expected_redis}, verified 10.30.2.11 & 10.30.2.12 directly)."
}

verify_http_probes() {
  local mode="$1"
  mkdir -p "${EVIDENCE_DIR}"
  local probe_log="${EVIDENCE_DIR}/preflight_${mode}_$(date -u '+%Y%m%dT%H%M%SZ').log"

  log "Sending ${VERIFY_HTTP_PROBES} public Nginx entrypoint probes to ${BASE_URL}/api/v1/map/incidents (per-backend state verified in verify_container_state)..."

  "${PYTHON_BIN}" - "${BASE_URL}" "${mode}" "${VERIFY_HTTP_PROBES}" "${INSECURE_SKIP_TLS_VERIFY}" "${probe_log}" <<'PYEOF'
import subprocess
import sys

base_url = sys.argv[1]
mode = sys.argv[2]
count = int(sys.argv[3])
insecure = sys.argv[4].lower() == "true"
log_path = sys.argv[5]

url = f"{base_url}/api/v1/map/incidents?days=7&severity=critical,high,caution"

valid_cache_on_nginx = {"HIT", "MISS", "EXPIRED", "UPDATING", "STALE", "REVALIDATED"}
valid_cache_on_redis = {"hit", "miss"}

lines = []
failures = []

for i in range(1, count + 1):
    cmd = ["curl", "-sS", "-D", "-", "-o", "/dev/null", "--max-time", "5"]
    if insecure:
        cmd.append("-k")
    cmd.append(url)
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        err = (proc.stderr or f"curl exit {proc.returncode}").strip()
        failures.append(f"probe {i}: request failed ({err})")
        lines.append(f"probe={i} error={err}")
        continue

    raw_blocks = [b.strip() for b in proc.stdout.replace("\r\n", "\n").split("\n\n") if b.strip()]
    last_block = raw_blocks[-1].splitlines() if raw_blocks else []
    status = 0
    headers = {}
    for idx, hdr_line in enumerate(last_block):
        if idx == 0 and hdr_line.upper().startswith("HTTP/"):
            parts = hdr_line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                status = int(parts[1])
        elif ":" in hdr_line:
            k, v = hdr_line.split(":", 1)
            headers[k.strip().lower()] = v.strip()

    nginx_hdr = headers.get("x-cache-status", "").upper()
    redis_hdr = headers.get("x-redis-cache", "").lower()

    line = f"probe={i} status={status} X-Cache-Status={nginx_hdr or '<empty>'} X-Redis-Cache={redis_hdr or '<empty>'}"
    lines.append(line)

    if status != 200:
        failures.append(f"{line} -> expected HTTP 200")
        continue
    if mode == "baseline":
        if nginx_hdr != "OFF" or redis_hdr != "disabled":
            failures.append(f"{line} -> expected X-Cache-Status=OFF and X-Redis-Cache=disabled (mixed or cached state)")
    elif mode == "cache_on":
        if nginx_hdr not in valid_cache_on_nginx or redis_hdr not in valid_cache_on_redis:
            failures.append(f"{line} -> expected active Nginx L1 and Redis L2 (hit/miss)")

with open(log_path, "w", encoding="utf-8") as fh:
    fh.write("\n".join(lines) + "\n")

if failures:
    sys.stderr.write("\n".join(failures) + "\n")
    sys.exit(1)

print(f"Pre-flight HTTP check passed ({count}/{count} probes consistent with mode={mode}; log={log_path}).")
PYEOF
}

apply_cache_mode() {
  local mode="$1"
  local in_rollback="${2:-false}"
  local redis_flag nginx_conf
  case "${mode}" in
    baseline)
      redis_flag="false"
      nginx_conf="./nginx/nginx.baseline.conf"
      if [[ "${in_rollback}" != "true" ]]; then
        # Roll back to cache_on automatically if switching to baseline fails mid-sequence.
        ROLLBACK_CACHE_ON_FAIL="true"
        SWITCH_IN_PROGRESS_MODE="baseline"
      fi
      ;;
    cache_on)
      redis_flag="true"
      nginx_conf="./nginx/nginx.conf"
      if [[ "${in_rollback}" != "true" ]]; then
        SWITCH_IN_PROGRESS_MODE="cache_on"
      fi
      ;;
    *)
      die "Unsupported mode '${mode}'"
      ;;
  esac

  log "Sequentially applying mode=${mode} across vm-web01, vm-web02-data, and vm-lb-mon (traffic will fail gate until all 3 VMs verify)..."
  run_ssh_private "${WEB01_SSH}" \
    "cd '${REMOTE_REPO_DIR}/deploy/ncp/web01' && WAR_ALARM_REDIS_CACHE_ENABLED=${redis_flag} docker compose up -d --force-recreate --no-deps api"
  run_ssh_private "${WEB02_DATA_SSH}" \
    "cd '${REMOTE_REPO_DIR}/deploy/ncp/web02-data' && WAR_ALARM_REDIS_CACHE_ENABLED=${redis_flag} docker compose up -d --force-recreate --no-deps api"
  run_ssh_lb \
    "cd '${REMOTE_REPO_DIR}/deploy/ncp/lb-mon' && NGINX_CONF_PATH=${nginx_conf} docker compose up -d --force-recreate --no-deps nginx"

  wait_for_api_container "${WEB01_SSH}" "waralarm_web01_api" "${redis_flag}" "10.30.2.11"
  wait_for_api_container "${WEB02_DATA_SSH}" "waralarm_web02_api" "${redis_flag}" "10.30.2.12"

  verify_container_state "${mode}"
  verify_http_probes "${mode}"
  if [[ "${in_rollback}" != "true" ]]; then
    SWITCH_IN_PROGRESS_MODE=""
    if [[ "${mode}" == "baseline" ]]; then
      ROLLBACK_CACHE_ON_FAIL="false"
    fi
  fi
}

summarize_prometheus_cache_delta() {
  local cache_before_json="$1"
  local cache_after_json="$2"
  local http_before_json="$3"
  local http_after_json="$4"
  local duration_sec="$5"
  local out_json="$6"
  local scrape_interval_sec="${7:-${PROM_SCRAPE_INTERVAL_SEC}}"
  "${PYTHON_BIN}" - "${cache_before_json}" "${cache_after_json}" "${http_before_json}" "${http_after_json}" "${duration_sec}" "${out_json}" "${scrape_interval_sec}" <<'PYEOF'
import json
import sys

def load_outcomes(path):
    with open(path, encoding="utf-8") as fh:
        payload = json.load(fh)
    totals = {}
    for item in payload.get("data", {}).get("result", []):
        outcome = item.get("metric", {}).get("outcome", "unknown")
        val = float(item.get("value", [0, "0"])[1])
        totals[outcome] = totals.get(outcome, 0.0) + val
    return totals

def load_http_by_instance(path):
    with open(path, encoding="utf-8") as fh:
        payload = json.load(fh)
    totals = {}
    ts_vals = []
    for item in payload.get("data", {}).get("result", []):
        inst = item.get("metric", {}).get("instance", "unknown")
        ts_raw, val_raw = item.get("value", [None, "0"])
        if ts_raw is not None:
            ts_vals.append(float(ts_raw))
        totals[inst] = totals.get(inst, 0.0) + float(val_raw)
    return totals, (max(ts_vals) if ts_vals else None)

before = load_outcomes(sys.argv[1])
after = load_outcomes(sys.argv[2])
outcomes = sorted(set(before) | set(after))
delta = {k: max(0.0, after.get(k, 0.0) - before.get(k, 0.0)) for k in outcomes}
hits = delta.get("hit", 0.0)
misses = delta.get("miss", 0.0)
denom = hits + misses
hit_rate_pct = (hits / denom * 100.0) if denom > 0 else None

http_before, ts_before = load_http_by_instance(sys.argv[3])
http_after, ts_after = load_http_by_instance(sys.argv[4])
wall_sec = max(1, int(sys.argv[5]))
prom_dt = (ts_after - ts_before) if (ts_before is not None and ts_after is not None and ts_after > ts_before) else float(wall_sec)
instances = sorted(set(http_before) | set(http_after))
http_delta_by_instance = {
    inst: round(max(0.0, http_after.get(inst, 0.0) - http_before.get(inst, 0.0)), 2)
    for inst in instances
}
http_rps_by_instance = {
    inst: round(http_delta_by_instance[inst] / prom_dt, 3)
    for inst in instances
}

summary = {
    "source_metric": "war_alarm_map_cache_requests_total",
    "scrape_interval_sec": int(sys.argv[7]),
    "window_wall_sec": wall_sec,
    "prometheus_sample_span_sec": round(prom_dt, 2),
    "quantization_note": f"Prometheus scrape interval is {sys.argv[7]}s; counter span reflects actual sample timestamps.",
    "before": before,
    "after": after,
    "delta": delta,
    "redis_l2_hit_rate_pct": round(hit_rate_pct, 2) if hit_rate_pct is not None else None,
    "http_requests_delta_by_instance": http_delta_by_instance,
    "http_mean_rps_by_instance": http_rps_by_instance,
}
with open(sys.argv[6], "w", encoding="utf-8") as fh:
    json.dump(summary, fh, indent=2, ensure_ascii=False)
print(json.dumps(summary, ensure_ascii=False))
PYEOF
}

run_k6_cache_benchmark() {
  local mode="$1"
  require_cmd "${K6_BIN}"
  mkdir -p "${EVIDENCE_DIR}"

  if [[ "${mode}" == "baseline" ]]; then
    RESTORE_CACHE_ON_NEEDED="true"
  fi

  apply_cache_mode "${mode}"
  local bench_start_s bench_end_s
  bench_start_s="$(date -u '+%s')"
  snapshot_prometheus "prom_${mode}_before"

  log "Running k6 MODE=${mode} (DURATION=${BENCH_DURATION}, TARGET_VUS=${TARGET_VUS})..."
  "${K6_BIN}" run \
    -e "BASE_URL=${BASE_URL}" \
    -e "MODE=${mode}" \
    -e "DURATION=${BENCH_DURATION}" \
    -e "TARGET_VUS=${TARGET_VUS}" \
    -e "INSECURE_SKIP_TLS_VERIFY=${INSECURE_SKIP_TLS_VERIFY}" \
    --summary-export "${EVIDENCE_DIR}/k6_${mode}.json" \
    "${K6_SCRIPT}" | tee "${EVIDENCE_DIR}/k6_${mode}_stdout.log"

  snapshot_prometheus "prom_${mode}_after"
  bench_end_s="$(date -u '+%s')"
  local bench_dur_s=$(( bench_end_s - bench_start_s ))
  prom_query_range 'sum by (outcome) (rate(war_alarm_map_cache_requests_total[30s]))' \
    "$((bench_start_s - 5))" "$((bench_end_s + 5))" "${PROM_RANGE_STEP_SEC}" \
    "${EVIDENCE_DIR}/prom_${mode}_range_map_cache_rate.json"
  prom_query_range 'sum by (instance) (rate(war_alarm_http_requests_total{job="waralarm-api"}[30s]))' \
    "$((bench_start_s - 5))" "$((bench_end_s + 5))" "${PROM_RANGE_STEP_SEC}" \
    "${EVIDENCE_DIR}/prom_${mode}_range_http_rps.json"

  summarize_prometheus_cache_delta \
    "${EVIDENCE_DIR}/prom_${mode}_before_map_cache.json" \
    "${EVIDENCE_DIR}/prom_${mode}_after_map_cache.json" \
    "${EVIDENCE_DIR}/prom_${mode}_before_http_requests.json" \
    "${EVIDENCE_DIR}/prom_${mode}_after_http_requests.json" \
    "${bench_dur_s}" \
    "${EVIDENCE_DIR}/prom_${mode}_cache_summary.json" \
    "${PROM_SCRAPE_INTERVAL_SEC}"

  if [[ "${mode}" == "baseline" && "${KEEP_BASELINE}" != "true" ]]; then
    log "Restoring production cache_on state after baseline..."
    apply_cache_mode "cache_on"
    RESTORE_CACHE_ON_NEEDED="false"
  fi
}

run_failover_drill() {
  require_cmd "${K6_BIN}"
  mkdir -p "${EVIDENCE_DIR}"

  apply_cache_mode "cache_on"
  local drill_start_s drill_end_s
  drill_start_s="$(date -u '+%s')"
  snapshot_prometheus "prom_failover_before"
  local poll_jsonl="${EVIDENCE_DIR}/prom_failover_poll_timeline.jsonl"
  : > "${poll_jsonl}"

  log "Starting k6 MODE=failover (DURATION=${FAILOVER_DURATION}, FAILOVER_VUS=${FAILOVER_VUS}, RECOVERY_STREAK=${RECOVERY_STREAK})..."
  local k6_pid
  "${K6_BIN}" run \
    -e "BASE_URL=${BASE_URL}" \
    -e "MODE=failover" \
    -e "DURATION=${FAILOVER_DURATION}" \
    -e "FAILOVER_VUS=${FAILOVER_VUS}" \
    -e "RECOVERY_STREAK=${RECOVERY_STREAK}" \
    -e "DEGRADED_LATENCY_MS=${DEGRADED_LATENCY_MS}" \
    -e "INSECURE_SKIP_TLS_VERIFY=${INSECURE_SKIP_TLS_VERIFY}" \
    --summary-export "${EVIDENCE_DIR}/k6_failover.json" \
    "${K6_SCRIPT}" > "${EVIDENCE_DIR}/k6_failover_stdout.log" 2>&1 &
  k6_pid=$!

  log "Waiting ${FAULT_WARMUP_SEC}s pre-fault warm-up before stopping waralarm_web01_api..."
  sleep "${FAULT_WARMUP_SEC}"

  RESTORE_WEB01_NEEDED="true"
  local fault_start_epoch_ms fault_start_iso fault_done_epoch_ms fault_done_iso
  fault_start_epoch_ms="$("${PYTHON_BIN}" -c 'import time; print(int(time.time() * 1000))')"
  fault_start_iso="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
  log "Injecting fault on ${WEB01_SSH}: docker stop waralarm_web01_api (fault_start_epoch_ms=${fault_start_epoch_ms})..."
  run_ssh_private "${WEB01_SSH}" "docker stop waralarm_web01_api"
  fault_done_epoch_ms="$("${PYTHON_BIN}" -c 'import time; print(int(time.time() * 1000))')"
  fault_done_iso="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
  log "Fault stop completed on ${WEB01_SSH} (fault_done_epoch_ms=${fault_done_epoch_ms})."

  log "Holding fault for ${FAULT_HOLD_SEC}s and polling Prometheus every ${PROM_POLL_INTERVAL_SEC}s..."
  local hold_deadline_s=$(( $(date -u '+%s') + FAULT_HOLD_SEC ))
  while true; do
    poll_prometheus_timeline_step "${poll_jsonl}"
    local now_s
    now_s="$(date -u '+%s')"
    if (( now_s >= hold_deadline_s )); then
      break
    fi
    local remaining_s=$(( hold_deadline_s - now_s ))
    local step_sleep="${PROM_POLL_INTERVAL_SEC}"
    if (( remaining_s < step_sleep )); then
      step_sleep="${remaining_s}"
    fi
    sleep "${step_sleep}"
  done
  snapshot_prometheus "prom_failover_during"

  local recover_cmd_epoch_ms recover_cmd_iso recover_done_epoch_ms recover_done_iso
  recover_cmd_epoch_ms="$("${PYTHON_BIN}" -c 'import time; print(int(time.time() * 1000))')"
  recover_cmd_iso="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
  log "Restoring waralarm_web01_api on ${WEB01_SSH}..."
  run_ssh_private "${WEB01_SSH}" "docker start waralarm_web01_api"
  wait_for_api_container "${WEB01_SSH}" "waralarm_web01_api" "true" "10.30.2.11"
  RESTORE_WEB01_NEEDED="false"
  recover_done_epoch_ms="$("${PYTHON_BIN}" -c 'import time; print(int(time.time() * 1000))')"
  recover_done_iso="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

  wait "${k6_pid}"
  poll_prometheus_timeline_step "${poll_jsonl}"
  snapshot_prometheus "prom_failover_after"
  drill_end_s="$(date -u '+%s')"

  prom_query_range 'up{job="waralarm-api"}' \
    "$((drill_start_s - 10))" "$((drill_end_s + 10))" "${PROM_RANGE_STEP_SEC}" \
    "${EVIDENCE_DIR}/prom_failover_range_up.json"
  prom_query_range 'sum by (instance) (rate(war_alarm_http_requests_total{job="waralarm-api"}[30s]))' \
    "$((drill_start_s - 10))" "$((drill_end_s + 10))" "${PROM_RANGE_STEP_SEC}" \
    "${EVIDENCE_DIR}/prom_failover_range_http_rps.json"
  prom_query_range 'ALERTS{alertname="WarAlarmApiDown"}' \
    "$((drill_start_s - 10))" "$((drill_end_s + 10))" "${PROM_RANGE_STEP_SEC}" \
    "${EVIDENCE_DIR}/prom_failover_range_alerts.json"

  "${PYTHON_BIN}" - "${EVIDENCE_DIR}" "${fault_start_epoch_ms}" "${fault_start_iso}" "${fault_done_epoch_ms}" "${fault_done_iso}" "${recover_cmd_epoch_ms}" "${recover_cmd_iso}" "${recover_done_epoch_ms}" "${recover_done_iso}" "${RECOVERY_STREAK}" "${DEGRADED_LATENCY_MS}" "${PROM_SCRAPE_INTERVAL_SEC}" "${PROM_EVAL_INTERVAL_SEC}" "${PROM_POLL_INTERVAL_SEC}" "${PROM_RANGE_STEP_SEC}" <<'PYEOF'
from datetime import datetime, timezone
import json
import os
import sys

evidence_dir = sys.argv[1]
fault_start_ms = int(sys.argv[2])
fault_start_iso = sys.argv[3]
fault_done_ms = int(sys.argv[4])
fault_done_iso = sys.argv[5]
recover_cmd_ms = int(sys.argv[6])
recover_cmd_iso = sys.argv[7]
recover_done_ms = int(sys.argv[8])
recover_done_iso = sys.argv[9]
recovery_streak_target = int(sys.argv[10])
degraded_threshold_ms = float(sys.argv[11])
prom_scrape_interval_s = int(sys.argv[12])
prom_eval_interval_s = int(sys.argv[13])
prom_poll_interval_s = int(sys.argv[14])
prom_range_step_s = int(sys.argv[15])

def epoch_s_to_iso(sec_val):
    if sec_val is None:
        return None
    return datetime.fromtimestamp(float(sec_val), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

with open(os.path.join(evidence_dir, "k6_failover.json"), encoding="utf-8") as fh:
    k6_summary = json.load(fh)

events = []
probes = []
http_failures = []
with open(os.path.join(evidence_dir, "k6_failover_stdout.log"), encoding="utf-8") as fh:
    for line in fh:
        if "[FAILOVER_EVENT] " in line:
            raw = line.split("[FAILOVER_EVENT] ", 1)[1].strip()
            try:
                events.append(json.loads(raw))
            except json.JSONDecodeError:
                pass
        elif "[FAILOVER_PROBE] " in line:
            raw = line.split("[FAILOVER_PROBE] ", 1)[1].strip()
            try:
                probes.append(json.loads(raw))
            except json.JSONDecodeError:
                pass
        elif "[FAILOVER_HTTP_FAILURE] " in line:
            raw = line.split("[FAILOVER_HTTP_FAILURE] ", 1)[1].strip()
            try:
                http_failures.append(json.loads(raw))
            except json.JSONDecodeError:
                pass

# Strictly evaluate stabilization using ONLY probes started AFTER container stop completed.
post_stop_probes = [
    p for p in probes if int(p.get("probe_start_epoch_ms", 0)) >= fault_done_ms
]
post_stop_streak = 0
post_stop_first_ok_ms = None
stabilized_confirmed_ms = None
for p in post_stop_probes:
    if p.get("healthy"):
        if post_stop_streak == 0:
            post_stop_first_ok_ms = int(p["probe_start_epoch_ms"])
        post_stop_streak += 1
        if post_stop_streak >= recovery_streak_target:
            stabilized_confirmed_ms = int(p.get("probe_end_epoch_ms", p["probe_start_epoch_ms"]))
            break
    else:
        post_stop_streak = 0
        post_stop_first_ok_ms = None

pre_fault_degraded = [
    p for p in probes
    if int(p.get("probe_end_epoch_ms", p.get("probe_start_epoch_ms", 0))) < fault_start_ms
    and p.get("healthy")
    and max(float(p.get("ready_ms", 0)), float(p.get("incidents_ms", 0))) > degraded_threshold_ms
]
during_stop_degraded = [
    p for p in probes
    if int(p.get("probe_end_epoch_ms", p.get("probe_start_epoch_ms", 0))) >= fault_start_ms
    and int(p.get("probe_start_epoch_ms", 0)) < fault_done_ms
    and p.get("healthy")
    and max(float(p.get("ready_ms", 0)), float(p.get("incidents_ms", 0))) > degraded_threshold_ms
]
post_stop_degraded = [
    p for p in post_stop_probes
    if p.get("healthy")
    and max(float(p.get("ready_ms", 0)), float(p.get("incidents_ms", 0))) > degraded_threshold_ms
]

metrics = k6_summary.get("metrics", {})
total_failed_k6 = int(
    metrics.get("waralarm_failover_failed_requests_total", {}).get("values", {}).get("count", 0)
)
rto_vals = metrics.get("waralarm_failover_rto_ms", {}).get("values", {})
degraded_count = metrics.get("waralarm_failover_degraded_probes_total", {}).get("values", {}).get("count", 0)

pre_fault_failures = [
    f for f in http_failures if int(f.get("req_end_epoch_ms", 0)) < fault_start_ms
]
during_stop_failures = [
    f for f in http_failures
    if int(f.get("req_end_epoch_ms", 0)) >= fault_start_ms
    and int(f.get("req_start_epoch_ms", 0)) < fault_done_ms
]
post_stop_failures = [
    f for f in http_failures if int(f.get("req_start_epoch_ms", 0)) >= fault_done_ms
]
fault_window_failures = during_stop_failures + post_stop_failures

if http_failures or total_failed_k6 == 0:
    attribution_mode = "per_request_timestamp"
    pre_fault_failed_count = len(pre_fault_failures)
    during_stop_failed_count = len(during_stop_failures)
    post_stop_failed_count = len(post_stop_failures)
    fault_window_failed_count = len(fault_window_failures)
else:
    attribution_mode = "k6_total_unscoped_fallback"
    pre_fault_failed_count = 0
    during_stop_failed_count = None
    post_stop_failed_count = None
    fault_window_failed_count = total_failed_k6

def load_prom(name):
    with open(os.path.join(evidence_dir, name), encoding="utf-8") as fh:
        return json.load(fh).get("data", {}).get("result", [])

def sum_http_with_ts(name):
    totals = {}
    ts_list = []
    for item in load_prom(name):
        inst = item.get("metric", {}).get("instance", "unknown")
        ts_raw, val_raw = item.get("value", [None, "0"])
        if ts_raw is not None:
            ts_list.append(float(ts_raw))
        totals[inst] = totals.get(inst, 0.0) + float(val_raw)
    return totals, (max(ts_list) if ts_list else None)

def interval_delta(b_totals, b_ts, e_totals, e_ts):
    dt = (e_ts - b_ts) if (b_ts is not None and e_ts is not None and e_ts > b_ts) else None
    instances = sorted(set(b_totals) | set(e_totals))
    deltas = {i: round(max(0.0, e_totals.get(i, 0.0) - b_totals.get(i, 0.0)), 2) for i in instances}
    rps = {i: (round(deltas[i] / dt, 3) if dt else None) for i in instances}
    return {
        "window_sec": round(dt, 2) if dt else None,
        "requests_delta_by_instance": deltas,
        "mean_rps_by_instance": rps,
    }

http_b, ts_b = sum_http_with_ts("prom_failover_before_http_requests.json")
http_d, ts_d = sum_http_with_ts("prom_failover_during_http_requests.json")
http_a, ts_a = sum_http_with_ts("prom_failover_after_http_requests.json")

range_up = load_prom("prom_failover_range_up.json")
up_transitions = {}
for series in range_up:
    inst = series.get("metric", {}).get("instance", "unknown")
    values = series.get("values", [])
    down_ts = next((float(ts) for ts, v in values if float(v) == 0.0), None)
    recover_ts = None
    if down_ts is not None:
        recover_ts = next((float(ts) for ts, v in values if float(ts) > down_ts and float(v) == 1.0), None)
    up_transitions[inst] = {
        "first_down_ts_iso": epoch_s_to_iso(down_ts),
        "first_recovered_ts_iso": epoch_s_to_iso(recover_ts),
    }

range_alerts = load_prom("prom_failover_range_alerts.json")
alert_timeline = {}
for series in range_alerts:
    state = series.get("metric", {}).get("alertstate", "unknown")
    inst = series.get("metric", {}).get("instance", "unknown")
    values = series.get("values", [])
    active_ts = [float(ts) for ts, v in values if float(v) > 0.0]
    if active_ts:
        alert_timeline.setdefault(inst, {})[state] = {
            "first_seen_iso": epoch_s_to_iso(min(active_ts)),
            "last_seen_iso": epoch_s_to_iso(max(active_ts)),
            "samples": len(active_ts),
        }

poll_timeline = []
poll_path = os.path.join(evidence_dir, "prom_failover_poll_timeline.jsonl")
if os.path.isfile(poll_path):
    with open(poll_path, encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                poll_timeline.append(json.loads(line))

fault_recovered_events = [
    e for e in events
    if e.get("event") == "recovered" and int(e.get("outage_start_epoch_ms", 0)) >= fault_start_ms
]
fault_outage_rto_ms = [
    int(e["rto_ms"])
    for e in fault_recovered_events
    if "rto_ms" in e
]
fault_to_recover_ms = [
    int(e["recovered_epoch_ms"]) - fault_done_ms
    for e in fault_recovered_events
    if int(e.get("recovered_epoch_ms", 0)) >= fault_done_ms
]

stabilized_ok = (post_stop_first_ok_ms is not None and stabilized_confirmed_ms is not None)
fault_done_to_first_ok_ms = (
    max(0, post_stop_first_ok_ms - fault_done_ms) if stabilized_ok else None
)
fault_done_to_stabilized_confirmed_ms = (
    max(0, stabilized_confirmed_ms - fault_done_ms) if stabilized_ok else None
)

zero_downtime_transition = (fault_window_failed_count == 0)
if zero_downtime_transition:
    if pre_fault_failed_count == 0:
        classification = "무중단 전환 (장애 구간 HTTP 실패 0건)"
    else:
        classification = (
            f"무중단 전환 (장애 구간 HTTP 실패 0건; 장애 주입 전 일시 오류 {pre_fault_failed_count}건 별도)"
        )
else:
    classification = "장애 구간 HTTP 중단 발생 후 복구 (Outage RTO)"

report = {
    "classification": classification,
    "zero_downtime_transition": zero_downtime_transition,
    "fault_injection": {
        "fault_start_epoch_ms": fault_start_ms,
        "fault_start_iso": fault_start_iso,
        "fault_done_epoch_ms": fault_done_ms,
        "fault_done_iso": fault_done_iso,
        "recover_cmd_epoch_ms": recover_cmd_ms,
        "recover_cmd_iso": recover_cmd_iso,
        "recover_done_epoch_ms": recover_done_ms,
        "recover_done_iso": recover_done_iso,
    },
    "failure_breakdown": {
        "attribution_mode": attribution_mode,
        "total_failed_requests_k6": total_failed_k6,
        "pre_fault_failed_requests": pre_fault_failed_count,
        "fault_window_failed_requests": fault_window_failed_count,
        "during_stop_failed_requests": during_stop_failed_count,
        "post_stop_failed_requests": post_stop_failed_count,
        "fault_window_outage_rto_ms": fault_outage_rto_ms,
        "fault_done_to_recover_ms": fault_to_recover_ms,
    },
    "post_stop_stabilization": {
        "anchor": "fault_done_epoch_ms (only probes with probe_start_epoch_ms >= fault_done_epoch_ms)",
        "post_stop_probe_count": len(post_stop_probes),
        "recovery_streak_target": recovery_streak_target,
        "stabilized": stabilized_ok,
        "stabilized_streak_first_ok_epoch_ms": post_stop_first_ok_ms if stabilized_ok else None,
        "stabilized_streak_first_ok_iso": epoch_s_to_iso(post_stop_first_ok_ms / 1000.0) if stabilized_ok else None,
        "fault_done_to_first_ok_ms": fault_done_to_first_ok_ms,
        "stabilized_confirmed_epoch_ms": stabilized_confirmed_ms if stabilized_ok else None,
        "stabilized_confirmed_iso": epoch_s_to_iso(stabilized_confirmed_ms / 1000.0) if stabilized_ok else None,
        "fault_done_to_stabilized_confirmed_ms": fault_done_to_stabilized_confirmed_ms,
        "post_stop_degraded_probe_count": len(post_stop_degraded),
        "during_stop_degraded_probe_count": len(during_stop_degraded),
        "pre_fault_degraded_probe_count": len(pre_fault_degraded),
    },
    "k6_metrics": {
        "failed_requests_total_run": total_failed_k6,
        "degraded_probes_total_run": degraded_count,
        "rto_ms_total_run": rto_vals,
        "fault_done_to_recover_ms": fault_to_recover_ms,
        "incidents_duration_ms": metrics.get("waralarm_incidents_list_duration_ms", {}).get("values", {}),
        "health_ready_duration_ms": metrics.get("waralarm_health_ready_duration_ms", {}).get("values", {}),
    },
    "failover_events": events,
    "prometheus": {
        "measurement_resolution": {
            "scrape_interval_sec": prom_scrape_interval_s,
            "evaluation_interval_sec": prom_eval_interval_s,
            "query_range_step_sec": prom_range_step_s,
            "poll_interval_sec": prom_poll_interval_s,
            "observation_lag_bound_sec": f"0~{prom_scrape_interval_s}",
            "waralarm_api_down_for_sec": 60,
            "note": (
                f"Prometheus scrapes every {prom_scrape_interval_s}s and evaluates alert rules every "
                f"{prom_eval_interval_s}s; query_range step={prom_range_step_s}s and "
                f"{prom_poll_interval_s}s polling resample cached TSDB state and have a 0~{prom_scrape_interval_s}s quantization lag."
            ),
        },
        "interval_deltas": {
            "before_to_during": interval_delta(http_b, ts_b, http_d, ts_d),
            "during_to_after": interval_delta(http_d, ts_d, http_a, ts_a),
        },
        "up_range_transitions": up_transitions,
        "alert_range_timeline": alert_timeline,
        "poll_timeline": poll_timeline,
        "range_http_rps_series": load_prom("prom_failover_range_http_rps.json"),
    },
}

out_path = os.path.join(evidence_dir, "failover_drill_summary.json")
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump(report, fh, indent=2, ensure_ascii=False)
print(f"Failover drill summary written to {out_path} ({report['classification']})")
PYEOF
}

main() {
  local cmd="${1:-}"
  case "${cmd}" in
    -h|--help|"")
      usage
      [[ -n "${cmd}" ]] && exit 0 || exit 1
      ;;
    switch)
      local mode="${2:-}"
      [[ -n "${mode}" ]] || die "switch requires <baseline|cache_on>"
      require_cmd ssh
      require_cmd curl
      require_cmd "${PYTHON_BIN}"
      require_target_env
      apply_cache_mode "${mode}"
      ;;
    verify-state)
      local mode="${2:-}"
      [[ -n "${mode}" ]] || die "verify-state requires <baseline|cache_on>"
      require_cmd ssh
      require_cmd curl
      require_cmd "${PYTHON_BIN}"
      require_target_env
      verify_container_state "${mode}"
      verify_http_probes "${mode}"
      ;;
    baseline)
      require_cmd ssh
      require_cmd curl
      require_cmd "${PYTHON_BIN}"
      require_target_env
      run_k6_cache_benchmark "baseline"
      ;;
    cache_on|cache-on)
      require_cmd ssh
      require_cmd curl
      require_cmd "${PYTHON_BIN}"
      require_target_env
      run_k6_cache_benchmark "cache_on"
      ;;
    failover)
      require_cmd ssh
      require_cmd curl
      require_cmd "${PYTHON_BIN}"
      require_target_env
      run_failover_drill
      ;;
    all)
      require_cmd ssh
      require_cmd curl
      require_cmd "${PYTHON_BIN}"
      require_target_env
      run_k6_cache_benchmark "baseline"
      run_k6_cache_benchmark "cache_on"
      run_failover_drill
      ;;
    *)
      die "Unknown command '${cmd}'. Run with --help for usage."
      ;;
  esac
}

main "$@"

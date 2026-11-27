#!/usr/bin/env bash
# Bring the stack up VM by VM with a health check after every step.
#
#   scripts/deploy/bring_up.sh <phase>... [--dry-run]       phases: egress docker data app edge   (or: all)
#
# Why this order (differs from "web02 -> web01 -> lb"): the private VMs have NO internet except the lb's tinyproxy, and
# they need it to install Docker and to pull postgres/redis/exporter images. So the lb egress comes first:
#   egress  lb    : Docker (direct), bootstrap-lb-mon.sh, compose up tinyproxy (needs the lb .env: push_env.sh lb)
#   docker  web02, web01 : Docker via tinyproxy + daemon proxy drop-in   (then: ship_image.sh <tag>)
#   data    web02 : bootstrap-web02-data.sh, postgres, migrate (exit code 0), api + worker + orchestrator, /health/ready
#   app     web01 : bootstrap-web01.sh, redis + api, /health/ready
#   edge    lb    : compose up nginx + monitoring stack, `nginx -t`, local HTTPS probe (needs make_certs.sh)
# Prerequisites per phase: sync_config.sh for every host and push_env.sh for the hosts touched (see docs/DEPLOY_RUNBOOK.md).
# Evidence: evidence/infra/deploy_<date>/bring_up_<phases>.log, compose_ps_<host>_<phase>.txt, and on failure
# fail_<host>_<service>.log (last 100 log lines, masked).
set -euo pipefail
# shellcheck source=lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

wa_parse_flags "$@"
PHASES=()
for a in ${WA_ARGS[@]+"${WA_ARGS[@]}"}; do
  case "$a" in
    all) PHASES=(egress docker data app edge) ;;
    egress | docker | data | app | edge) PHASES+=("$a") ;;
    *) die "unknown phase '$a' (egress docker data app edge | all)" ;;
  esac
done
[[ ${#PHASES[@]} -gt 0 ]] || die "usage: $0 <egress|docker|data|app|edge|all>... [--dry-run]"
wa_init_log "bring_up_$(IFS=_; echo "${PHASES[*]}")"

R="$WA_REMOTE_ROOT/deploy/ncp"
mask_file() { wa_mask; }

# compose <host> <args...>
compose() {
  local host="$1"
  shift
  wa_ssh "$host" "cd $R/$(wa_host_dir "$host") && sudo docker compose $*"
}

save_ps() {  # save_ps <host> <phase>
  if [[ "$WA_DRY_RUN" == "1" ]]; then
    log "[dry-run] docker compose ps -> evidence/infra/deploy_${WA_DATE}/compose_ps_$1_$2.txt"
    return 0
  fi
  local alias_name out="$WA_EVIDENCE_DIR/compose_ps_$1_$2.txt"
  alias_name="$(wa_host_alias "$1")"
  # shellcheck disable=SC2086
  ssh $WA_SSH_OPTS "$alias_name" "cd $R/$(wa_host_dir "$1") && sudo docker compose ps" 2>&1 | mask_file | tee "$out"
}

fail_logs() {  # fail_logs <host> <service...>  : last 100 masked log lines, then abort
  local host="$1"
  shift
  local svc
  for svc in "$@"; do
    if [[ "$WA_DRY_RUN" == "1" ]]; then
      log "[dry-run] on failure: docker compose logs --tail 100 $svc | mask -> fail_${host}_${svc}.log"
    else
      local alias_name
      alias_name="$(wa_host_alias "$host")"
      # shellcheck disable=SC2086
      ssh $WA_SSH_OPTS "$alias_name" "cd $R/$(wa_host_dir "$host") && sudo docker compose logs --no-color --tail 100 $svc" 2>&1 \
        | mask_file > "$WA_EVIDENCE_DIR/fail_${host}_${svc}.log" || true
      log "saved last 100 log lines of $svc -> fail_${host}_${svc}.log"
    fi
  done
  die "$host: step failed (see logs above)"
}

# env_value <host> <KEY> : read one key from the remote .env (never printed by callers unless non-secret)
env_value() { wa_ssh "$1" "sed -nE 's/^$2=(.*)\$/\\1/p' $R/$(wa_host_dir "$1")/.env | tail -1"; }

require_remote_file() {  # require_remote_file <host> <path> <hint>
  if [[ "$WA_DRY_RUN" == "1" ]]; then
    log "[dry-run] require $2 on $1 ($3)"
  else
    wa_ssh "$1" "test -f $2" || die "$1: $2 missing - $3"
  fi
}

require_image() {  # require_image <host>
  if [[ "$WA_DRY_RUN" == "1" ]]; then
    log "[dry-run] require image \$WAR_ALARM_IMAGE (from the remote .env) loaded on $1 (ship_image.sh)"
    return 0
  fi
  local img
  img="$(env_value "$1" WAR_ALARM_IMAGE)"
  [[ -n "$img" ]] || img="war-alarm:latest"
  wa_ssh "$1" "sudo docker image inspect $img >/dev/null" || die "$1: image '$img' not loaded - run scripts/deploy/ship_image.sh <tag> and set WAR_ALARM_IMAGE in the host env"
  log "$1: image $img present"
}

wait_http() {  # wait_http <host> <url> [curl-extra] : poll from the VM itself (loops 40 x 5 s)
  local host="$1" url="$2" extra="${3:-}"
  wa_ssh "$host" "for i in \$(seq 1 40); do curl -fsS $extra --max-time 5 $url >/dev/null 2>&1 && { echo 'healthy: $url'; exit 0; }; sleep 5; done; echo 'NOT healthy: $url'; exit 1"
}

run_bootstrap() {  # run_bootstrap <host> <script-name> [env-assignments]
  local host="$1" script="$2" envs="${3:-}"
  wa_ssh "$host" "cd $R/$(wa_host_dir "$host") && sudo env $envs bash scripts/$script"
}

phase_egress() {
  log "=== egress: lb (Docker, bootstrap, tinyproxy)"
  require_remote_file lb "$R/lb-mon/.env" "run scripts/deploy/push_env.sh lb"
  wa_ssh_script lb "$WA_LIB_DIR/remote/install_docker.sh" HOST_KIND=lb HOST_DIR=lb-mon OPS_USER="$WA_SSH_USER" WA_REMOTE_ROOT="$WA_REMOTE_ROOT"
  wa_ssh_script lb "$WA_LIB_DIR/remote/run_lb_bootstrap.sh" WA_REMOTE_ROOT="$WA_REMOTE_ROOT" || die "lb: bootstrap-lb-mon.sh failed"
  compose lb "up -d --no-build tinyproxy" || fail_logs lb tinyproxy
  wa_ssh lb "for i in \$(seq 1 20); do curl -fsS --max-time 8 -x http://$WA_LB_PRIVATE_IP:8888 -o /dev/null https://download.docker.com/linux/ubuntu/gpg && { echo 'tinyproxy forwards allowlisted HTTPS'; exit 0; }; sleep 3; done; exit 1" \
    || fail_logs lb tinyproxy
  save_ps lb egress
}

phase_docker() {
  log "=== docker: web02, web01 (via tinyproxy)"
  local h d
  for h in web02 web01; do
    d="$(wa_host_dir "$h")"
    wa_ssh_script "$h" "$WA_LIB_DIR/remote/install_docker.sh" HOST_KIND=web HOST_DIR="$d" OPS_USER="$WA_SSH_USER" WA_REMOTE_ROOT="$WA_REMOTE_ROOT"
  done
  log "next: scripts/deploy/ship_image.sh <git-tag>   (loads the amd64 image on web01 and web02)"
}

phase_data() {
  log "=== data: web02 (postgres, migrate, api, worker, orchestrator)"
  require_remote_file web02 "$R/web02-data/.env" "run scripts/deploy/push_env.sh web02"
  require_image web02
  run_bootstrap web02 bootstrap-web02-data.sh || die "web02: bootstrap-web02-data.sh failed"
  compose web02 "up -d --no-build db" || fail_logs web02 db
  wa_ssh web02 "for i in \$(seq 1 30); do [ \"\$(cd $R/web02-data && sudo docker compose ps --format '{{.Health}}' db)\" = healthy ] && { echo 'db healthy'; exit 0; }; sleep 5; done; exit 1" || fail_logs web02 db
  # `run` returns the exit code of alembic; anything but 0 stops the rollout before any app container starts.
  compose web02 "run --rm --no-deps migrate" || fail_logs web02 migrate
  log "web02: migrate exited 0"
  compose web02 "up -d --no-build api worker orchestrator node_exporter" || fail_logs web02 api worker orchestrator
  wait_http web02 "http://$WA_WEB02_IP:8000/health/ready" || fail_logs web02 api
  save_ps web02 data
}

phase_app() {
  log "=== app: web01 (redis, api)"
  require_remote_file web01 "$R/web01/.env" "run scripts/deploy/push_env.sh web01"
  require_image web01
  run_bootstrap web01 bootstrap-web01.sh || die "web01: bootstrap-web01.sh failed"
  compose web01 "up -d --no-build redis api node_exporter" || fail_logs web01 redis api
  wait_http web01 "http://$WA_WEB01_IP:8000/health/ready" || fail_logs web01 api
  save_ps web01 app
}

phase_edge() {
  log "=== edge: lb (nginx + monitoring)"
  require_remote_file lb "/etc/waralarm/certs/fullchain.pem" "run scripts/deploy/make_certs.sh"
  require_remote_file lb "/etc/waralarm/certs/admin_allow.conf" "created by bootstrap-lb-mon.sh (bring_up.sh egress)"
  compose lb "up -d --no-build" || fail_logs lb nginx prometheus alertmanager grafana
  wa_ssh lb "sudo docker exec waralarm_lb_nginx nginx -t" || fail_logs lb nginx
  wait_http lb "https://127.0.0.1/health/live" "-k" || fail_logs lb nginx
  save_ps lb edge
}

for p in "${PHASES[@]}"; do
  "phase_$p"
done
log "[OK] phases done: ${PHASES[*]}"

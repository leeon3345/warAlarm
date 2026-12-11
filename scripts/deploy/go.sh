#!/usr/bin/env bash
# One-command wrapper for the deploy day (T27): one command per phase instead of ~30 hand-typed ones.
#
#   scripts/deploy/go.sh <stage> [--dry-run] [--from <sub-step>] [--list]
#
#   preflight   tools, ncp.env key count, env files (push_env --check-only x3), HEAD == release tag and clean tree,
#               this PC's public IP vs admin_ssh_cidr / ADMIN_SSH_CIDR / LOADTEST_CIDR (OK / mismatch only), terraform backend
#   infra       init -> plan -> (yes) apply -> (yes) destroy -> plan -> apply   (reproducibility proof, both timed)
#   app         root passwords, ssh config, harden, sync, env, certs, egress, backup-SFTP UID, image, bring-up, smoke
#   measure     bench -> backup -> drill -> ratelimit (RUNBOOK 4-7 order);  `measure <item>` runs one of them
#   s1          scenario S1 (web01 down under load): smoke, fail-over evidence, nginx/Prometheus data, timeline
#   s4          scenario S4 (dummy secret + egress): gitleaks on a throw-away clone, proxy deny proof, timeline
#   collect     masking check of the evidence that is about to be committed (fails on any hit)
#   down        terraform destroy (terraform's own confirmation stays) + console checklist
#
# Common behaviour
#   * Every stage prints the clip to record ("지금 녹화 시작: NN_이름", numbers = RUNBOOK clips [n/8]).
#   * All output goes through the masking log of lib.sh: evidence/infra/deploy_<date>/go_<stage>.log. Start and end of every
#     sub-step (UTC and KST) and the seconds it took are appended to evidence/infra/deploy_<date>/timing.tsv.
#   * A failing sub-step stops the run and prints its name, the matching row title of docs/DEPLOY_RUNBOOK.md section 5 and
#     the command to continue:  go.sh <stage> --from <sub-step>.  Finished sub-steps are listed in .go_state (same folder).
#     `preflight` is the exception: it runs every check and reports all failures at once.
#   * --dry-run: child scripts get --dry-run, nothing touches NCP or ssh, nothing is written to evidence/.
#   * A run that crosses midnight must pin the folder:  WA_DATE=<yyyymmdd> scripts/deploy/go.sh <stage> ...
#   * Release tag of this deployment: WA_RELEASE_TAG (default below).
set -euo pipefail
# shellcheck source=lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

HERE="$WA_LIB_DIR"
WA_RELEASE_TAG="${WA_RELEASE_TAG:-release-2026-12-rc4}"
TF_DIR="$WA_REPO/terraform"
EVIDENCE_ROOT="${WA_EVIDENCE_ROOT:-$WA_REPO/evidence}"
STATE_FILE="$WA_EVIDENCE_DIR/.go_state"
TIMING_FILE="$WA_EVIDENCE_DIR/timing.tsv"
ENV_DIR="${WA_ENV_DIR:-$WA_HOME/env}"
OPS_KEY="${WA_OPS_KEY:-$HOME/.ssh/waralarm_ops_ed25519}"
IMAGE_NAME="war-alarm"
NCP_REQUIRED_KEYS="NCP_ACCESS_KEY NCP_SECRET_KEY TF_VAR_ncloud_access_key TF_VAR_ncloud_secret_key AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_ENDPOINT_URL_S3 AWS_REQUEST_CHECKSUM_CALCULATION AWS_RESPONSE_CHECKSUM_VALIDATION"

# ----------------------------------------------------------------------------------------------------------------------
# Row titles of docs/DEPLOY_RUNBOOK.md section 5 (first column), as `N) echo '<title>'` lines of rb_title.
# tests/test_t27_one_command_deploy.py checks that every title still occurs in the runbook, so a renamed row cannot
# silently orphan the hint.

# shellcheck disable=SC2016 # the backticks are literal Markdown, as in the runbook
rb_title() {
  case "$1" in
    1) echo '`get_root_password.sh`가 `NCP API error ... returnCode=24001`(인증키 오류)' ;;
    2) echo '같은 API가 `HTTP 401/403`, 서명 오류' ;;
    3) echo '`harden_ssh.sh` 1/4에서 `Permission denied`' ;;
    4) echo '`harden_ssh.sh web01`이 jump 단계에서 실패' ;;
    5) echo '`ssh wa-lb`가 `Host key verification failed`' ;;
    6) echo '`bring_up.sh docker`가 `cannot reach download.docker.com through tinyproxy`' ;;
    7) echo 'tinyproxy가 막음(403/Filtered)' ;;
    8) echo '`docker pull`이 사설 VM에서 실패' ;;
    9) echo '`ship_image.sh`가 `HEAD is not tag`' ;;
    10) echo '`exec format error`로 컨테이너가 죽음' ;;
    11) echo '`push_env.sh`가 MISSING / PLACEHOLDER 출력' ;;
    12) echo 'migrate 실패(`migrate`가 0이 아님)' ;;
    13) echo 'api가 `/health/ready` 503' ;;
    14) echo 'web01 api가 DB에 못 붙음' ;;
    15) echo 'nginx 기동 실패 / `bring_up.sh edge`가 `admin_allow.conf` 없음을 보고' ;;
    16) echo 'nginx가 인증서 오류' ;;
    17) echo '지도 타일 403(OSM 정책 안내 이미지)' ;;
    18) echo 'k6가 429를 받음' ;;
    19) echo '`smoke_ncp.sh`의 잠금 증빙이 401/403이 아님' ;;
    20) echo '`setup_backup_sftp.sh`가 `lb sshd drop-in has no AuthorizedKeysFile`' ;;
    21) echo '`setup_backup_sftp.sh`의 `UID mismatch` 또는 `.env has no ..._EXPECTED_UID`' ;;
    22) echo '5단계 sftp가 `Permission denied (publickey)`' ;;
    23) echo '`measure.sh drill`이 `FATAL: ... system identifier ... not configured`' ;;
    24) echo '`measure.sh drill`이 `Catalog privilege audit failed`' ;;
    25) echo '`measure.sh ratelimit` 끝에 `RESTORE FAILED` 큰 경고' ;;
  esac
}

# rb_rows <stage.substep>: numbers of the section-5 rows that usually explain a failure there
rb_rows() {
  case "$1" in
    preflight.env_files) echo "11" ;;
    preflight.git) echo "9" ;;
    app.rootpw) echo "1 2" ;;
    app.ssh_config | app.ssh_check) echo "5" ;;
    app.harden) echo "3 4" ;;
    app.env_lb | app.env_web) echo "11" ;;
    app.certs) echo "16" ;;
    app.egress) echo "6 7" ;;
    app.uid) echo "21" ;;
    app.sftp) echo "20 21 22" ;;
    app.docker) echo "6 8 7" ;;
    app.image) echo "9 10" ;;
    app.up) echo "12 13 14 15 16" ;;
    app.smoke) echo "17 19" ;;
    app.post) echo "13" ;;
    measure.bench) echo "18" ;;
    measure.drill) echo "23 24" ;;
    measure.ratelimit) echo "25" ;;
    s1.pre_smoke | s1.post_smoke) echo "17 19" ;;
    s1.failover) echo "18" ;;
    *) echo "" ;;
  esac
}

stage_steps() {
  case "$1" in
    preflight) echo "tools ncp_env env_files git ip backend" ;;
    infra) echo "init plan confirm_apply apply repro_ask repro_destroy repro_plan repro_apply" ;;
    app) echo "rootpw ssh_config harden ssh_check sync env_lb certs egress uid env_web sftp docker image up smoke post" ;;
    measure) if [[ -n "${MEASURE_ITEM:-}" ]]; then echo "$MEASURE_ITEM"; else echo "bench backup drill ratelimit"; fi ;;
    s1) echo "pre_smoke failover upstream_log prom timeline post_smoke" ;;
    s4) echo "gitleaks egress timeline" ;;
    collect) echo "scan" ;;
    down) echo "destroy checklist" ;;
    *) echo "" ;;
  esac
}

usage() {
  cat <<'EOF'
usage: scripts/deploy/go.sh <stage> [--dry-run] [--from <sub-step>] [--list] [--fresh]

  preflight | infra | app | measure [bench|backup|drill|ratelimit] | s1 | s4 | collect | down

  --dry-run        print what would run (child scripts get --dry-run; no NCP, no ssh, nothing written to evidence/)
  --from <step>    continue a stopped stage at that sub-step (earlier sub-steps are not run again)
  --list           print the sub-steps of the stage
  --fresh          s1 only: inject the failure again even if today's bench already produced failover evidence
EOF
}

# ----------------------------------------------------------------------------------------------------------------------
# argument parsing
STAGE="${1:-}"
case "$STAGE" in -h | --help | "") usage; [[ -n "$STAGE" ]] && exit 0; exit 2 ;; esac
shift
FROM=""
LIST=0
FRESH=0
MEASURE_ITEM=""
POS=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) WA_DRY_RUN=1 ;;
    --list) LIST=1 ;;
    --fresh) FRESH=1 ;;
    --from)
      [[ $# -ge 2 ]] || die "--from needs a sub-step name"
      FROM="$2"
      shift
      ;;
    --from=*) FROM="${1#--from=}" ;;
    -h | --help) usage; exit 0 ;;
    -*) die "unknown flag: $1 (see --help)" ;;
    *) POS+=("$1") ;;
  esac
  shift
done
case "$STAGE" in preflight | infra | app | measure | s1 | s4 | collect | down) ;; *) usage; die "unknown stage '$STAGE'" ;; esac
if [[ "$STAGE" == "measure" ]]; then
  if [[ ${#POS[@]} -gt 0 ]]; then
    case "${POS[0]}" in bench | backup | drill | ratelimit) MEASURE_ITEM="${POS[0]}" ;; *) die "measure item must be bench|backup|drill|ratelimit (got '${POS[0]}')" ;; esac
    [[ ${#POS[@]} -le 1 ]] || die "measure takes at most one item"
  fi
elif [[ ${#POS[@]} -gt 0 ]]; then
  die "unexpected argument '${POS[0]}' for stage $STAGE"
fi
export WA_DRY_RUN
DRY=()
[[ "$WA_DRY_RUN" == "1" ]] && DRY=(--dry-run)

if [[ "$LIST" == "1" ]]; then
  stage_steps "$STAGE" | tr ' ' '\n'
  exit 0
fi

# ----------------------------------------------------------------------------------------------------------------------
# state, timing, banners
is_real() { [[ "$WA_DRY_RUN" != "1" ]]; }

epoch_fmt() {  # epoch_fmt <epoch> <UTC|Asia/Seoul>  (BSD and GNU date)
  local e="$1" tz="$2" out
  if date -r 0 +%s > /dev/null 2>&1; then out="$(TZ="$tz" date -r "$e" '+%Y-%m-%dT%H:%M:%S')"; else out="$(TZ="$tz" date -d "@$e" '+%Y-%m-%dT%H:%M:%S')"; fi
  if [[ "$tz" == "UTC" ]]; then printf '%sZ' "$out"; else printf '%s+09:00' "$out"; fi
}

state_mark() { is_real || return 0; mkdir -p "$WA_EVIDENCE_DIR"; printf '%s\t%s\n' "$1" "$(epoch_fmt "$(date +%s)" UTC)" >> "$STATE_FILE"; }
state_has() { [[ -f "$STATE_FILE" ]] && grep -q "^$1	" "$STATE_FILE"; }
state_clear() {  # state_clear <stage>: forget the sub-steps of a stage that starts from the top
  is_real || return 0
  [[ -f "$STATE_FILE" ]] || return 0
  grep -v "^$1\." "$STATE_FILE" > "$STATE_FILE.tmp" || true
  mv "$STATE_FILE.tmp" "$STATE_FILE"
}

timing_row() {  # timing_row <stage> <sub> <t0> <t1> <rc>
  is_real || return 0
  mkdir -p "$WA_EVIDENCE_DIR"
  [[ -f "$TIMING_FILE" ]] || printf 'stage\tsubstep\tstart_utc\tstart_kst\tend_utc\tend_kst\tseconds\tstatus\n' > "$TIMING_FILE"
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$1" "$2" "$(epoch_fmt "$3" UTC)" "$(epoch_fmt "$3" Asia/Seoul)" \
    "$(epoch_fmt "$4" UTC)" "$(epoch_fmt "$4" Asia/Seoul)" "$(($4 - $3))" "$([[ "$5" == "0" ]] && echo OK || echo "FAIL($5)")" >> "$TIMING_FILE"
}
timing_seconds() {  # timing_seconds <stage> <sub>: seconds of the latest successful run, empty if none
  [[ -f "$TIMING_FILE" ]] || return 0
  awk -F'\t' -v s="$1" -v b="$2" '$1==s && $2==b && $8=="OK" {v=$7} END {if (v != "") print v}' "$TIMING_FILE"
}

LAST_CLIP=""
clip_banner() {  # clip_banner <stage> <sub>: the clip that starts here (numbers = RUNBOOK clips [n/8]); printed once per clip
  local clip="" num=""
  case "$1.$2" in
    infra.*) clip="02_인프라"; num=2 ;;
    app.smoke) clip="01_서비스소개"; num=1 ;;
    measure.bench) clip="04_성능"; num=4 ;;
    measure.backup | measure.drill) clip="07_백업복구"; num=7 ;;
    measure.ratelimit) clip="03_보안"; num=3 ;;
    s1.*) clip="05_S1"; num=5 ;;
    s4.*) clip="06_S4"; num=6 ;;
    down.*) clip="08_정리"; num=8 ;;
  esac
  [[ -n "$clip" && "$clip" != "$LAST_CLIP" ]] || return 0
  LAST_CLIP="$clip"
  printf '\n################################################################\n'
  printf '##\n##   🎥 지금 녹화 시작: %s      (런북 🎥 [%s/8])\n##\n' "$clip" "$num"
  printf '################################################################\n\n'
}

# ----------------------------------------------------------------------------------------------------------------------
# helpers shared by the sub-steps
tty_ok() { ( : > /dev/tty ) 2> /dev/null; }

# ask_yes <question>: only the exact answer "yes" continues. The prompt goes to the terminal, not through the masking pipe
# (a prompt without a newline would sit in the pipe buffer).
ask_yes() {
  if ! is_real; then log "[dry-run] would ask: $1  -> yes"; return 0; fi
  local ans=""
  if tty_ok; then
    printf '\n❓ %s\n   계속하려면 yes 를 입력: ' "$1" > /dev/tty
    read -r ans < /dev/tty || true
  else
    printf '\n❓ %s\n   계속하려면 yes 를 입력: ' "$1"
    read -r ans || true
  fi
  log "answer to \"$1\": ${ans:-<empty>}"
  [[ "$ans" == "yes" ]]
}

# run_interactive <cmd...>: command with its own confirmation prompt (terraform destroy). Output is shown on the terminal
# at once, and a masked copy goes to the log.
run_interactive() {
  if ! is_real; then printf '[dry-run] %s\n' "$*"; return 0; fi
  printf '+ %s\n' "$*"
  local rc=0
  if tty_ok; then
    set +e
    "$@" 2>&1 | tee /dev/tty | wa_mask >> "${WA_LOG_FILE:-/dev/null}"
    rc=${PIPESTATUS[0]}
    set -e
  else
    "$@" || rc=$?
  fi
  return "$rc"
}

tf() { (cd "$TF_DIR" && wa_run terraform "$@"); }
tf_out() {  # tf_out <name> [dry-run placeholder]
  if is_real; then wa_tf_output "$1"; else printf '%s' "${2:-<$1>}"; fi
}

stage_prepare() {
  case "$STAGE" in
    infra | app | measure | s1 | down)
      if is_real; then wa_source_ncp_env; else log "[dry-run] would read ~/.waralarm/ncp.env"; fi
      ;;
  esac
}

# resolve_smoke_base: SMOKE_BASE=https://<lb ip> (never printed) and SMOKE_INSECURE=(--insecure) for a self-signed certificate
SMOKE_BASE=""
SMOKE_INSECURE=()
resolve_smoke_base() {
  SMOKE_INSECURE=()
  if ! is_real; then
    SMOKE_BASE="https://<lb-public-ip>"
    log "[dry-run] SMOKE_BASE from 'terraform output lb_mon_public_ip'; --insecure is decided at run time (self-signed -> yes)"
    return 0
  fi
  local ip
  ip="$(wa_tf_output lb_mon_public_ip)" || die "terraform output lb_mon_public_ip failed (infra stage done?)"
  SMOKE_BASE="https://$ip"
  if ! curl -fsS --max-time 10 -o /dev/null "$SMOKE_BASE/health/live" 2> /dev/null; then
    curl -fsSk --max-time 10 -o /dev/null "$SMOKE_BASE/health/live" 2> /dev/null || die "the lb does not answer https://<lb>/health/live (bring_up.sh edge done?)"
    SMOKE_INSECURE=(--insecure)
    log "TLS certificate is self-signed: --insecure"
  fi
}

pc_public_ip() {
  if [[ -n "${K6_PC_IP:-}" ]]; then printf '%s' "$K6_PC_IP"; return 0; fi
  curl -fsS --max-time 8 https://checkip.amazonaws.com | tr -d '[:space:]'
}

# cidr_covers <ip> <cidr>: 0 inside, 1 outside, 2 malformed
cidr_covers() {
  IPADDR="$1" CIDR="$2" python3 -I -c '
import ipaddress, os, sys
try:
    ok = ipaddress.ip_address(os.environ["IPADDR"]) in ipaddress.ip_network(os.environ["CIDR"], strict=False)
except ValueError:
    sys.exit(2)
sys.exit(0 if ok else 1)'
}

# set_env_key <file> <KEY> <value>: replace (or append) the active KEY= line only; the value is never printed. Mode 600.
set_env_key() {
  local file="$1" key="$2" value="$3" tmp
  tmp="$(mktemp "$file.XXXXXX")"
  K="$key" V="$value" awk '
    BEGIN { k = ENVIRON["K"]; v = ENVIRON["V"]; done = 0 }
    $0 ~ ("^[ \t]*" k "=") { if (!done) { print k "=" v; done = 1 } ; next }
    { print }
    END { if (!done) print k "=" v }' "$file" > "$tmp"
  chmod 600 "$tmp"
  mv "$tmp" "$file"
}

# ======================================================================================================================
# preflight
step_preflight_tools() {
  local c missing=""
  for c in terraform docker openssl python3 curl ssh scp tar git k6; do
    command -v "$c" > /dev/null 2>&1 || missing="$missing $c"
  done
  if [[ -n "$missing" ]]; then
    if is_real; then die "missing tools:$missing"; else log "(dry-run) missing tools:$missing"; fi
  else
    log "tools: terraform docker openssl python3 curl ssh scp tar git k6 present"
  fi
  if is_real; then
    docker info > /dev/null 2>&1 || die "the docker daemon is not running"
    docker buildx version > /dev/null 2>&1 || die "docker buildx is missing (needed for the amd64 build)"
    log "docker daemon and buildx: OK"
  else
    log "[dry-run] would check: docker info, docker buildx version"
  fi
}

step_preflight_ncp_env() {
  local f="$WA_HOME/ncp.env"
  if [[ ! -f "$f" ]]; then
    # shellcheck disable=SC2088 # literal "~" is only a display label
    if is_real; then die "~/.waralarm/ncp.env not found (RUNBOOK 3.1)"; fi
    log "[dry-run] ~/.waralarm/ncp.env not found - would count its keys (names only, values are never read out)"
    return 0
  fi
  local present missing="" k n
  present="$(sed -nE 's/^[[:space:]]*(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*)=.*/\2/p' "$f" | sort -u)"
  n="$(printf '%s\n' "$present" | grep -c . || true)"
  for k in $NCP_REQUIRED_KEYS; do
    printf '%s\n' "$present" | grep -qx "$k" || missing="$missing $k"
  done
  log "ncp.env: $n keys"
  [[ -z "$missing" ]] || die "ncp.env lacks required keys (names only):$missing"
  log "ncp.env: all $(echo "$NCP_REQUIRED_KEYS" | wc -w | tr -d ' ') required keys present"
}

env_check_host() {  # env_check_host <host>
  local h="$1" out rc=0 keys
  out="$("$HERE/push_env.sh" "$h" --check-only ${DRY[@]+"${DRY[@]}"} 2>&1)" || rc=$?
  printf '%s\n' "$out"
  [[ "$rc" == "0" ]] && return 0
  if [[ "$h" == "web02" ]]; then
    # the UID of waralarm-backup is only known after the lb bootstrap: the app stage fills it in
    keys="$(printf '%s\n' "$out" | sed -nE 's/^    - (.*)$/\1/p' | sort -u | tr '\n' ' ')"
    if [[ "$keys" == "WAR_ALARM_BACKUP_SFTP_EXPECTED_UID " ]]; then
      log "web02: only WAR_ALARM_BACKUP_SFTP_EXPECTED_UID is open - allowed here, the app stage writes it after the lb bootstrap"
      return 0
    fi
  fi
  return 1
}

step_preflight_env_files() {
  local h bad=0 img f
  for h in lb web01 web02; do
    log "== push_env.sh $h --check-only"
    env_check_host "$h" || bad=1
  done
  [[ "$bad" == "0" ]] || die "env file check failed (key names listed above)"
  if is_real; then
    for h in web01 web02; do
      f="$ENV_DIR/$h.env"
      [[ -f "$f" ]] || continue
      img="$(sed -nE 's/^WAR_ALARM_IMAGE=(.*)$/\1/p' "$f" | tail -1 | tr -d "\"' 	")"
      if [[ "$img" == "$IMAGE_NAME:$WA_RELEASE_TAG" || "$img" == "$IMAGE_NAME:latest" ]]; then
        log "$h: WAR_ALARM_IMAGE points at the release image: OK"
      else
        die "$h.env: WAR_ALARM_IMAGE is neither $IMAGE_NAME:$WA_RELEASE_TAG nor $IMAGE_NAME:latest (value not printed) - the VM would run another image"
      fi
    done
  else
    log "[dry-run] would check WAR_ALARM_IMAGE in web01.env/web02.env == $IMAGE_NAME:$WA_RELEASE_TAG (or :latest)"
  fi
}

step_preflight_git() {
  if ! is_real; then
    log "[dry-run] would require: HEAD == tag $WA_RELEASE_TAG, and a clean work tree (untracked files under evidence/ allowed)"
    return 0
  fi
  local head_tag dirty
  head_tag="$(git -C "$WA_REPO" describe --exact-match --tags HEAD 2> /dev/null || true)"
  [[ "$head_tag" == "$WA_RELEASE_TAG" ]] || die "HEAD is not tag '$WA_RELEASE_TAG' (git checkout $WA_RELEASE_TAG first; HEAD tag: ${head_tag:-none})"
  dirty="$(wa_dirty_paths)"
  [[ -z "$dirty" ]] || die "work tree is not clean (untracked files under evidence/ are allowed): $(printf '%s' "$dirty" | head -5 | tr '\n' ' ')"
  log "HEAD == $WA_RELEASE_TAG ($(git -C "$WA_REPO" rev-parse --short=12 HEAD)), work tree clean - compare the hash with docs/REPORT.md section 3"
}

step_preflight_ip() {
  if ! is_real; then
    log "[dry-run] would compare this PC's public IP with terraform.tfvars admin_ssh_cidr and lb.env ADMIN_SSH_CIDR / LOADTEST_CIDR (prints OK/mismatch only)"
    return 0
  fi
  local pc tfvars="$TF_DIR/terraform.tfvars" cidr bad=0
  pc="$(pc_public_ip)" || die "could not determine this PC's public IP (set K6_PC_IP=<ip> to skip the lookup)"
  [[ -f "$tfvars" ]] || die "terraform/terraform.tfvars not found"
  cidr="$(sed -nE 's/^[[:space:]]*admin_ssh_cidr[[:space:]]*=[[:space:]]*"([^"]*)".*/\1/p' "$tfvars" | head -1)"
  check_cidr "terraform.tfvars admin_ssh_cidr" "$pc" "$cidr" || bad=1
  [[ -f "$ENV_DIR/lb.env" ]] || die "$ENV_DIR/lb.env not found"
  # ADMIN_SSH_CIDR in lb.env is what bootstrap-lb-mon.sh writes into UFW (port 22) and admin_allow.conf.
  # S1 postmortem (2026-12-06): it was left at the .env.example value and locked the operator out of SSH.
  cidr="$(sed -E 's/#.*//' "$ENV_DIR/lb.env" | sed -nE 's/^[[:space:]]*ADMIN_SSH_CIDR=(.*)$/\1/p' | tail -1 | tr -d "\"' 	")"
  check_cidr "lb.env ADMIN_SSH_CIDR" "$pc" "$cidr" || bad=1
  cidr="$(sed -E 's/#.*//' "$ENV_DIR/lb.env" | sed -nE 's/^[[:space:]]*LOADTEST_CIDR=(.*)$/\1/p' | tail -1 | tr -d "\"' 	")"
  check_cidr "lb.env LOADTEST_CIDR" "$pc" "$cidr" || bad=1
  [[ "$bad" == "0" ]] || die "this PC's public IP does not match - fix the entry above and apply it (terraform.tfvars -> infra, lb.env -> push_env.sh lb)"
}
check_cidr() {  # check_cidr <label> <ip> <cidr>  (values are never printed)
  local rc=0
  if [[ -z "$3" ]]; then log "$1: not set -> MISMATCH"; return 1; fi
  cidr_covers "$2" "$3" || rc=$?
  case "$rc" in
    0) log "$1: this PC is covered -> OK" ;;
    2) log "$1: not a valid CIDR -> MISMATCH"; return 1 ;;
    *) log "$1: this PC is NOT covered -> MISMATCH"; return 1 ;;
  esac
}

step_preflight_backend() {
  if ! is_real; then
    log "[dry-run] would check that terraform/backend.hcl and terraform.tfvars exist and whether 'terraform init' was done (existence only)"
    return 0
  fi
  [[ -f "$TF_DIR/terraform.tfvars" ]] || die "terraform/terraform.tfvars is missing"
  [[ -f "$TF_DIR/backend.hcl" ]] || die "terraform/backend.hcl is missing"
  if [[ -f "$TF_DIR/.terraform/terraform.tfstate" ]]; then
    log "terraform backend: initialised"
  else
    log "terraform backend: not initialised yet - the infra stage runs init"
  fi
}

# ======================================================================================================================
# infra
PLAN_SUMMARY="$WA_EVIDENCE_DIR/infra_plan_summary.txt"
do_plan() {
  if ! is_real; then
    tf plan -input=false -no-color -var-file=terraform.tfvars -out=waralarm.tfplan
    log "[dry-run] would print: number of resources to add (RUNBOOK expects 25) and public IPs (expects 1)"
    return 0
  fi
  local tmp add chg del pub
  tmp="$(mktemp)"
  tf plan -input=false -no-color -var-file=terraform.tfvars -out=waralarm.tfplan 2>&1 | tee "$tmp"
  add="$(sed -nE 's/^Plan: ([0-9]+) to add, ([0-9]+) to change, ([0-9]+) to destroy.*/\1/p' "$tmp" | tail -1)"
  chg="$(sed -nE 's/^Plan: ([0-9]+) to add, ([0-9]+) to change, ([0-9]+) to destroy.*/\2/p' "$tmp" | tail -1)"
  del="$(sed -nE 's/^Plan: ([0-9]+) to add, ([0-9]+) to change, ([0-9]+) to destroy.*/\3/p' "$tmp" | tail -1)"
  pub="$(grep -c 'ncloud_public_ip.* will be created' "$tmp" || true)"
  rm -f "$tmp"
  [[ -n "$add" ]] || die "no 'Plan: N to add' line in the terraform output (nothing to create, or the plan failed)"
  mkdir -p "$WA_EVIDENCE_DIR"
  printf 'add=%s change=%s destroy=%s public_ip=%s\n' "$add" "$chg" "$del" "$pub" > "$PLAN_SUMMARY"
  printf '\n========== PLAN 요약 ==========\n  추가 %s개 (런북 기대 25) / 변경 %s / 삭제 %s / 공인 IP 생성 %s개 (기대 1)\n================================\n' "$add" "$chg" "$del" "$pub"
  [[ "$add" == "25" && "$pub" == "1" ]] || log "WARNING: the counts differ from the RUNBOOK expectation (25 resources, 1 public IP) - read the plan above before you answer yes"
  [[ "$del" == "0" ]] || log "WARNING: the plan destroys $del resource(s) - a fresh deployment should destroy none"
}
do_apply() { tf apply -input=false -no-color waralarm.tfplan; }

step_infra_init() { tf init -input=false -no-color -backend-config=backend.hcl; }
step_infra_plan() { do_plan; }
step_infra_confirm_apply() {
  local summary="(dry-run)"
  is_real && [[ -f "$PLAN_SUMMARY" ]] && summary="$(cat "$PLAN_SUMMARY")"
  ask_yes "terraform apply 를 실행할까요?  plan 요약: $summary" || die "apply cancelled (the answer was not yes)"
}
step_infra_apply() { do_apply; }
step_infra_repro_ask() {
  if ask_yes "재현성 증빙: terraform destroy -> plan -> apply 를 실행할까요? (VM 3대가 지워졌다가 다시 만들어집니다)"; then
    return 0
  fi
  state_mark "infra.repro_skipped"
  log "reproducibility proof skipped by the operator (REPORT 3.2 stays [실측 대기])"
}
repro_skipped() { is_real && state_has "infra.repro_skipped"; }
step_infra_repro_destroy() {
  if repro_skipped; then log "skipped (repro_ask answered no)"; return 0; fi
  log "terraform asks for its own confirmation next - answer yes there (the timer includes that wait)"
  (cd "$TF_DIR" && run_interactive terraform destroy -no-color -var-file=terraform.tfvars)
}
step_infra_repro_plan() { if repro_skipped; then log "skipped"; return 0; fi; do_plan; }
step_infra_repro_apply() { if repro_skipped; then log "skipped"; return 0; fi; do_apply; }

# ======================================================================================================================
# app
step_app_rootpw() {
  local pair label out no
  for pair in lb:lb_mon_instance_no web01:web01_instance_no web02:web02_data_instance_no; do
    label="${pair%%:*}"
    out="${pair#*:}"
    no="$(tf_out "$out" 0000000)"
    [[ "$no" =~ ^[0-9]+$ ]] || die "terraform output $out is not an instance number (infra stage done?)"
    "$HERE/get_root_password.sh" "$no" "$label" ${DRY[@]+"${DRY[@]}"}
  done
}
step_app_ssh_config() { "$HERE/ssh_config.sh" --add-include ${DRY[@]+"${DRY[@]}"}; }
step_app_harden() {
  local h
  for h in lb web01 web02; do "$HERE/harden_ssh.sh" "$h" ${DRY[@]+"${DRY[@]}"}; done
}
step_app_ssh_check() {
  local pair host want got
  for pair in lb:vm-lb-mon web01:vm-web01 web02:vm-web02-data; do
    host="${pair%%:*}"
    want="${pair#*:}"
    if ! is_real; then wa_ssh "$host" hostname; continue; fi
    printf '+ ssh %s hostname\n' "$(wa_host_alias "$host")"
    # shellcheck disable=SC2086
    got="$(ssh $WA_SSH_OPTS "$(wa_host_alias "$host")" hostname | tr -d '\r\n')"
    [[ "$got" == "$want" ]] || die "$host: hostname is '$got', expected '$want'"
    log "$host: hostname $got OK"
  done
}
step_app_sync() {
  local h
  for h in lb web01 web02; do "$HERE/sync_config.sh" "$h" ${DRY[@]+"${DRY[@]}"}; done
}
step_app_env_lb() { "$HERE/push_env.sh" lb ${DRY[@]+"${DRY[@]}"}; }
step_app_certs() { "$HERE/make_certs.sh" ${DRY[@]+"${DRY[@]}"}; }
step_app_egress() { "$HERE/bring_up.sh" egress ${DRY[@]+"${DRY[@]}"}; }
step_app_uid() {
  local f="$ENV_DIR/web02.env" uid
  if ! is_real; then
    wa_ssh lb "id -u waralarm-backup"
    log "[dry-run] would write WAR_ALARM_BACKUP_SFTP_EXPECTED_UID=<uid read from the lb> into ~/.waralarm/env/web02.env (the value is never printed)"
    return 0
  fi
  printf '+ ssh %s id -u waralarm-backup\n' "$WA_SSH_LB"
  # shellcheck disable=SC2086
  uid="$(ssh $WA_SSH_OPTS "$WA_SSH_LB" "id -u waralarm-backup" | tr -d '[:space:]')"
  [[ "$uid" =~ ^[0-9]+$ ]] || die "could not read the UID of waralarm-backup on the lb (egress phase done?)"
  [[ -f "$f" ]] || die "$f not found"
  set_env_key "$f" WAR_ALARM_BACKUP_SFTP_EXPECTED_UID "$uid"
  log "WAR_ALARM_BACKUP_SFTP_EXPECTED_UID written to web02.env (value not printed; 600)"
}
step_app_env_web() {
  "$HERE/push_env.sh" web01 ${DRY[@]+"${DRY[@]}"}
  # Dry-run only prints the uid write of the previous step, so web02.env may still lack that one key here: allow exactly it.
  if ! is_real && ! "$HERE/push_env.sh" web02 --check-only ${DRY[@]+"${DRY[@]}"} >/dev/null 2>&1; then
    env_check_host web02 || return 1
    log "[dry-run] web02.env copy not simulated: in a real run the uid step has already written WAR_ALARM_BACKUP_SFTP_EXPECTED_UID"
    return 0
  fi
  "$HERE/push_env.sh" web02 ${DRY[@]+"${DRY[@]}"}
}
step_app_sftp() { "$HERE/setup_backup_sftp.sh" ${DRY[@]+"${DRY[@]}"}; }
step_app_docker() { "$HERE/bring_up.sh" docker ${DRY[@]+"${DRY[@]}"}; }
step_app_image() { "$HERE/ship_image.sh" "$WA_RELEASE_TAG" ${DRY[@]+"${DRY[@]}"}; }
step_app_up() { "$HERE/bring_up.sh" data app edge ${DRY[@]+"${DRY[@]}"}; }
step_app_smoke() {
  resolve_smoke_base
  "$HERE/smoke_ncp.sh" "$SMOKE_BASE" ${SMOKE_INSECURE[@]+"${SMOKE_INSECURE[@]}"} ${DRY[@]+"${DRY[@]}"}
  printf '\n👀 사람이 할 일: 브라우저로 상황판(지도 타일이 실제 지도인지, KPI)과 /about 을 확인하세요. 캡처에서 공인 IP는 가립니다.\n\n'
}
step_app_post() { "$HERE/post_deploy.sh" ${DRY[@]+"${DRY[@]}"}; }

# ======================================================================================================================
# measure
step_measure_bench() { "$HERE/measure.sh" bench ${DRY[@]+"${DRY[@]}"}; }
step_measure_backup() { "$HERE/measure.sh" backup ${DRY[@]+"${DRY[@]}"}; }
step_measure_drill() { "$HERE/measure.sh" drill ${DRY[@]+"${DRY[@]}"}; }
step_measure_ratelimit() {
  log "화면에 보일 방화벽 상태 (런북 clip 3: 보안)"
  wa_ssh lb "sudo ufw status numbered"
  "$HERE/measure.sh" ratelimit ${DRY[@]+"${DRY[@]}"}
}

# ======================================================================================================================
# s1  (scenarios/S1_web01_down_under_load.md section 3 / 4 / 5)
S1_DIR="$EVIDENCE_ROOT/scenarios/s1_${WA_DATE}"
S1_SUMMARY="$S1_DIR/failover_drill_summary.json"

s1_save_smoke() {  # s1_save_smoke <before|after>
  local src="$WA_REPO/evidence/infra/smoke_${WA_DATE}.txt"
  [[ -f "$src" ]] || die "smoke output $src not found"
  mkdir -p "$S1_DIR"
  cp "$src" "$S1_DIR/smoke_$1.txt"
  log "saved ${S1_DIR#"$WA_REPO"/}/smoke_$1.txt"
}
step_s1_pre_smoke() {
  resolve_smoke_base
  "$HERE/smoke_ncp.sh" "$SMOKE_BASE" ${SMOKE_INSECURE[@]+"${SMOKE_INSECURE[@]}"} ${DRY[@]+"${DRY[@]}"}
  if is_real; then s1_save_smoke before; else log "[dry-run] smoke table -> ${S1_DIR#"$WA_REPO"/}/smoke_before.txt"; fi
}

# failover_reusable: today's bench already ran the same failover drill (run_ncp_benchmark.sh all) and wrote its summary
failover_reusable() {
  local f="$EVIDENCE_ROOT/failover_drill_summary.json"
  [[ "$FRESH" == "0" && -f "$f" ]] || return 1
  F="$f" D="$WA_DATE" python3 -I -c '
import datetime, json, os, sys
f = os.environ["F"]
try:
    d = json.load(open(f, encoding="utf-8"))
except Exception:
    sys.exit(1)
day = datetime.datetime.fromtimestamp(os.path.getmtime(f)).strftime("%Y%m%d")
ok = day == os.environ["D"] and "fault_injection" in d and "post_stop_stabilization" in d and "failure_breakdown" in d
sys.exit(0 if ok else 1)'
}

step_s1_failover() {
  if ! is_real; then
    log "[dry-run] if evidence/failover_drill_summary.json was written today by 'measure bench' -> reuse it and say so;"
    log "[dry-run] otherwise (or with --fresh): run_ncp_benchmark.sh verify-state cache_on, then run_ncp_benchmark.sh failover"
    log "[dry-run]   env: BASE_URL=https://<lb-public-ip> LB_MON_SSH=$WA_SSH_LB WEB01_SSH=$WA_SSH_WEB01 WEB02_DATA_SSH=$WA_SSH_WEB02 PROXY_JUMP=none REMOTE_REPO_DIR=$WA_REMOTE_ROOT"
    log "[dry-run] copy k6_failover_stdout.log, failover_drill_summary.json, prom_failover_* -> ${S1_DIR#"$WA_REPO"/}/"
    return 0
  fi
  mkdir -p "$S1_DIR"
  if failover_reusable; then
    log "REUSE: today's bench already ran the S1 failover drill (evidence/failover_drill_summary.json, $WA_DATE) - the failure is NOT injected again (--fresh forces a new drill)"
  else
    [[ "$FRESH" == "1" ]] && log "--fresh: injecting the failure again"
    resolve_smoke_base
    local ins=false
    [[ ${#SMOKE_INSECURE[@]} -gt 0 ]] && ins=true
    local pc conf
    pc="$(pc_public_ip)" || die "could not determine this PC's public IP (set K6_PC_IP=<ip>)"
    # shellcheck disable=SC2086
    conf="$(ssh $WA_SSH_OPTS "$WA_SSH_LB" "sudo cat /etc/waralarm/certs/rate_limit_exempt.conf")"
    IPADDR="$pc" CONF="$conf" python3 -I -c '
import ipaddress, os, re, sys
ip = ipaddress.ip_address(os.environ["IPADDR"])
for line in os.environ["CONF"].splitlines():
    m = re.match(r"^\s*([0-9a-fA-F:.]+(?:/\d{1,3})?)\s+1\s*;", line)
    if m and ip in ipaddress.ip_network(m.group(1), strict=False):
        sys.exit(0)
sys.exit(1)' || die "this PC is not rate-limit exempt on the lb, k6 would get 429"
    log "this PC is rate-limit exempt on the lb: OK"
    local bench="$WA_REPO/scripts/loadtest/run_ncp_benchmark.sh"
    BASE_URL="$SMOKE_BASE" LB_MON_SSH="$WA_SSH_LB" WEB01_SSH="$WA_SSH_WEB01" WEB02_DATA_SSH="$WA_SSH_WEB02" PROXY_JUMP=none \
      REMOTE_REPO_DIR="$WA_REMOTE_ROOT" SSH_KEY="$OPS_KEY" SSH_USER="$WA_SSH_USER" INSECURE_SKIP_TLS_VERIFY="$ins" "$bench" verify-state cache_on
    BASE_URL="$SMOKE_BASE" LB_MON_SSH="$WA_SSH_LB" WEB01_SSH="$WA_SSH_WEB01" WEB02_DATA_SSH="$WA_SSH_WEB02" PROXY_JUMP=none \
      REMOTE_REPO_DIR="$WA_REMOTE_ROOT" SSH_KEY="$OPS_KEY" SSH_USER="$WA_SSH_USER" INSECURE_SKIP_TLS_VERIFY="$ins" "$bench" failover
  fi
  [[ -f "$EVIDENCE_ROOT/failover_drill_summary.json" ]] || die "evidence/failover_drill_summary.json was not produced"
  cp "$EVIDENCE_ROOT/failover_drill_summary.json" "$S1_SUMMARY"
  if [[ -f "$EVIDENCE_ROOT/k6_failover_stdout.log" ]]; then wa_mask < "$EVIDENCE_ROOT/k6_failover_stdout.log" > "$S1_DIR/k6_failover_output.txt"; fi
  [[ -f "$EVIDENCE_ROOT/prom_failover_poll_timeline.jsonl" ]] && cp "$EVIDENCE_ROOT/prom_failover_poll_timeline.jsonl" "$S1_DIR/"
  log "copied the failover evidence to ${S1_DIR#"$WA_REPO"/}/"
}

step_s1_upstream_log() {
  if ! is_real; then
    log "[dry-run] ssh $WA_SSH_LB 'sudo docker logs --since <fault_start - 60 s> waralarm_lb_nginx 2>&1 | grep -i upstream'  -> nginx_upstream_log.txt (masked)"
    return 0
  fi
  [[ -f "$S1_SUMMARY" ]] || die "$S1_SUMMARY is missing (run the failover sub-step first)"
  local since
  since="$(S="$S1_SUMMARY" python3 -I -c '
import json, os
d = json.load(open(os.environ["S"], encoding="utf-8"))
print(int(d["fault_injection"]["fault_start_epoch_ms"] / 1000) - 60)')"
  printf '+ ssh %s sudo docker logs --since %s waralarm_lb_nginx | grep -i upstream\n' "$WA_SSH_LB" "$since"
  # shellcheck disable=SC2086
  { ssh $WA_SSH_OPTS "$WA_SSH_LB" "sudo docker logs --since $since waralarm_lb_nginx 2>&1 | grep -i upstream || true" | wa_mask > "$S1_DIR/nginx_upstream_log.txt"; }
  if [[ ! -s "$S1_DIR/nginx_upstream_log.txt" ]]; then
    printf '(no upstream failure/retry lines since %s)\n' "$(epoch_fmt "$since" UTC)" > "$S1_DIR/nginx_upstream_log.txt"
  fi
  log "nginx_upstream_log.txt: $(wc -l < "$S1_DIR/nginx_upstream_log.txt" | tr -d ' ') line(s)"
}

step_s1_prom() {
  if ! is_real; then log "[dry-run] copy prom_failover_*.json (before/during/after snapshots, range queries) -> ${S1_DIR#"$WA_REPO"/}/"; return 0; fi
  local f n=0
  for f in "$EVIDENCE_ROOT"/prom_failover_*.json; do
    [[ -f "$f" ]] || continue
    cp "$f" "$S1_DIR/"
    n=$((n + 1))
  done
  [[ "$n" -gt 0 ]] || die "no prom_failover_*.json in evidence/ (the failover drill writes them)"
  log "copied $n Prometheus snapshot file(s)"
  printf '\n📸 사람이 할 일: Prometheus 캡처 3장 — ① up{job="waralarm-api"} ② increase(war_alarm_http_requests_total[1m]) ③ ALERTS{alertname="WarAlarmApiDown"}\n\n'
}

step_s1_timeline() {
  if ! is_real; then log "[dry-run] write ${S1_DIR#"$WA_REPO"/}/timeline.md and checklist.md from failover_drill_summary.json (UTC/KST)"; return 0; fi
  [[ -f "$S1_SUMMARY" ]] || die "$S1_SUMMARY is missing"
  S1="$S1_DIR" python3 -I - << 'PY'
import json, os
from datetime import datetime, timedelta, timezone

d = os.environ["S1"]
s = json.load(open(os.path.join(d, "failover_drill_summary.json"), encoding="utf-8"))
KST = timezone(timedelta(hours=9))

def parse(iso):
    if not iso:
        return None
    return datetime.fromisoformat(str(iso).replace("Z", "+00:00"))

def row(ts, what, src):
    if ts is None:
        return f"| (기록 없음) | | {what} | {src} |"
    return f"| {ts.astimezone(timezone.utc):%Y-%m-%d %H:%M:%S} | {ts.astimezone(KST):%Y-%m-%d %H:%M:%S} | {what} | {src} |"

fi = s["fault_injection"]
ps = s["post_stop_stabilization"]
fb = s["failure_breakdown"]
start = parse(fi["fault_start_iso"])
done = parse(fi["fault_done_iso"])
first_ok = done + timedelta(milliseconds=ps["fault_done_to_first_ok_ms"]) if ps.get("fault_done_to_first_ok_ms") is not None else None
stab = parse(ps.get("stabilized_confirmed_iso"))
alerts = s.get("prometheus", {}).get("alert_range_timeline", {})
pend = firing = resolved = None
for inst in alerts.values():
    if "pending" in inst:
        t = parse(inst["pending"]["first_seen_iso"])
        pend = t if pend is None or t < pend else pend
    if "firing" in inst:
        t = parse(inst["firing"]["first_seen_iso"])
        firing = t if firing is None or t < firing else firing
        t2 = parse(inst["firing"]["last_seen_iso"])
        resolved = t2 if resolved is None or t2 > resolved else resolved
lines = [
    "# S1 타임라인 (자동 기록)",
    "",
    "| 시각(UTC) | 시각(KST) | 사건 | 근거 파일 |",
    "| :--- | :--- | :--- | :--- |",
    row(start - timedelta(seconds=20) if start else None, "k6 시작(추정 = fault_start − FAULT_WARMUP_SEC 20 s)", "k6_failover_output.txt"),
    row(start, "`fault_start_epoch_ms`: `docker stop` 시작", "failover_drill_summary.json"),
    row(done, "`fault_done_epoch_ms`: 정지 완료", "〃"),
    row(first_ok, "첫 정상 응답 `fault_done_to_first_ok_ms`", "〃"),
    row(stab, "연속 5회 성공 `fault_done_to_stabilized_confirmed_ms`", "〃"),
    row(pend, "`WarAlarmApiDown` pending", "prom_failover_range_alerts.json"),
    row(firing, "`WarAlarmApiDown` firing", "〃"),
    row(parse(fi["recover_done_iso"]), "컨테이너 복구 완료(`docker start` 후 healthy)", "failover_drill_summary.json"),
    row(resolved, "`WarAlarmApiDown` 마지막 관측(이후 해제)", "prom_failover_range_alerts.json"),
    "",
]
open(os.path.join(d, "timeline.md"), "w", encoding="utf-8").write("\n".join(lines))

stab_ms = ps.get("fault_done_to_stabilized_confirmed_ms")
checks = [
    ("무중단 전환 (`zero_downtime_transition = true`)", bool(s.get("zero_downtime_transition")), f"fault_window_failed_requests={fb.get('fault_window_failed_requests')}"),
    ("안정화 ≤ 30 s", stab_ms is not None and stab_ms <= 30000, f"fault_done_to_stabilized_confirmed_ms={stab_ms}"),
    ("정지 완료 후 지연 프로브(> 500 ms) ≤ 3건", ps.get("post_stop_degraded_probe_count", 99) <= 3, f"post_stop_degraded_probe_count={ps.get('post_stop_degraded_probe_count')}"),
]
names = ["k6_failover_output.txt", "failover_drill_summary.json", "prom_failover_poll_timeline.jsonl", "nginx_upstream_log.txt", "smoke_before.txt", "timeline.md"]
out = ["# S1 증거 체크리스트 (자동)", "", f"장애 구간 실패 요청: {fb.get('fault_window_failed_requests')}건, 총 k6 실패: {fb.get('total_failed_requests_k6')}건 (오류율 %는 k6 요약에서 계산)", "", "## 목표"]
out += [f"- [{'x' if ok else ' '}] {name} — {val}" for name, ok, val in checks]
out += ["", "## 파일"]
out += [f"- [{'x' if os.path.exists(os.path.join(d, n)) else ' '}] `{n}`" for n in names]
out += ["- [ ] Prometheus 캡처 3장 (사람)"]
open(os.path.join(d, "checklist.md"), "w", encoding="utf-8").write("\n".join(out) + "\n")
print("timeline.md and checklist.md written")
PY
  log "wrote ${S1_DIR#"$WA_REPO"/}/timeline.md and checklist.md"
}

step_s1_post_smoke() {
  resolve_smoke_base
  "$HERE/smoke_ncp.sh" "$SMOKE_BASE" ${SMOKE_INSECURE[@]+"${SMOKE_INSECURE[@]}"} ${DRY[@]+"${DRY[@]}"}
  if is_real; then
    s1_save_smoke after
    # shellcheck disable=SC2016
    printf '%s\n' '- [x] `smoke_after.txt`' >> "$S1_DIR/checklist.md"
  else
    log "[dry-run] smoke table -> ${S1_DIR#"$WA_REPO"/}/smoke_after.txt"
  fi
}

# ======================================================================================================================
# s4  (scenarios/S4_dummy_secret_leak_and_egress.md section 3.1 / 3.2 / 3.3)
S4_DIR="$EVIDENCE_ROOT/scenarios/s4_${WA_DATE}"
GITLEAKS_IMAGE="zricethezav/gitleaks:v8.21.2"
s4_stamp() { is_real || return 0; mkdir -p "$S4_DIR"; printf '%s=%s\n' "$1" "$(date +%s)" >> "$S4_DIR/.times"; }
s4_time() { sed -nE "s/^$1=(.*)\$/\\1/p" "$S4_DIR/.times" 2> /dev/null | tail -1; }

step_s4_gitleaks() {
  if ! is_real; then
    log "[dry-run] git clone --no-hardlinks <repo> <tmp>/repo   (a plain clone, never the worktree)"
    log "[dry-run] docker run --rm -v <tmp>/repo:/repo $GITLEAKS_IMAGE detect --source /repo --redact --no-banner   (control: expect no leaks)"
    log "[dry-run] git checkout -b scenario/s4-dummy-secret; write a random dummy key (never printed) to deploy/.s4_dummy.env; git add -f; git commit"
    log "[dry-run] gitleaks detect again: expect 'leaks found: 1' and exit 1; the value stays REDACTED"
    log "[dry-run] delete the clone and the branch; evidence -> ${S4_DIR#"$WA_REPO"/}/gitleaks_detect_output.txt"
    return 0
  fi
  command -v docker > /dev/null 2>&1 || die "docker is required for gitleaks"
  mkdir -p "$S4_DIR"
  : > "$S4_DIR/.times"
  local tmp repo ctl_out ctl_rc=0 out rc=0 key
  tmp="$(mktemp -d "${TMPDIR:-/tmp}/waralarm-s4.XXXXXX")"
  # shellcheck disable=SC2064
  trap "rm -rf '$tmp'" EXIT
  repo="$tmp/repo"
  git clone -q --no-hardlinks "$WA_REPO" "$repo"
  log "control run on the clean clone (no leak expected)"
  set +e
  ctl_out="$(docker run --rm -v "$repo":/repo "$GITLEAKS_IMAGE" detect --source /repo --redact --no-banner 2>&1)"
  ctl_rc=$?
  set -e
  { printf '# gitleaks control run on a clean clone of %s (exit=%s)\n' "$(git -C "$WA_REPO" rev-parse --short=12 HEAD)" "$ctl_rc"; printf '%s\n' "$ctl_out"; } | wa_mask > "$S4_DIR/gitleaks_control_clean.txt"
  if [[ "$ctl_rc" == "0" ]]; then log "control: no leaks on the clean clone"; else log "NOTE: the control run reported findings (exit $ctl_rc) - see gitleaks_control_clean.txt"; fi

  git -C "$repo" checkout -q -b scenario/s4-dummy-secret
  key="$tmp/dummy.env"
  python3 -I -c '
import secrets, string, sys
alphabet = string.ascii_letters + string.digits + "-_"
open(sys.argv[1], "w", encoding="utf-8").write("GEMINI_API_KEY=AIza" + "".join(secrets.choice(alphabet) for _ in range(35)) + "\n")' "$key"
  cp "$key" "$repo/deploy/.s4_dummy.env"
  git -C "$repo" add -f deploy/.s4_dummy.env
  git -C "$repo" -c user.name=s4-scenario -c user.email=s4@example.invalid commit -q -m "scenario S4: dummy key (never merge)"
  s4_stamp t_commit
  log "dummy key committed on scenario/s4-dummy-secret (value not shown)"

  set +e
  out="$(docker run --rm -v "$repo":/repo "$GITLEAKS_IMAGE" detect --source /repo --redact --no-banner 2>&1)"
  rc=$?
  set -e
  s4_stamp t_detect
  if grep -qF -- "$(sed -E 's/^GEMINI_API_KEY=//' "$key")" <<< "$out"; then
    die "the gitleaks output contains the dummy value (not redacted) - output discarded"
  fi
  {
    printf '# S4 3.1: %s detect --source <clone> --redact --no-banner\n# run: %s (UTC)\n\n' "$GITLEAKS_IMAGE" "$(epoch_fmt "$(date +%s)" UTC)"
    printf '%s\n\nexit=%s\n' "$out" "$rc"
  } | wa_mask > "$S4_DIR/gitleaks_detect_output.txt"
  rm -f "$key"
  [[ "$rc" != "0" ]] || die "gitleaks did not detect the dummy key (exit 0) - evidence kept in gitleaks_detect_output.txt"
  grep -Eq 'leaks found: [1-9]' <<< "$out" || die "gitleaks exited $rc but reported no leak - see gitleaks_detect_output.txt"
  log "gitleaks detected the dummy key (exit $rc); value redacted"

  rm -rf "$tmp"
  s4_stamp t_cleanup
  log "throw-away clone and branch deleted (nothing was pushed or merged)"
}

step_s4_egress() {
  local base="sudo docker exec waralarm_web02_api curl -sS -m 10 -o /dev/null"
  if ! is_real; then
    wa_ssh web02 "$base -w 'proxy %{http_code}' -I https://example.org"
    wa_ssh web02 "$base -w 'direct %{http_code}' --noproxy '*' -I https://example.org"
    wa_ssh web02 "$base -w 'allowed %{http_code}' -I https://www.who.int"
    wa_ssh lb "sudo docker logs --since 5m waralarm_tinyproxy 2>&1 | grep -i -E 'filter|denied|example\\.org' | tail -20"
    log "[dry-run] evidence -> ${S4_DIR#"$WA_REPO"/}/egress_proxy_denied.txt and tinyproxy_filtered_log.txt; PASS = proxy 403, direct fails, allowed 2xx/3xx, a Filtered line in the proxy log"
    return 0
  fi
  mkdir -p "$S4_DIR"
  local p d a o_p o_d o_a code_p code_d code_a verdict_ok=1 plog
  # shellcheck disable=SC2086
  o_p="$(ssh $WA_SSH_OPTS "$WA_SSH_WEB02" "$base -w 'proxy %{http_code} connect=%{http_connect}\\n' -I https://example.org 2>&1" || true)"
  # shellcheck disable=SC2086
  o_d="$(ssh $WA_SSH_OPTS "$WA_SSH_WEB02" "$base -w 'direct %{http_code}\\n' --noproxy '*' -I https://example.org 2>&1" || true)"
  # shellcheck disable=SC2086
  o_a="$(ssh $WA_SSH_OPTS "$WA_SSH_WEB02" "$base -w 'allowed %{http_code}\\n' -I https://www.who.int 2>&1" || true)"
  s4_stamp t_egress
  p="$(printf '%s\n' "$o_p" | sed -nE 's/^proxy ([0-9]{3}) connect=([0-9]{3}).*/\1 \2/p' | tail -1)"
  code_p="${p%% *}"
  d="$(printf '%s\n' "$o_d" | sed -nE 's/^direct ([0-9]{3}).*/\1/p' | tail -1)"
  code_d="$d"
  a="$(printf '%s\n' "$o_a" | sed -nE 's/^allowed ([0-9]{3}).*/\1/p' | tail -1)"
  code_a="$a"
  local pass_p=FAIL pass_d=FAIL pass_a=FAIL
  { [[ "$code_p" == "403" || "${p#* }" == "403" ]] || grep -q 'response 403' <<< "$o_p"; } && pass_p=PASS
  { [[ "$code_d" == "000" || -z "$code_d" ]]; } && pass_d=PASS
  { [[ "$code_a" =~ ^[23][0-9][0-9]$ ]]; } && pass_a=PASS
  {
    printf '# S4 3.2: curl from waralarm_web02_api (proxy 10.30.1.10:8888 enforced)\n'
    printf '%s\n%s\n%s\n\n' "$o_p" "$o_d" "$o_a"
    printf 'proxy   (expect 403)               : %s\n' "$pass_p"
    printf 'direct  (expect failure/timeout)   : %s\n' "$pass_d"
    printf 'allowed (expect 2xx/3xx, control)  : %s\n' "$pass_a"
  } | wa_mask > "$S4_DIR/egress_proxy_denied.txt"
  # shellcheck disable=SC2086
  plog="$(ssh $WA_SSH_OPTS "$WA_SSH_LB" "sudo docker logs --since 5m waralarm_tinyproxy 2>&1 | grep -i -E 'filter|denied|example\\.org' | tail -20 || true")"
  s4_stamp t_log
  printf '%s\n' "$plog" | wa_mask > "$S4_DIR/tinyproxy_filtered_log.txt"
  [[ -s "$S4_DIR/tinyproxy_filtered_log.txt" ]] || printf '(no Filtered/denied line in the last 5 minutes)\n' > "$S4_DIR/tinyproxy_filtered_log.txt"
  cat "$S4_DIR/egress_proxy_denied.txt"
  [[ "$pass_p" == PASS && "$pass_d" == PASS && "$pass_a" == PASS ]] || verdict_ok=0
  grep -qiE 'filter|denied' <<< "$plog" || verdict_ok=0
  [[ "$verdict_ok" == "1" ]] || die "egress evidence incomplete: proxy=$pass_p direct=$pass_d allowed=$pass_a, proxy log has a Filtered line: $(grep -qiE 'filter|denied' <<< "$plog" && echo yes || echo no)"
  log "egress: unauthorised domain blocked by tinyproxy, direct access impossible, allow-listed domain reachable"
}

step_s4_timeline() {
  if ! is_real; then log "[dry-run] write ${S4_DIR#"$WA_REPO"/}/rotation_timeline.md (UTC/KST per step; the rotation is a rehearsal - no real key is changed)"; return 0; fi
  local now
  now="$(date +%s)"
  s4_stamp t_done
  S4="$S4_DIR" NOW="$now" python3 -I - << 'PY'
import os
from datetime import datetime, timedelta, timezone

d = os.environ["S4"]
times = {}
for line in open(os.path.join(d, ".times"), encoding="utf-8"):
    if "=" in line:
        k, v = line.strip().split("=", 1)
        times[k] = int(v)
KST = timezone(timedelta(hours=9))

def cells(key):
    t = times.get(key)
    if t is None:
        return "(기록 없음)", ""
    dt = datetime.fromtimestamp(t, tz=timezone.utc)
    return f"{dt:%Y-%m-%d %H:%M:%S}", f"{dt.astimezone(KST):%Y-%m-%d %H:%M:%S}"

rows = [
    ("t_commit", "더미 키 커밋(전용 브랜치)", "gitleaks_detect_output.txt"),
    ("t_detect", "gitleaks 탐지 = 폐기 선언(§3.3-1: 탐지된 키는 유출된 것으로 취급)", "gitleaks_detect_output.txt"),
    ("t_cleanup", "이력 정리(§3.3-2): 임시 clone·전용 브랜치 삭제, push·병합 없음", "(로컬 삭제)"),
    ("t_egress", "컨테이너 비인가 요청 → 프록시 403", "egress_proxy_denied.txt"),
    ("t_log", "차단 로그 확인", "tinyproxy_filtered_log.txt"),
    ("t_done", "로테이션(§3.3-3) 절차 완료 기록 — 더미 기준 리허설", "(이 파일)"),
]
out = ["# S4 폐기·로테이션 타임라인 (자동 기록)", "", "| 시각(UTC) | 시각(KST) | 사건 | 근거 파일 |", "| :--- | :--- | :--- | :--- |"]
for key, what, src in rows:
    u, k = cells(key)
    out.append(f"| {u} | {k} | {what} | {src} |")
out.append("")
if "t_detect" in times and "t_done" in times:
    secs = times["t_done"] - times["t_detect"]
    out.append(f"폐기·로테이션 소요(탐지 → 완료 기록): **{secs} s** (목표 ≤ 600 s: {'충족' if secs <= 600 else '초과'})")
if "t_commit" in times and "t_detect" in times:
    out.append(f"탐지 지연(커밋 → 탐지): **{times['t_detect'] - times['t_commit']} s**")
out += [
    "",
    "> 주의: 로테이션은 **더미 기준 리허설**이다. 실제 `web02.env`의 키는 바꾸지 않았고(`push_env.sh web02` + 컨테이너 재시작은 실행하지 않음), 위 시각은 절차를 문서화한 시점이다. 실제 키였다면 먼저 발급처에서 폐기해야 한다.",
    "",
]
open(os.path.join(d, "rotation_timeline.md"), "w", encoding="utf-8").write("\n".join(out))
PY
  rm -f "$S4_DIR/.times"
  log "wrote ${S4_DIR#"$WA_REPO"/}/rotation_timeline.md"
}

# ======================================================================================================================
# collect
step_collect_scan() {
  if ! is_real; then log "[dry-run] the scan is read-only (no NCP, no ssh), so it runs for real"; fi
  local rc=0
  git -C "$WA_REPO" ls-files -z -m -o --exclude-standard -- evidence \
    | REPO="$WA_REPO" python3 -I -c '
import os, re, sys

repo = os.environ["REPO"]
names = [n for n in sys.stdin.buffer.read().split(b"\0") if n]
IPV4 = re.compile(r"(?<![\d.])((?:\d{1,3}\.){3}\d{1,3})(?!\d|\.\d)")
RULES = [
    ("ncp_iam key", re.compile(r"ncp_iam_(?!\*)[A-Za-z0-9]+"), lambda m: "ncp_iam_****"),
    ("Google API key", re.compile(r"AIza[0-9A-Za-z_-]{20,}"), lambda m: "AIza****"),
    ("Discord webhook", re.compile(r"discord(?:app)?\.com/api/webhooks/(?!\*)\S+"), lambda m: "discord.com/api/webhooks/****"),
    ("private key block", re.compile(r"BEGIN [A-Z ]*PRIVATE KEY"), lambda m: "BEGIN ... PRIVATE KEY"),
    ("home path", re.compile(r"/(?:Users|home)/(?!\*)[^/\s]+/"), lambda m: "/" + m.group(0).split("/")[1] + "/****/"),
]

def public_ipv4(text):
    for m in IPV4.finditer(text):
        parts = [int(p) for p in m.group(1).split(".")]
        if any(p > 255 for p in parts):
            continue
        a, b = parts[0], parts[1]
        if a in (10, 127) or parts == [0, 0, 0, 0] or parts == [255, 255, 255, 255]:
            continue
        if (a == 172 and 16 <= b <= 31) or (a == 192 and b == 168) or (a == 169 and b == 254):
            continue
        yield f"{a}.x.x.x"

hits = 0
scanned = 0
for raw in names:
    rel = raw.decode("utf-8", "replace")
    path = os.path.join(repo, rel)
    try:
        data = open(path, "rb").read()
    except OSError:
        continue
    if b"\0" in data[:8192]:
        continue
    scanned += 1
    for lineno, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
        for token in public_ipv4(line):
            print(f"{rel}:{lineno}: public IPv4: {token}")
            hits += 1
        for kind, rx, mask in RULES:
            for m in rx.finditer(line):
                print(f"{rel}:{lineno}: {kind}: {mask(m)}")
                hits += 1
print(f"scanned {scanned} text file(s) under evidence/ (new or changed), findings: {hits}")
sys.exit(1 if hits else 0)' || rc=$?
  [[ "$rc" == "0" ]] || die "masking check failed: fix or remove the lines above (file:line + masked value), then run collect again"
  log "[OK] no public IPv4, key, webhook, private key or home path in the new evidence files"
  printf '\n👀 사람이 할 일: 결과를 확인한 뒤 git checkout main → evidence 커밋 (이미지 캡처는 사람이 직접 확인).\n\n'
}

# ======================================================================================================================
# down
step_down_destroy() {
  state_has "collect.scan" || log "WARNING: 'go.sh collect' has not passed in this evidence folder yet - the evidence is local and survives the destroy, but check it before you forget"
  log "terraform asks for its own confirmation next - answer yes there (the timer includes that wait)"
  (cd "$TF_DIR" && run_interactive terraform destroy -no-color -var-file=terraform.tfvars)
}
step_down_checklist() {
  local secs
  secs="$(timing_seconds down destroy)"
  cat << EOF

================ 종료 체크리스트 (사람) ================
  destroy 소요: ${secs:-<dry-run>} s  (timing.tsv)
  [ ] NCP 콘솔에서 확인: 서버 0대, 공인 IP 0개, 블록 스토리지 0개, 로그인 키(필요 없으면 삭제)
  [ ] 이용 요금 화면 캡처 → docs/REPORT.md §8 (clip 8 화면에는 공인 IP·계정 이메일·서브 계정 키가 나오지 않게)
  [ ] 서브 계정 키 사용 중지 또는 삭제 계획 수립
  정리 명령 (직접 실행, go.sh는 지우지 않는다):
      rm -P ~/.waralarm/root_pw/*          # macOS (Linux: shred -u)
      : > ~/.ssh/known_hosts.waralarm      # 호스트 키 초기화
  그다음: git checkout main → evidence 커밋
=========================================================

EOF
}

# ======================================================================================================================
# engine
run_substep() {
  local stage="$1" sub="$2" fn t0 t1 rc=0
  fn="step_${stage}_${sub}"
  clip_banner "$stage" "$sub"
  t0="$(date +%s)"
  log "▶ ${stage}/${sub}"
  # errexit stays OFF in this function (the caller switched it off and handles rc itself); the sub-step runs in a
  # subshell where it is switched on, so the first failing command ends the sub-step.
  set +e
  ( set -e; "$fn" )
  rc=$?
  t1="$(date +%s)"
  timing_row "$stage" "$sub" "$t0" "$t1" "$rc"
  if [[ "$rc" == "0" ]]; then
    state_mark "${stage}.${sub}"
    log "✔ ${stage}/${sub} ($((t1 - t0)) s)"
  else
    log "✘ ${stage}/${sub} (exit $rc, $((t1 - t0)) s)"
  fi
  return "$rc"
}

report_failure() {  # report_failure <stage> <sub> <rc>
  local n title shown=0
  printf '\n!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n'
  printf '!!  실패: %s / %s  (exit %s)\n' "$1" "$2" "$3"
  for n in $(rb_rows "$1.$2"); do
    title="$(rb_title "$n")"
    printf '!!  런북 §5 참조: %s\n' "$title"
    shown=1
  done
  [[ "$shown" == "1" ]] || printf '!!  런북 §5에 이 단계와 직접 맞는 행이 없습니다 (로그와 위 출력을 확인).\n'
  [[ -n "${WA_LOG_FILE:-}" ]] && printf '!!  로그: %s\n' "${WA_LOG_FILE#"$WA_REPO"/}"
  printf '!!  고친 뒤 이어서: scripts/deploy/go.sh %s%s --from %s\n' "$1" "${MEASURE_ITEM:+ $MEASURE_ITEM}" "$2"
  printf '!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n'
}

stage_summary() {
  local a b c
  case "$STAGE" in
    preflight) printf '\n✅ preflight 통과. 다음: scripts/deploy/go.sh infra\n' ;;
    infra)
      if is_real; then
        a="$(timing_seconds infra repro_destroy)"
        b="$(timing_seconds infra repro_apply)"
        c="$(timing_seconds infra apply)"
        printf '\n✅ infra 완료. REPORT §3.2 에 적을 값 (timing.tsv): 최초 apply %s s, destroy %s s(terraform 확인 대기 포함), 재apply %s s\n' "${c:--}" "${a:--}" "${b:--}"
      else
        printf '\n[dry-run] infra 끝. 실제 실행에서는 REPORT §3.2 에 적을 destroy·재apply 소요 시간을 여기에 출력합니다.\n'
      fi
      printf '다음: scripts/deploy/go.sh app\n'
      ;;
    app) printf '\n✅ app 완료. 다음: scripts/deploy/go.sh measure\n' ;;
    measure) printf '\n✅ measure%s 완료. 다음: scripts/deploy/go.sh s1 && scripts/deploy/go.sh s4\n' "${MEASURE_ITEM:+ $MEASURE_ITEM}" ;;
    s1) printf '\n✅ s1 완료: %s\n   사람: Prometheus 캡처 3장 → 같은 폴더에 저장\n' "${S1_DIR#"$WA_REPO"/}" ;;
    s4) printf '\n✅ s4 완료: %s\n' "${S4_DIR#"$WA_REPO"/}" ;;
    collect) printf '\n✅ collect 통과. 다음: (NCP 요금 화면 캡처) → scripts/deploy/go.sh down\n' ;;
    down) printf '\n✅ down 완료. 콘솔에서 잔존 리소스가 없는지 확인한 뒤 git checkout main → evidence 커밋\n' ;;
  esac
}

run_stage() {
  local stage="$1" list steps s skipping=0 rc failed=""
  list="$(stage_steps "$stage")"
  # shellcheck disable=SC2206
  steps=($list)
  if [[ -n "$FROM" ]]; then
    case " $list " in *" $FROM "*) ;; *) die "unknown sub-step '$FROM' for $stage (available: $list)" ;; esac
    skipping=1
    log "--from $FROM: earlier sub-steps of $stage are not run again"
  else
    state_clear "$stage"
  fi
  for s in "${steps[@]}"; do
    if [[ "$skipping" == "1" ]]; then
      [[ "$s" == "$FROM" ]] || continue
      skipping=0
    fi
    rc=0
    set +e
    run_substep "$stage" "$s"
    rc=$?
    set -e
    if [[ "$rc" != "0" ]]; then
      if [[ "$stage" == "preflight" ]]; then
        failed="$failed $s"
        report_failure "$stage" "$s" "$rc"
        continue
      fi
      report_failure "$stage" "$s" "$rc"
      exit 1
    fi
  done
  if [[ -n "$failed" ]]; then
    printf '\n❌ preflight 실패 항목:%s — 모두 고친 뒤 다시 실행하세요 (go.sh preflight)\n' "$failed"
    exit 1
  fi
  stage_summary
}

wa_init_log "go_${STAGE}"
# dry-run writes no log, but its output is masked the same way (home paths, IPs)
is_real || exec > >(wa_mask) 2>&1
log "go.sh $STAGE${MEASURE_ITEM:+ $MEASURE_ITEM}${FROM:+ --from $FROM}${DRY[0]:+ --dry-run}   (release tag: $WA_RELEASE_TAG)"
stage_prepare
run_stage "$STAGE"

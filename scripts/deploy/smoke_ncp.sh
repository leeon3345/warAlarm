#!/usr/bin/env bash
# External smoke test of the deployed service.
#
#   scripts/deploy/smoke_ncp.sh https://<lb-ip-or-domain> [--insecure] [--dry-run]
#
# Checks (expected status in brackets): /health/live [200], /health/ready [200], /api/v1/incidents?limit=1 [200],
# /api/v1/map/incidents [200], /about [200]; the response header Referrer-Policy must be strict-origin-when-cross-origin
# (OSM tile policy, T21); then scripts/evidence_admin_lockdown.sh (run it from the k6/admin PC: expect 403 from nginx
# for non-admin sources). Output table: evidence/infra/smoke_<date>.txt (IPs masked). Exit 1 when any row fails.
set -euo pipefail
# shellcheck source=lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

INSECURE=""
wa_parse_flags "$@"
BASE=""
for a in ${WA_ARGS[@]+"${WA_ARGS[@]}"}; do
  case "$a" in
    --insecure) INSECURE="-k" ;;
    -*) die "unknown flag: $a" ;;
    *) BASE="${a%/}" ;;
  esac
done
[[ "$BASE" =~ ^https?://[^/]+$ ]] || die "usage: $0 <BASE_URL like https://host> [--insecure] [--dry-run]"
OUT="$WA_REPO/evidence/infra/smoke_${WA_DATE}.txt"
EXPECT_REFERRER="strict-origin-when-cross-origin"

if [[ "$WA_DRY_RUN" == "1" ]]; then
  for path in /health/live /health/ready "/api/v1/incidents?limit=1" /api/v1/map/incidents /about; do
    log "[dry-run] curl -s -o /dev/null -w '%{http_code}' $INSECURE $BASE$path     (expect 200)"
  done
  log "[dry-run] curl -sI $INSECURE $BASE/about | grep -i '^referrer-policy:'   (expect $EXPECT_REFERRER)"
  log "[dry-run] bash scripts/evidence_admin_lockdown.sh $BASE ${INSECURE:+--insecure}"
  log "[dry-run] table -> ${OUT#"$WA_REPO"/}"
  exit 0
fi

command -v curl >/dev/null || die "curl is required"
mkdir -p "$(dirname "$OUT")"
fails=0
rows=""
add_row() {  # add_row <check> <expected> <actual>
  local verdict=PASS
  [[ "$2" == "$3" ]] || { verdict=FAIL; fails=$((fails + 1)); }
  rows+="$(printf '| %-40s | %-34s | %-34s | %-4s |' "$1" "$2" "$3" "$verdict")"$'\n'
}

for path in /health/live /health/ready "/api/v1/incidents?limit=1" /api/v1/map/incidents /about; do
  # shellcheck disable=SC2086
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 $INSECURE "$BASE$path" || true)"
  add_row "GET $path" "200" "${code:-ERR}"
done
# shellcheck disable=SC2086
ref="$(curl -sI --max-time 20 $INSECURE "$BASE/about" | tr -d '\r' | sed -nE 's/^[Rr]eferrer-[Pp]olicy:[[:space:]]*//p' | head -1)"
add_row "Referrer-Policy header (/about)" "$EXPECT_REFERRER" "${ref:-<missing>}"

{
  echo "# WarAlarm NCP smoke test - $(date '+%Y-%m-%d %H:%M:%S %Z') - target ${BASE}"
  printf '| %-40s | %-34s | %-34s | %-4s |\n' "Check" "Expected" "Actual" "Res."
  printf '|%s|%s|%s|%s|\n' "$(printf -- '-%.0s' {1..42})" "$(printf -- '-%.0s' {1..36})" "$(printf -- '-%.0s' {1..36})" "$(printf -- '-%.0s' {1..6})"
  printf '%s' "$rows"
  echo
  echo "## evidence_admin_lockdown.sh"
  bash "$WA_REPO/scripts/evidence_admin_lockdown.sh" "$BASE" ${INSECURE:+--insecure} || echo "(lockdown script exited non-zero)"
} 2>&1 | wa_mask | tee "$OUT"

if [[ "$fails" -gt 0 ]]; then
  die "$fails smoke check(s) failed (table: ${OUT#"$WA_REPO"/})"
fi
log "[OK] all smoke checks passed -> ${OUT#"$WA_REPO"/}"

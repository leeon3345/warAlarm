#!/usr/bin/env bash
# Verify Terraform remote state locking on NCP Object Storage (S3-compatible) in one run.
#
#   source ~/.waralarm/ncp.env
#   scripts/infra/verify_state_lock.sh
#
# What it does (non-destructive):
#   1. Conditional-write enforcement: put the same key twice with If-None-Match:* (2nd must fail 412).
#   2. Holds the real state lock by starting `terraform apply` and stopping at the approval prompt
#      (driven by `expect`; it only ever answers "no", so nothing is created).
#   3. While the lock is held: lists `.tflock` and runs `terraform plan -lock-timeout=0s` (must be blocked).
#   4. After answering "no": checks `.tflock` is gone and `terraform plan` works again.
# Output: a summary table on screen + a masked log in evidence/infra/state_lock_<timestamp>.log
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TF_DIR="$REPO/terraform"
TS="$(date +%Y%m%d_%H%M%S)"
EVID="$REPO/evidence/infra"; mkdir -p "$EVID"
LOG="$EVID/state_lock_${TS}.log"
RAW="$(mktemp)"; trap 'rm -f "$RAW" /tmp/wa_lock_probe.txt' EXIT

mask() { sed -E 's/[0-9]{1,3}(\.[0-9]{1,3}){3}(\/[0-9]{1,2})?/x.x.x.x/g; s/ncp_iam_[A-Za-z0-9]+/ncp_iam_****/g; s#/Users/[^/ ]+/#~/#g; s#/home/[^/ ]+/#~/#g; s/(Who:[[:space:]]+)[^[:space:]]+/\1****@****/g'; }

missing=()
for v in NCP_ACCESS_KEY NCP_SECRET_KEY TF_VAR_ncloud_access_key TF_VAR_ncloud_secret_key \
         AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_ENDPOINT_URL_S3 \
         AWS_REQUEST_CHECKSUM_CALCULATION AWS_RESPONSE_CHECKSUM_VALIDATION; do
  [ -n "${!v:-}" ] || missing+=("$v")
done
if [ ${#missing[@]} -gt 0 ]; then
  echo "환경변수 없음: ${missing[*]}"; echo "먼저 실행: source ~/.waralarm/ncp.env"; exit 1
fi
for bin in aws terraform expect; do command -v "$bin" >/dev/null || { echo "필요한 명령 없음: $bin"; exit 1; }; done
[ -f "$TF_DIR/backend.hcl" ] && [ -f "$TF_DIR/terraform.tfvars" ] || { echo "terraform/backend.hcl 또는 terraform.tfvars 없음"; exit 1; }

B="$(sed -nE 's/^[[:space:]]*bucket[[:space:]]*=[[:space:]]*"([^"]+)".*/\1/p' "$TF_DIR/backend.hcl" | head -1)"
KEY="$(sed -nE 's/^[[:space:]]*key[[:space:]]*=[[:space:]]*"([^"]+)".*/\1/p' "$TF_DIR/backend.hcl" | head -1)"
PREFIX="$(dirname "$KEY")/"
export B PREFIX TF_DIR
echo "버킷: $B  /  상태 키: $KEY"
echo "로그: $LOG"
echo

# 1. conditional write enforcement
echo ok > /tmp/wa_lock_probe.txt
PROBE="${PREFIX}_lock_probe_${TS}.txt"
{
  echo "== [1] conditional write (1st, expect success)"
  aws s3api put-object --bucket "$B" --key "$PROBE" --body /tmp/wa_lock_probe.txt --if-none-match '*' 2>&1
  echo "== [1] conditional write (2nd on existing key, expect PreconditionFailed/412)"
  aws s3api put-object --bucket "$B" --key "$PROBE" --body /tmp/wa_lock_probe.txt --if-none-match '*' 2>&1
  aws s3 rm "s3://$B/$PROBE" 2>&1
} >>"$RAW" 2>&1

# 2-3. hold the real lock via apply prompt, probe while held, answer "no"
echo "terraform apply를 승인 대기 상태로 띄워 잠금을 잡는 중입니다 (자동으로 'no' 응답, 자원 생성 없음)..."
expect >>"$RAW" 2>&1 <<'EXP'
set timeout 300
log_user 1
spawn terraform -chdir=$env(TF_DIR) apply -no-color -var-file=terraform.tfvars
expect {
  "Enter a value:" {}
  timeout { puts "\n== RESULT: TIMEOUT waiting for approval prompt"; send "no\r"; expect eof; exit 2 }
  eof     { puts "\n== RESULT: APPLY EXITED BEFORE PROMPT"; exit 3 }
}
# Lock is held now. Probe inside catch so the prompt is always answered with "no".
set ls_out ""
set plan_out ""
catch { set ls_out [exec sh -c "aws s3 ls s3://$env(B)/$env(PREFIX) 2>&1 || true"] } e1
puts "\n== (2) LOCK_LIST_WHILE_HELD_BEGIN"
puts $ls_out
puts "== LOCK_LIST_WHILE_HELD_END"
catch { set plan_out [exec sh -c "terraform -chdir=$env(TF_DIR) plan -no-color -var-file=terraform.tfvars -lock-timeout=0s 2>&1 || true"] } e2
puts "\n== (3) PLAN_WHILE_LOCKED_BEGIN"
puts $plan_out
puts "== PLAN_WHILE_LOCKED_END"
send "no\r"
expect eof
EXP

# 4. after release
{
  echo "== [4] LOCK_LIST_AFTER_BEGIN"
  aws s3 ls "s3://$B/$PREFIX" 2>&1 || true
  echo "== LOCK_LIST_AFTER_END"
  echo "== [4] PLAN_AFTER_BEGIN"
  terraform -chdir="$TF_DIR" plan -no-color -var-file=terraform.tfvars 2>&1 || true
  echo "== PLAN_AFTER_END"
} >>"$RAW" 2>&1

mask <"$RAW" >"$LOG"

section() { awk -v s="$1" -v e="$2" '$0 ~ s {f=1; next} $0 ~ e {f=0} f' "$RAW"; }
pass() { printf "  %-52s %s\n" "$1" "$2"; }

r1=$(grep -c "PreconditionFailed\|(412)" "$RAW")
r2=$(section "LOCK_LIST_WHILE_HELD_BEGIN" "LOCK_LIST_WHILE_HELD_END" | grep -c "\.tflock")
r3=$(section "PLAN_WHILE_LOCKED_BEGIN" "PLAN_WHILE_LOCKED_END" | grep -c "Error acquiring the state lock")
r4=$(section "LOCK_LIST_AFTER_BEGIN" "LOCK_LIST_AFTER_END" | grep -c "\.tflock")
r5=$(section "PLAN_AFTER_BEGIN" "PLAN_AFTER_END" | grep -cE "^Plan: |No changes")
r6=$(grep -c "Apply cancelled" "$RAW")

echo
echo "=================== 원격 상태 잠금 검증 결과 ($(date '+%Y-%m-%d %H:%M')) ==================="
pass "1. 조건부 쓰기: 기존 키 덮어쓰기 거부(412)" "$([ "$r1" -ge 1 ] && echo PASS || echo FAIL)"
pass "2. 잠금 중 .tflock 객체 생성" "$([ "$r2" -ge 1 ] && echo PASS || echo FAIL)"
pass "3. 잠금 중 다른 plan 차단(state lock 오류)" "$([ "$r3" -ge 1 ] && echo PASS || echo FAIL)"
pass "4. 해제 후 .tflock 삭제" "$([ "$r4" -eq 0 ] && echo PASS || echo FAIL)"
pass "5. 해제 후 plan 정상 수행" "$([ "$r5" -ge 1 ] && echo PASS || echo FAIL)"
pass "6. apply 취소 확인(자원 생성 없음)" "$([ "$r6" -ge 1 ] && echo PASS || echo CHECK_LOG)"
echo "=========================================================================================="
echo "상세 로그(IP·키 마스킹): ${LOG#$REPO/}"
if [ "$r4" -gt 0 ]; then
  echo "주의: .tflock가 남아 있습니다. 로그의 Lock ID로 'terraform -chdir=terraform force-unlock <ID>'가 필요할 수 있습니다."
fi

#!/usr/bin/env bash
# T19 evidence: show that the nginx rate limit (limit_req 10r/s, burst 30, HTTP 429) really works.
# Prints ONLY the status-code distribution (never response bodies).
#
# Usage:  scripts/evidence_rate_limit.sh https://<host> [--insecure]
#   env:  RATE=30 (requests/second, default 30)  DURATION=20 (seconds, default 20)
#
# IMPORTANT - this must run from a source that is NOT rate-limit exempt. Your own IP normally IS exempt
# (ADMIN_SSH_CIDR / LOADTEST_CIDR -> rate_limit_exempt.conf), so do the test like this, by hand, on vm-lb-mon:
#   1. Comment out your own IP line in <NGINX_CERTS_DIR>/rate_limit_exempt.conf
#      (default /etc/waralarm/certs/rate_limit_exempt.conf), then:  docker exec waralarm_lb_nginx nginx -t \
#      && docker exec waralarm_lb_nginx nginx -s reload
#   2. Run this script from your PC.  Expected: a mix of 200 and 429.
#   3. RESTORE the line and reload nginx again BEFORE the k6 benchmark (otherwise k6 would be throttled).
# This script never modifies any remote file.
set -euo pipefail

BASE_URL="${1:?Usage: $0 <base-url> [--insecure]}"
BASE_URL="${BASE_URL%/}"
CURL_EXTRA=()
[[ "${2:-}" == "--insecure" ]] && CURL_EXTRA+=(-k)
RATE="${RATE:-30}"
DURATION="${DURATION:-20}"
URL="$BASE_URL/api/v1/incidents?limit=1"

total=$((RATE * DURATION))
codes_file="$(mktemp)"
trap 'rm -f "$codes_file"' EXIT

echo "Target: $URL  (${RATE} req/s for ${DURATION}s = ${total} requests)"
interval="$(awk -v r="$RATE" 'BEGIN { printf "%.4f", 1 / r }')"
for ((i = 0; i < total; i++)); do
  (
    curl -s -o /dev/null -w "%{http_code}\n" --max-time 10 ${CURL_EXTRA[@]+"${CURL_EXTRA[@]}"} "$URL" >> "$codes_file" || echo "ERR" >> "$codes_file"
  ) &
  sleep "$interval"
done
wait

echo "| HTTP status | count |"
echo "|-------------|-------|"
sort "$codes_file" | uniq -c | awk '{ printf "| %-11s | %5d |\n", $2, $1 }'
if grep -qx "429" "$codes_file"; then
  echo "RESULT: rate limit engaged (429 observed)."
else
  echo "RESULT: no 429 observed - this source is probably rate-limit exempt (see the procedure at the top of this script)."
fi

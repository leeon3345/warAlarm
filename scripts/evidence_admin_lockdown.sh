#!/usr/bin/env bash
# T19 evidence: print HTTP status codes (never bodies) proving operator-only surfaces are locked down.
#
# Usage:
#   scripts/evidence_admin_lockdown.sh https://<host> [--insecure]
#   ADMIN_USER=operator ADMIN_PASSWORD=... scripts/evidence_admin_lockdown.sh http://127.0.0.1:8000
#
# The authenticated probe sends a deliberately INVALID preferences body, so a correct login yields
# 422 (validation) instead of 200: it proves authentication succeeded without mutating alert settings.
# Credentials are passed to curl via stdin config, never on the command line.
set -euo pipefail

BASE_URL="${1:?Usage: $0 <base-url> [--insecure]}"
BASE_URL="${BASE_URL%/}"
CURL_EXTRA=()
if [[ "${2:-}" == "--insecure" ]]; then
  CURL_EXTRA+=(-k)
fi
ADMIN_USER="${ADMIN_USER:-operator}"
ADMIN_PASSWORD="${ADMIN_PASSWORD:-}"
INVALID_BODY='{"min_severity":"__evidence_invalid__"}'

status() {  # status <expected-hint> <curl args...>
  curl -s -o /dev/null -w "%{http_code}" --max-time 15 ${CURL_EXTRA[@]+"${CURL_EXTRA[@]}"} "$@" || echo "ERR"
}
status_auth() {  # status_auth <curl args...>  (credentials via stdin config)
  printf 'user = "%s:%s"\n' "$ADMIN_USER" "$ADMIN_PASSWORD" |
    curl -s -o /dev/null -w "%{http_code}" --max-time 15 ${CURL_EXTRA[@]+"${CURL_EXTRA[@]}"} -K - "$@" || echo "ERR"
}

row() { printf "| %-52s | %-36s | %-6s |\n" "$1" "$2" "$3"; }

echo "Target: ${BASE_URL}"
printf '| %-52s | %-36s | %-6s |\n' "Request" "Expected" "Status"
printf '|%s|%s|%s|\n' "$(printf -- '-%.0s' {1..54})" "$(printf -- "-%.0s" {1..38})" "$(printf -- '-%.0s' {1..8})"

row "GET /admin (anonymous)"                       "401 app / 403 nginx / 503 prod-unset" "$(status "$BASE_URL/admin")"
row "GET /docs (anonymous)"                        "404 prod / 200 dev"      "$(status "$BASE_URL/docs")"
row "GET /openapi.json (anonymous)"                "404 prod / 200 dev"      "$(status "$BASE_URL/openapi.json")"
row "PUT /api/v1/alerts/preferences (anonymous)"   "401 app / 403 nginx / 503 prod-unset" "$(status -X PUT -H 'Content-Type: application/json' -d "$INVALID_BODY" "$BASE_URL/api/v1/alerts/preferences")"
row "GET /api/v1/status/signals?refresh=true (anon)" "200 (cached, no refresh)" "$(status "$BASE_URL/api/v1/status/signals?refresh=true")"
row "GET /api/v1/map/incidents (public contract)"  "200"                   "$(status "$BASE_URL/api/v1/map/incidents?days=7&severity=critical,high,caution")"
row "GET /health/ready (public contract)"          "200"                   "$(status "$BASE_URL/health/ready")"

if [[ -n "$ADMIN_PASSWORD" ]]; then
  row "PUT preferences (operator, invalid body)"   "422 (auth ok, no write)" "$(status_auth -X PUT -H 'Content-Type: application/json' -d "$INVALID_BODY" "$BASE_URL/api/v1/alerts/preferences")"
  row "GET /admin (operator)"                      "200 (403 off-CIDR)"    "$(status_auth "$BASE_URL/admin")"
  row "PUT preferences (operator, wrong password)" "401"                   "$(ADMIN_PASSWORD="__wrong__" status_auth -X PUT -H 'Content-Type: application/json' -d "$INVALID_BODY" "$BASE_URL/api/v1/alerts/preferences")"
else
  echo "(ADMIN_PASSWORD not set: authenticated rows skipped)"
fi

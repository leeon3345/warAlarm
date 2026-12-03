#!/usr/bin/env bash
# Run the whole pipeline in --dry-run mode against FAKE host names and print what it would do.
#
#   scripts/deploy/dryrun_all.sh [release-tag]        # default: release-2026-12-rc4
#
# Nothing is executed remotely and no real secret is read: env files are generated in a temp dir from
# deploy/ncp/*/.env.example with random values, so push_env.sh exercises its real key/placeholder checks.
# Save the output as evidence:  scripts/deploy/dryrun_all.sh | tee evidence/infra/dryrun_$(date +%Y%m%d).txt
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
TAG="${1:-release-2026-12-rc4}"

export WA_DRY_RUN=1
export WA_SSH_LB="fake-lb" WA_SSH_WEB01="fake-web01" WA_SSH_WEB02="fake-web02"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
export WA_ENV_DIR="$TMP/env"
mkdir -p "$WA_ENV_DIR"

rand() { openssl rand -hex 12; }
# Build <host>.env from the example: fill every placeholder/empty value with a random string (+ the keys the example only comments).
mkenv() {  # mkenv <host> <dir>
  : > "$WA_ENV_DIR/$1.env"
  while IFS= read -r line; do
    case "$line" in
      \#* | '') continue ;;
    esac
    key="${line%%=*}"
    val="${line#*=}"
    if [[ -z "$val" || "$val" == *"<"*">"* || "$val" == *"203.0.113."* ]]; then
      case "$key" in
        *CIDR) val="192.168.0.0/24" ;;      # not a documentation range
        *UID) val="1001" ;;
        *) val="$(rand)" ;;
      esac
    fi
    # URLs with embedded <placeholders> keep their shape but get random credentials
    val="$(printf '%s' "$val" | sed -E "s/<[a-z_]*placeholder>/$(rand)/g")"
    printf '%s=%s\n' "$key" "$val" >> "$WA_ENV_DIR/$1.env"
  done < "$REPO/deploy/ncp/$2/.env.example"
}
mkenv lb lb-mon
mkenv web01 web01
mkenv web02 web02-data
printf 'WAR_ALARM_ADMIN_PASSWORD=%s\n' "$(rand)" >> "$WA_ENV_DIR/web01.env"
printf 'WAR_ALARM_ADMIN_PASSWORD=%s\nWAR_ALARM_BACKUP_MASTER_KEY=%s\n' "$(rand)" "$(rand)$(rand)" >> "$WA_ENV_DIR/web02.env"
chmod 600 "$WA_ENV_DIR"/*.env

# shellcheck source=lib.sh
. "$HERE/lib.sh"
step() { printf '\n######## %s\n' "$*"; }

main() {
step "ssh_config.sh"
"$HERE/ssh_config.sh" --dry-run
step "get_root_password.sh (fake instance no)"
"$HERE/get_root_password.sh" 0000000 lb --dry-run
for h in lb web01 web02; do step "harden_ssh.sh $h"; "$HERE/harden_ssh.sh" "$h" --dry-run; done
for h in lb web01 web02; do step "sync_config.sh $h"; "$HERE/sync_config.sh" "$h" --dry-run; done
for h in lb web01 web02; do step "push_env.sh $h (real key/placeholder checks on generated files)"; "$HERE/push_env.sh" "$h" --dry-run; done
step "make_certs.sh"
"$HERE/make_certs.sh" --dry-run
step "bring_up.sh egress"
"$HERE/bring_up.sh" egress --dry-run
step "bring_up.sh docker"
"$HERE/bring_up.sh" docker --dry-run
step "ship_image.sh $TAG"
"$HERE/ship_image.sh" "$TAG" --dry-run
step "setup_backup_sftp.sh (lb authorized key, web02 key + known_hosts, write/delete test)"
"$HERE/setup_backup_sftp.sh" --dry-run
step "bring_up.sh data app edge"
"$HERE/bring_up.sh" data app edge --dry-run
for m in backup drill bench ratelimit; do step "measure.sh $m"; "$HERE/measure.sh" "$m" --dry-run; done
step "smoke_ncp.sh"
"$HERE/smoke_ncp.sh" https://fake-lb.example --insecure --dry-run
step "post_deploy.sh"
"$HERE/post_deploy.sh" --dry-run
printf '\n[OK] dry-run of the full pipeline finished (fake hosts, nothing executed)\n'
}
main 2>&1 | wa_mask
exit "${PIPESTATUS[0]}"

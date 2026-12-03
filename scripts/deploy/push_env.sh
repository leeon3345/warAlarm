#!/usr/bin/env bash
# Validate and copy a per-host secret env file to the VM.
#
#   scripts/deploy/push_env.sh <lb|web01|web02> [--check-only] [--dry-run]
#
# Source : ~/.waralarm/env/<host>.env   (override dir with WA_ENV_DIR; kept OUTSIDE the repo)
# Target : /opt/waralarm/deploy/ncp/<lb-mon|web01|web02-data>/.env  (mode 600, written atomically)
# Checks (KEY NAMES only are ever printed, never values):
#   1. every active key of deploy/ncp/<dir>/.env.example is present, plus keys the example only lists as comments but
#      production needs: web01/web02 WAR_ALARM_ADMIN_PASSWORD (503 fail-closed without it), web02 WAR_ALARM_BACKUP_MASTER_KEY
#   2. no placeholder values: empty, <...>, placeholder, changeme, your_, todo, documentation IPs (203.0.113/198.51.100/192.0.2)
#   Missing keys or placeholders -> exit 1 and nothing is copied.
set -euo pipefail
# shellcheck source=lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

CHECK_ONLY=0
wa_parse_flags "$@"
HOST=""
for a in ${WA_ARGS[@]+"${WA_ARGS[@]}"}; do
  case "$a" in
    --check-only) CHECK_ONLY=1 ;;
    -*) die "unknown flag: $a" ;;
    *) HOST="$a" ;;
  esac
done
wa_require_host "$HOST"
DIR="$(wa_host_dir "$HOST")"
ENV_DIR="${WA_ENV_DIR:-$WA_HOME/env}"
SRC="$ENV_DIR/$HOST.env"
# shellcheck disable=SC2088 # literal "~" is only a display label
if [[ -n "${WA_ENV_DIR:-}" ]]; then SRC_LABEL="<WA_ENV_DIR>/$HOST.env"; else SRC_LABEL='~/.waralarm/env/'"$HOST.env"; fi
EXAMPLE="$WA_REPO/deploy/ncp/$DIR/.env.example"
DEST="$WA_REMOTE_ROOT/deploy/ncp/$DIR/.env"
[[ -f "$EXAMPLE" ]] || die "missing $EXAMPLE"

wa_init_log "push_env_${HOST}"
if [[ ! -f "$SRC" ]]; then
  if [[ "$WA_DRY_RUN" == "1" ]]; then
    log "[dry-run] $SRC does not exist - key/placeholder checks skipped"
    wa_ssh "$HOST" "umask 077; cat > $DEST.tmp && chmod 600 $DEST.tmp && mv $DEST.tmp $DEST   # <- $(wa_tilde "$SRC")"
    exit 0
  fi
  die "source env file not found: $(wa_tilde "$SRC")"
fi

perm="$(stat -f '%Lp' "$SRC" 2>/dev/null || stat -c '%a' "$SRC")"
case "$perm" in 600 | 400) ;; *) log "WARNING: $(wa_tilde "$SRC") has mode $perm (recommend chmod 600)" ;; esac

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
wa_env_keys "$EXAMPLE" > "$tmp/required"
case "$HOST" in
  web01) printf '%s\n' WAR_ALARM_ADMIN_PASSWORD >> "$tmp/required" ;;
  web02) printf '%s\n' WAR_ALARM_ADMIN_PASSWORD WAR_ALARM_BACKUP_MASTER_KEY >> "$tmp/required" ;;
esac
sort -u "$tmp/required" -o "$tmp/required"
wa_env_keys "$SRC" > "$tmp/present"

comm -23 "$tmp/required" "$tmp/present" > "$tmp/missing"
comm -13 "$tmp/required" "$tmp/present" > "$tmp/extra"

# Placeholder scan: KEY names whose value is empty or looks like a template value.
awk -F= '
  /^[[:space:]]*#/ || !/^[[:space:]]*[A-Za-z_][A-Za-z0-9_]*=/ { next }
  {
    key=$1; sub(/^[[:space:]]+/, "", key)
    val=substr($0, index($0, "=")+1)
    gsub(/^[[:space:]"\047]+|[[:space:]"\047]+$/, "", val)
    low=tolower(val)
    bad=0
    if (val == "") bad=1
    else if (val ~ /<[^>]*>/) bad=1
    else if (low ~ /placeholder|changeme|change_me|your_|your-|todo|xxxx|replace_me/) bad=1
    else if (val ~ /(^|[^0-9])(203\.0\.113|198\.51\.100|192\.0\.2)\.[0-9]/) bad=1
    if (bad) print key
  }' "$SRC" | sort -u > "$tmp/placeholders"

fail=0
if [[ -s "$tmp/missing" ]]; then
  log "MISSING keys in $(wa_tilde "$SRC") (compared with deploy/ncp/$DIR/.env.example):"
  sed 's/^/    - /' "$tmp/missing"
  fail=1
fi
if [[ -s "$tmp/placeholders" ]]; then
  log "PLACEHOLDER / empty values for keys (fill in real values):"
  sed 's/^/    - /' "$tmp/placeholders"
  fail=1
fi
if [[ -s "$tmp/extra" ]]; then
  log "note: keys not in .env.example (kept as-is): $(tr '\n' ' ' < "$tmp/extra")"
fi
if [[ "$fail" == "1" ]]; then
  die "$HOST: env validation failed, nothing copied"
fi
log "$HOST: $(wc -l < "$tmp/required" | tr -d ' ') required keys present, no placeholder values"

if [[ "$CHECK_ONLY" == "1" ]]; then
  log "--check-only: not copying"
  exit 0
fi
wa_ssh "$HOST" "mkdir -p $WA_REMOTE_ROOT/deploy/ncp/$DIR"
if [[ "$WA_DRY_RUN" == "1" ]]; then
  printf '[dry-run] ssh %s "umask 077; cat > %s.tmp && chmod 600 %s.tmp && mv %s.tmp %s" < %s\n' "$(wa_host_alias "$HOST")" "$DEST" "$DEST" "$DEST" "$DEST" "${SRC_LABEL}"
  exit 0
fi
# shellcheck disable=SC2086
ssh $WA_SSH_OPTS "$(wa_host_alias "$HOST")" "umask 077; cat > $DEST.tmp && chmod 600 $DEST.tmp && mv $DEST.tmp $DEST" < "$SRC"
wa_ssh "$HOST" "stat -c '%a %U %n' $DEST"
log "[OK] $HOST: .env installed (600)"

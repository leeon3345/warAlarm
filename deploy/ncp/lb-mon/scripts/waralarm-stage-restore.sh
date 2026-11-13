#!/usr/bin/env bash
set -euo pipefail

# Stage or cleanup verified backups into /var/backups/waralarm_jail/restore (root:waralarm-backup 0440)
# Usage:
#   waralarm-stage-restore.sh --stage <backup_id>
#   waralarm-stage-restore.sh --cleanup <backup_id>

ARCHIVE_DIR="/var/backups/waralarm_archive"
RESTORE_DIR="/var/backups/waralarm_jail/restore"
LOCK_FILE="/run/waralarm-archive.lock"
BACKUP_ID_RE='^war_alarm_[0-9]{8}T[0-9]{6}Z_[0-9a-f]{8}$'
MAX_ROOT_USED_PCT=85

log() {
  printf '%s [waralarm-stage-restore] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"
}

err() {
  printf '%s [waralarm-stage-restore][ERROR] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2
}

assert_real_dir() {
  local dir="$1"
  if [[ -L "$dir" ]] || [[ ! -d "$dir" ]]; then
    err "Directory missing or unsafe symlink detected: $dir"
    exit 1
  fi
}

root_df_stats() {
  df -Pk / | awk 'NR==2 {sub(/%/, "", $5); print $2, $3, $4, $5}'
}

assert_root_headroom() {
  local extra_bytes="${1:-0}"
  local total_kib used_kib avail_kib used_pct
  read -r total_kib used_kib avail_kib used_pct < <(root_df_stats)
  local extra_kib=$(( (extra_bytes + 1023) / 1024 ))
  local projected_pct=$(( ((used_kib + extra_kib) * 100) / total_kib ))

  if (( used_pct > MAX_ROOT_USED_PCT )) || (( projected_pct > MAX_ROOT_USED_PCT )); then
    err "Root filesystem usage (current=${used_pct}%, projected=${projected_pct}%) exceeds ${MAX_ROOT_USED_PCT}% threshold"
    return 1
  fi
  return 0
}

validate_backup_id() {
  local bid="$1"
  if [[ ! "$bid" =~ $BACKUP_ID_RE ]]; then
    err "Invalid backup_id '$bid' (must match $BACKUP_ID_RE)"
    exit 1
  fi
}

stage_backup() {
  local bid="$1"
  validate_backup_id "$bid"

  local src_dir="$ARCHIVE_DIR/$bid"
  if [[ -L "$src_dir" ]] || [[ ! -d "$src_dir" ]]; then
    err "Archive directory missing or symlink: $src_dir"
    exit 1
  fi

  local src_enc="$src_dir/${bid}.enc"
  local src_meta="$src_dir/${bid}.meta.json"
  if [[ -L "$src_enc" ]] || [[ -L "$src_meta" ]] || [[ ! -f "$src_enc" ]] || [[ ! -f "$src_meta" ]]; then
    err "Archive files missing or symlink in $src_dir"
    exit 1
  fi

  local enc_size meta_size expected_sha actual_sha
  enc_size="$(stat -c %s "$src_enc")"
  meta_size="$(stat -c %s "$src_meta")"

  expected_sha="$(python3 - "$src_meta" "$bid" "$enc_size" <<'PY'
import json, re, sys
meta_path, expected_id, expected_size_str = sys.argv[1], sys.argv[2], sys.argv[3]
with open(meta_path, "r", encoding="utf-8") as f:
    data = json.load(f)
if data.get("backup_id") != expected_id or data.get("status") != "verified":
    raise SystemExit("Invalid manifest identity or status")
ct_sha = str(data.get("ciphertext_sha256", "")).lower().strip()
if not re.fullmatch(r"[0-9a-f]{64}", ct_sha):
    raise SystemExit("Invalid ciphertext_sha256")
if int(data.get("ciphertext_bytes", -1)) != int(expected_size_str):
    raise SystemExit("Archive ciphertext_bytes mismatch")
print(ct_sha)
PY
)"
  actual_sha="$(sha256sum "$src_enc" | awk '{print $1}')"
  if [[ "$actual_sha" != "$expected_sha" ]]; then
    err "Archive SHA-256 verification failed for $bid"
    exit 1
  fi

  assert_root_headroom $(( enc_size + meta_size )) || exit 1

  local token tmp_enc tmp_meta dst_enc dst_meta post_used_pct
  token="$(head -c 6 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  tmp_enc="$RESTORE_DIR/.stage_${bid}.enc.tmp_${token}"
  tmp_meta="$RESTORE_DIR/.stage_${bid}.meta.json.tmp_${token}"
  dst_enc="$RESTORE_DIR/${bid}.enc"
  dst_meta="$RESTORE_DIR/${bid}.meta.json"

  cp "$src_enc" "$tmp_enc"
  cp "$src_meta" "$tmp_meta"
  chown root:waralarm-backup "$tmp_enc" "$tmp_meta"
  chmod 0440 "$tmp_enc" "$tmp_meta"

  read -r _ _ _ post_used_pct < <(root_df_stats)
  if (( post_used_pct > MAX_ROOT_USED_PCT )); then
    rm -f "$tmp_enc" "$tmp_meta"
    err "Post-copy root usage ${post_used_pct}% > ${MAX_ROOT_USED_PCT}%; rolled back staging in $RESTORE_DIR"
    exit 1
  fi

  mv -f "$tmp_enc" "$dst_enc"
  mv -f "$tmp_meta" "$dst_meta"
  log "Staged $bid to $RESTORE_DIR (root:waralarm-backup 0440)"
}

cleanup_backup() {
  local bid="$1"
  validate_backup_id "$bid"

  local f
  for f in "$RESTORE_DIR/${bid}.enc" "$RESTORE_DIR/${bid}.meta.json"; do
    if [[ -L "$f" ]]; then
      err "Refusing symlink during restore cleanup: $f"
      exit 1
    fi
    if [[ -f "$f" ]]; then
      rm -f "$f"
      log "Removed staged restore file: $f"
    fi
  done
}

main() {
  if [[ $# -ne 2 ]]; then
    err "Usage: $0 --stage <backup_id> | --cleanup <backup_id>"
    exit 2
  fi

  mkdir -p "$(dirname "$LOCK_FILE")"
  exec 9>"$LOCK_FILE"
  if ! flock -w 30 9; then
    err "Timed out acquiring $LOCK_FILE"
    exit 1
  fi

  assert_real_dir "$ARCHIVE_DIR"
  assert_real_dir "$RESTORE_DIR"

  case "$1" in
    --stage)
      stage_backup "$2"
      ;;
    --cleanup)
      cleanup_backup "$2"
      ;;
    *)
      err "Unknown option: $1"
      exit 2
      ;;
  esac
}

main "$@"

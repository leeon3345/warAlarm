#!/usr/bin/env bash
set -euo pipefail

# Atomic archive transfer, deduplication, orphan cleanup, and retention manager
# Runs as root on vm-lb-mon via systemd timer (waralarm-archive.timer).

INCOMING_DIR="/var/backups/waralarm_jail/incoming"
ARCHIVE_DIR="/var/backups/waralarm_archive"
LOCK_FILE="/run/waralarm-archive.lock"
BACKUP_ID_RE='^war_alarm_[0-9]{8}T[0-9]{6}Z_[0-9a-f]{8}$'
MAX_ROOT_USED_PCT=85
MIN_ARCHIVE_COUNT=5
RETENTION_DAYS=14

log() {
  printf '%s [waralarm-archive] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"
}

err() {
  printf '%s [waralarm-archive][ERROR] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2
}

assert_real_dir() {
  local dir="$1"
  if [[ -L "$dir" ]] || [[ ! -d "$dir" ]]; then
    err "Directory missing or unsafe symlink detected: $dir"
    exit 1
  fi
}

root_df_stats() {
  # Outputs: total_kib used_kib avail_kib used_pct
  df -Pk / | awk 'NR==2 {sub(/%/, "", $5); print $2, $3, $4, $5}'
}

assert_root_headroom() {
  local extra_bytes="${1:-0}"
  local total_kib used_kib avail_kib used_pct
  read -r total_kib used_kib avail_kib used_pct < <(root_df_stats)
  local extra_kib=$(( (extra_bytes + 1023) / 1024 ))
  local projected_pct=$(( ((used_kib + extra_kib) * 100) / total_kib ))

  if (( used_pct > MAX_ROOT_USED_PCT )); then
    err "Root filesystem usage ${used_pct}% exceeds ${MAX_ROOT_USED_PCT}% threshold"
    return 1
  fi
  if (( projected_pct > MAX_ROOT_USED_PCT )); then
    err "Projected root filesystem usage after copy (${projected_pct}%) exceeds ${MAX_ROOT_USED_PCT}% (must retain >=15% free)"
    return 1
  fi
  return 0
}

parse_and_validate_meta() {
  local meta_path="$1"
  local expected_id="$2"
  local expected_enc_size="$3"
  # Strictly validate JSON and return ONLY normalized ciphertext_sha256; never trust path strings in .meta.json
  python3 - "$meta_path" "$expected_id" "$expected_enc_size" <<'PY'
import json, re, sys
meta_path, expected_id, expected_size_str = sys.argv[1], sys.argv[2], sys.argv[3]
with open(meta_path, "r", encoding="utf-8") as f:
    data = json.load(f)
if data.get("backup_id") != expected_id:
    raise SystemExit("backup_id mismatch in meta.json")
if data.get("status") != "verified":
    raise SystemExit("status is not verified in meta.json")
ct_sha = str(data.get("ciphertext_sha256", "")).lower().strip()
if not re.fullmatch(r"[0-9a-f]{64}", ct_sha):
    raise SystemExit("invalid ciphertext_sha256 format")
ct_bytes = int(data.get("ciphertext_bytes", -1))
if ct_bytes != int(expected_size_str):
    raise SystemExit("ciphertext_bytes mismatch between meta.json and .enc file")
print(ct_sha)
PY
}

cleanup_orphans() {
  log "Scanning $INCOMING_DIR for stale temp/unpaired files (>= 60m old)"
  find "$INCOMING_DIR" -maxdepth 1 \( -type f -o -type l \) -name '*.tmp_*' -mmin +60 -delete

  local item name bid peer
  while IFS= read -r -d '' item; do
    name="$(basename "$item")"
    if [[ -L "$item" ]]; then
      err "Removing unexpected symlink from incoming: $item"
      rm -f "$item"
      continue
    fi
    if [[ "$name" == *.enc ]]; then
      bid="${name%.enc}"
      peer="$INCOMING_DIR/${bid}.meta.json"
      if [[ ! -f "$peer" ]]; then
        log "Removing unpaired orphan .enc older than 1h: $name"
        rm -f "$item"
      fi
    elif [[ "$name" == *.meta.json ]]; then
      bid="${name%.meta.json}"
      peer="$INCOMING_DIR/${bid}.enc"
      if [[ ! -f "$peer" ]]; then
        log "Removing unpaired orphan .meta.json older than 1h: $name"
        rm -f "$item"
      fi
    fi
  done < <(find "$INCOMING_DIR" -maxdepth 1 \( -name '*.enc' -o -name '*.meta.json' \) -mmin +60 -print0)
}

prune_archive_retention() {
  local -a archives=()
  local entry base
  while IFS= read -r entry; do
    base="$(basename "$entry")"
    if [[ "$base" =~ $BACKUP_ID_RE ]] && [[ ! -L "$entry" ]] && [[ -d "$entry" ]]; then
      archives+=("$entry")
    fi
  done < <(find "$ARCHIVE_DIR" -mindepth 1 -maxdepth 1 -type d | sort -r)

  local total="${#archives[@]}"
  if (( total <= MIN_ARCHIVE_COUNT )); then
    return 0
  fi

  local cutoff_epoch=$(( $(date -u +%s) - (RETENTION_DAYS * 86400) ))
  local idx mtime_epoch target
  for (( idx = MIN_ARCHIVE_COUNT; idx < total; idx++ )); do
    target="${archives[$idx]}"
    mtime_epoch="$(stat -c %Y "$target")"
    if (( mtime_epoch < cutoff_epoch )); then
      log "Pruning expired archive directory (> ${RETENTION_DAYS}d, preserving newest ${MIN_ARCHIVE_COUNT}): $target"
      rm -rf "$target"
    fi
  done
}

main() {
  mkdir -p "$(dirname "$LOCK_FILE")"
  exec 9>"$LOCK_FILE"
  if ! flock -n 9; then
    log "Another archive/restore operation holds $LOCK_FILE; skipping cycle."
    exit 0
  fi

  assert_real_dir "$INCOMING_DIR"
  assert_real_dir "$ARCHIVE_DIR"

  # Crash recovery: clear incomplete staging directories from interrupted runs while keeping incoming originals
  find "$ARCHIVE_DIR" -mindepth 1 -maxdepth 1 -type d -name '.staging_*' -exec rm -rf {} +

  local meta_path backup_id enc_path enc_size meta_size expected_sha inc_enc_sha inc_meta_sha
  local dest_dir arch_enc arch_meta arch_enc_size arch_meta_size arch_enc_sha arch_meta_sha
  local staging_dir stag_enc stag_meta stag_enc_sha post_used_pct

  while IFS= read -r -d '' meta_path; do
    if [[ -L "$meta_path" ]]; then
      err "Refusing symlink metadata file in incoming: $meta_path"
      exit 1
    fi

    backup_id="$(basename "${meta_path%.meta.json}")"
    if [[ ! "$backup_id" =~ $BACKUP_ID_RE ]]; then
      err "Skipping/rejecting file violating strict backup_id regex: $(basename "$meta_path")"
      exit 1
    fi

    enc_path="$INCOMING_DIR/${backup_id}.enc"
    if [[ -L "$enc_path" ]]; then
      err "Refusing symlink ciphertext file in incoming: $enc_path"
      exit 1
    fi
    if [[ ! -f "$enc_path" ]]; then
      log "Waiting for paired .enc for $backup_id"
      continue
    fi

    enc_size="$(stat -c %s "$enc_path")"
    meta_size="$(stat -c %s "$meta_path")"
    expected_sha="$(parse_and_validate_meta "$meta_path" "$backup_id" "$enc_size")" || {
      err "Metadata validation failed for $backup_id"
      exit 1
    }

    inc_enc_sha="$(sha256sum "$enc_path" | awk '{print $1}')"
    inc_meta_sha="$(sha256sum "$meta_path" | awk '{print $1}')"
    if [[ "$inc_enc_sha" != "$expected_sha" ]]; then
      err "Incoming SHA-256 mismatch for $backup_id (got $inc_enc_sha, expected $expected_sha)"
      exit 1
    fi

    dest_dir="$ARCHIVE_DIR/$backup_id"
    if [[ -e "$dest_dir" ]]; then
      if [[ -L "$dest_dir" ]] || [[ ! -d "$dest_dir" ]]; then
        err "Existing archive destination is not a regular directory: $dest_dir"
        exit 1
      fi
      arch_enc="$dest_dir/${backup_id}.enc"
      arch_meta="$dest_dir/${backup_id}.meta.json"
      if [[ -L "$arch_enc" ]] || [[ -L "$arch_meta" ]] || [[ ! -f "$arch_enc" ]] || [[ ! -f "$arch_meta" ]]; then
        err "Duplicate archive $backup_id is incomplete or contains symlinks; preserving incoming copy"
        exit 1
      fi
      arch_enc_size="$(stat -c %s "$arch_enc")"
      arch_meta_size="$(stat -c %s "$arch_meta")"
      parse_and_validate_meta "$arch_meta" "$backup_id" "$arch_enc_size" >/dev/null || {
        err "Existing archive metadata validation failed for $backup_id"
        exit 1
      }
      arch_enc_sha="$(sha256sum "$arch_enc" | awk '{print $1}')"
      arch_meta_sha="$(sha256sum "$arch_meta" | awk '{print $1}')"

      # 4-way re-verification (dir/id, filenames, sizes, SHA-256) before deleting incoming duplicate
      if [[ "$arch_enc_size" == "$enc_size" ]] && \
         [[ "$arch_meta_size" == "$meta_size" ]] && \
         [[ "$arch_enc_sha" == "$inc_enc_sha" ]] && \
         [[ "$arch_enc_sha" == "$expected_sha" ]] && \
         [[ "$arch_meta_sha" == "$inc_meta_sha" ]]; then
        log "Verified 4-way match for existing archive $backup_id; removing duplicate incoming files"
        rm -f "$enc_path" "$meta_path"
        continue
      else
        err "4-way re-verification FAILED for duplicate archive $backup_id; aborting without deletion"
        exit 1
      fi
    fi

    # Pre-check root (/) capacity before copying
    assert_root_headroom $(( enc_size + meta_size )) || {
      err "Pre-copy capacity check failed; keeping $backup_id safely in $INCOMING_DIR"
      exit 1
    }

    staging_dir="$ARCHIVE_DIR/.staging_${backup_id}"
    rm -rf "$staging_dir"
    mkdir -p "$staging_dir"
    chmod 0700 "$staging_dir"

    stag_enc="$staging_dir/${backup_id}.enc"
    stag_meta="$staging_dir/${backup_id}.meta.json"
    cp -p "$enc_path" "$stag_enc"
    cp -p "$meta_path" "$stag_meta"
    chmod 0600 "$stag_enc" "$stag_meta"

    # Verify copy integrity in staging
    if [[ "$(stat -c %s "$stag_enc")" != "$enc_size" ]] || \
       [[ "$(stat -c %s "$stag_meta")" != "$meta_size" ]]; then
      rm -rf "$staging_dir"
      err "Staged file size mismatch for $backup_id; rolled back"
      exit 1
    fi
    stag_enc_sha="$(sha256sum "$stag_enc" | awk '{print $1}')"
    if [[ "$stag_enc_sha" != "$expected_sha" ]]; then
      rm -rf "$staging_dir"
      err "Staged SHA-256 mismatch for $backup_id; rolled back"
      exit 1
    fi

    # Post-copy root (/) df usage guard: rollback immediately if > 85%
    read -r _ _ _ post_used_pct < <(root_df_stats)
    if (( post_used_pct > MAX_ROOT_USED_PCT )); then
      rm -rf "$staging_dir"
      err "Post-copy root usage ${post_used_pct}% > ${MAX_ROOT_USED_PCT}%; rolled back staging for $backup_id and preserved incoming"
      exit 1
    fi

    # Atomic commit on root filesystem, then remove incoming source pair
    mv "$staging_dir" "$dest_dir"
    rm -f "$enc_path" "$meta_path"
    log "Archived backup set $backup_id atomically to $dest_dir"
  done < <(find "$INCOMING_DIR" -maxdepth 1 -name '*.meta.json' -print0 | sort -z)

  cleanup_orphans
  prune_archive_retention
}

main "$@"

#!/usr/bin/env bash
# Place the backup SFTP credentials: operator PC -> lb (authorized key) and web02 (private key + known_hosts), then prove
# that web02 can write to and delete from the lb chroot (/incoming).
#
#   scripts/deploy/setup_backup_sftp.sh [--dry-run]       run AFTER `bring_up.sh egress`, BEFORE `bring_up.sh data`
#
# Why a script: nothing else installs these three things, and two details are easy to get wrong by hand.
#   * waralarm-backup has home /nonexistent, so sshd would never find ~/.ssh/authorized_keys. The lb drop-in
#     (deploy/ncp/lb-mon/sshd/99-waralarm-sftp.conf) therefore points AuthorizedKeysFile at
#     /etc/ssh/waralarm_authorized_keys/%u (root-owned, which also satisfies StrictModes).
#   * The orchestrator container runs as UID 10001 and mounts /etc/waralarm/sftp read-only, so the key and known_hosts
#     must be owned by 10001 (bootstrap-web02-data.sh creates the directory as root 0700).
# Steps:
#   1. key pair (ed25519, no passphrase) in ~/.waralarm/sftp/ (reused when it exists)
#   2. lb: /etc/ssh/waralarm_authorized_keys/waralarm-backup = `from="10.30.2.12",restrict <pubkey>` (root:root 0644)
#   3. web02: /etc/waralarm/sftp/id_ed25519_backup (0600) and known_hosts (0600), both owned by 10001. known_hosts holds the
#      lb's ed25519 host key read from the lb itself over the operator's trusted ssh session (no trust-on-first-use scan).
#   4. check: UID of waralarm-backup on the lb equals WAR_ALARM_BACKUP_SFTP_EXPECTED_UID in the web02 .env (the uploader
#      refuses files owned by another UID); then from web02: put, ls -ln, rm on /incoming with the installed key.
# Logs (masked, key FINGERPRINTS only, never key material): evidence/infra/deploy_<date>/setup_backup_sftp.log
set -euo pipefail
# shellcheck source=lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

wa_parse_flags "$@"
[[ ${#WA_ARGS[@]} -eq 0 ]] || die "usage: $0 [--dry-run]"
wa_require_cmds ssh ssh-keygen

SFTP_HOME_DIR="${WA_SFTP_DIR:-$WA_HOME/sftp}"
KEY="$SFTP_HOME_DIR/id_ed25519_backup"
PUB="$KEY.pub"
SFTP_USER="waralarm-backup"
CONTAINER_UID="${WA_CONTAINER_UID:-10001}"
WEB02_SFTP_DIR="/etc/waralarm/sftp"
LB_AUTH_DIR="/etc/ssh/waralarm_authorized_keys"
PROBE_NAME=".waralarm_probe_$(date +%Y%m%d%H%M%S)"
R="$WA_REMOTE_ROOT/deploy/ncp"

wa_init_log "setup_backup_sftp"
# shellcheck disable=SC2088 # "~" is a display label only
KEY_LABEL="~/.waralarm/sftp/id_ed25519_backup"

# --- 1. key pair -------------------------------------------------------------------------------------------------
log "1/5 backup key pair ($KEY_LABEL)"
if [[ "$WA_DRY_RUN" == "1" ]]; then
  log "[dry-run] mkdir -p $KEY_LABEL's dir (0700); ssh-keygen -t ed25519 -N '' -C waralarm-backup@web02-data -f $KEY_LABEL  (skipped when it exists)"
elif [[ -f "$KEY" && -f "$PUB" ]]; then
  log "reusing existing key pair"
else
  [[ ! -e "$KEY" && ! -e "$PUB" ]] || die "only one half of the key pair exists in $SFTP_HOME_DIR - remove both or restore the missing file"
  umask 077
  mkdir -p "$SFTP_HOME_DIR"
  chmod 700 "$SFTP_HOME_DIR"
  ssh-keygen -q -t ed25519 -N '' -C "waralarm-backup@web02-data" -f "$KEY"
  log "created a new key pair"
fi
if [[ "$WA_DRY_RUN" != "1" ]]; then
  chmod 600 "$KEY"
  log "key fingerprint: $(ssh-keygen -lf "$PUB")"
fi

# --- 2. lb: authorized key ---------------------------------------------------------------------------------------
log "2/5 lb: install authorized key for $SFTP_USER"
if [[ "$WA_DRY_RUN" == "1" ]]; then
  log "[dry-run] ssh $WA_SSH_LB 'grep AuthorizedKeysFile /etc/ssh/sshd_config.d/99-waralarm-sftp.conf'   (abort when the drop-in is the old one)"
  log "[dry-run] ssh $WA_SSH_LB 'sudo install -d -m 0755 -o root -g root $LB_AUTH_DIR && sudo tee $LB_AUTH_DIR/$SFTP_USER' < <public key with from=\"$WA_WEB02_IP\",restrict>"
  log "[dry-run] ssh $WA_SSH_LB 'sudo chmod 0644 ... && sudo sshd -t'"
else
  # shellcheck disable=SC2086
  ssh $WA_SSH_OPTS "$WA_SSH_LB" "grep -q 'AuthorizedKeysFile $LB_AUTH_DIR/%u' /etc/ssh/sshd_config.d/99-waralarm-sftp.conf" \
    || die "lb sshd drop-in has no AuthorizedKeysFile for $SFTP_USER (old version): run sync_config.sh lb and bring_up.sh egress, then retry"
  # shellcheck disable=SC2086
  ssh $WA_SSH_OPTS "$WA_SSH_LB" "sudo install -d -m 0755 -o root -g root $LB_AUTH_DIR && sudo tee $LB_AUTH_DIR/$SFTP_USER >/dev/null && sudo chown root:root $LB_AUTH_DIR/$SFTP_USER && sudo chmod 0644 $LB_AUTH_DIR/$SFTP_USER && sudo sshd -t" \
    < <(printf 'from="%s",restrict %s\n' "$WA_WEB02_IP" "$(cat "$PUB")")
  wa_ssh lb "sudo stat -c '%U:%G %a %n' $LB_AUTH_DIR $LB_AUTH_DIR/$SFTP_USER"
  wa_ssh lb "sudo stat -c '%U:%G %a %n' /var/backups/waralarm_jail /var/backups/waralarm_jail/incoming"
fi

# --- 3. web02: private key + known_hosts -------------------------------------------------------------------------
log "3/5 web02: install private key and known_hosts into $WEB02_SFTP_DIR (owner UID $CONTAINER_UID)"
if [[ "$WA_DRY_RUN" == "1" ]]; then
  log "[dry-run] ssh $WA_SSH_LB 'cat /etc/ssh/ssh_host_ed25519_key.pub'  -> known_hosts line '$WA_LB_PRIVATE_IP <host key>' (fingerprint logged)"
  log "[dry-run] ssh $WA_SSH_WEB02 'sudo install -d -m 0700 -o $CONTAINER_UID -g $CONTAINER_UID $WEB02_SFTP_DIR'"
  log "[dry-run] ssh $WA_SSH_WEB02 'umask 077; sudo tee $WEB02_SFTP_DIR/id_ed25519_backup' < $KEY_LABEL   (then chown $CONTAINER_UID, chmod 0600)"
  log "[dry-run] ssh $WA_SSH_WEB02 'sudo tee $WEB02_SFTP_DIR/known_hosts' < <known_hosts line>   (then chown $CONTAINER_UID, chmod 0600)"
else
  tmp="$(mktemp -d)"
  trap 'rm -rf "$tmp"' EXIT
  # shellcheck disable=SC2086
  ssh $WA_SSH_OPTS "$WA_SSH_LB" "cat /etc/ssh/ssh_host_ed25519_key.pub" > "$tmp/lb_host.pub"
  awk -v host="$WA_LB_PRIVATE_IP" 'NF >= 2 { print host, $1, $2 }' "$tmp/lb_host.pub" > "$tmp/known_hosts"
  [[ -s "$tmp/known_hosts" ]] || die "could not read the lb ed25519 host key"
  log "lb host key fingerprint: $(ssh-keygen -lf "$tmp/lb_host.pub")"
  wa_ssh web02 "sudo install -d -m 0700 -o $CONTAINER_UID -g $CONTAINER_UID $WEB02_SFTP_DIR"
  install_file() {  # install_file <local-src> <name>
    # shellcheck disable=SC2086
    ssh $WA_SSH_OPTS "$WA_SSH_WEB02" "umask 077; sudo tee $WEB02_SFTP_DIR/$2.tmp >/dev/null && sudo chown $CONTAINER_UID:$CONTAINER_UID $WEB02_SFTP_DIR/$2.tmp && sudo chmod 0600 $WEB02_SFTP_DIR/$2.tmp && sudo mv -f $WEB02_SFTP_DIR/$2.tmp $WEB02_SFTP_DIR/$2" < "$1"
  }
  install_file "$KEY" id_ed25519_backup
  install_file "$tmp/known_hosts" known_hosts
  wa_ssh web02 "sudo stat -c '%u:%g %a %n' $WEB02_SFTP_DIR $WEB02_SFTP_DIR/id_ed25519_backup $WEB02_SFTP_DIR/known_hosts"
  # the container reads the key as UID 10001: prove it can
  wa_ssh web02 "sudo setpriv --reuid=$CONTAINER_UID --regid=$CONTAINER_UID --clear-groups head -c 0 $WEB02_SFTP_DIR/id_ed25519_backup && echo 'UID $CONTAINER_UID can read the key'"
fi

# --- 4. UID consistency ------------------------------------------------------------------------------------------
log "4/5 check: UID of $SFTP_USER on the lb vs WAR_ALARM_BACKUP_SFTP_EXPECTED_UID in the web02 .env"
if [[ "$WA_DRY_RUN" == "1" ]]; then
  log "[dry-run] ssh $WA_SSH_LB 'id -u $SFTP_USER'; ssh $WA_SSH_WEB02 \"sed -n 's/^WAR_ALARM_BACKUP_SFTP_EXPECTED_UID=//p' $R/web02-data/.env\"  -> must be equal"
else
  # shellcheck disable=SC2086
  actual_uid="$(ssh $WA_SSH_OPTS "$WA_SSH_LB" "id -u $SFTP_USER" | tr -d '[:space:]')"
  # shellcheck disable=SC2086
  expected_uid="$(ssh $WA_SSH_OPTS "$WA_SSH_WEB02" "sed -nE 's/^WAR_ALARM_BACKUP_SFTP_EXPECTED_UID=(.*)\$/\\1/p' $R/web02-data/.env 2>/dev/null | tail -1" | tr -d '[:space:]"'"'")"
  log "lb UID of $SFTP_USER = $actual_uid; web02 .env WAR_ALARM_BACKUP_SFTP_EXPECTED_UID = ${expected_uid:-<not set>}"
  [[ -n "$expected_uid" ]] || die "web02 .env has no WAR_ALARM_BACKUP_SFTP_EXPECTED_UID: set it to $actual_uid in ~/.waralarm/env/web02.env and run push_env.sh web02"
  [[ "$expected_uid" == "$actual_uid" ]] || die "UID mismatch: set WAR_ALARM_BACKUP_SFTP_EXPECTED_UID=$actual_uid in ~/.waralarm/env/web02.env and run push_env.sh web02 (the uploader refuses files owned by another UID)"
fi

# --- 5. write/delete test ----------------------------------------------------------------------------------------
log "5/5 check: web02 -> lb sftp put / ls / rm on /incoming with the installed key"
SFTP_CMD="sudo sftp -b - -i $WEB02_SFTP_DIR/id_ed25519_backup -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=$WEB02_SFTP_DIR/known_hosts $SFTP_USER@$WA_LB_PRIVATE_IP"
if [[ "$WA_DRY_RUN" == "1" ]]; then
  log "[dry-run] ssh $WA_SSH_WEB02 '$SFTP_CMD' <<< 'put /etc/hostname /incoming/$PROBE_NAME; ls -ln /incoming/$PROBE_NAME; rm /incoming/$PROBE_NAME; ls -ln /incoming'"
  log "[dry-run] expected: the probe file is listed with uid == lb UID of $SFTP_USER, then removed (mode 0600 because of internal-sftp -u 0077)"
else
  # shellcheck disable=SC2086
  if ! printf 'put /etc/hostname /incoming/%s\nls -ln /incoming/%s\nrm /incoming/%s\nls -ln /incoming\n' "$PROBE_NAME" "$PROBE_NAME" "$PROBE_NAME" \
    | ssh $WA_SSH_OPTS "$WA_SSH_WEB02" "$SFTP_CMD"
  then
    die "sftp write/delete test failed - try on the lb: sudo journalctl -u ssh -n 30 --no-pager ; and check $LB_AUTH_DIR, the jail permissions printed in step 2 and ufw (22 from $WA_WEB02_IP)"
  fi
fi
log "[OK] backup SFTP ready: web02 can write to and delete from /incoming; next: scripts/deploy/bring_up.sh data app edge"

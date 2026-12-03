#!/usr/bin/env bash
# First login with the NCP administrator password, then switch the VM to key-only SSH.
#
#   scripts/deploy/get_root_password.sh <server_instance_no> lb      # once per VM (stores ~/.waralarm/root_pw/lb)
#   scripts/deploy/ssh_config.sh --add-include
#   scripts/deploy/harden_ssh.sh lb                                   # then web01, web02 (they hop through wa-lb)
#
# Steps (a lock-out is avoided by testing the key BEFORE password login is disabled):
#   1. ssh as root with the password from ~/.waralarm/root_pw/<host> (via SSH_ASKPASS, never on a command line)
#      -> remote/create_operator.sh: user ubuntu + operator public key + passwordless sudo
#   2. verify `ssh wa-<host> true` works with the key; abort otherwise (password login stays untouched)
#   3. sudo remote/harden_sshd.sh: PermitRootLogin no, PasswordAuthentication no (drop-in 00-waralarm-hardening.conf)
#   4. verify root password login is now refused
# The existing bootstrap-*.sh scripts do not touch sshd for the web VMs and only add the chroot-SFTP drop-in on the lb,
# so nothing here is duplicated there.
set -euo pipefail
# shellcheck source=lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

wa_parse_flags "$@"
HOST="${WA_ARGS[0]:-}"
wa_require_host "$HOST"
ALIAS="$(wa_host_alias "$HOST")"
OPS_KEY="${WA_OPS_KEY:-$HOME/.ssh/waralarm_ops_ed25519}"
PW_FILE="$WA_HOME/root_pw/$HOST"

wa_init_log "harden_ssh_${HOST}"
if [[ "$WA_DRY_RUN" == "1" ]]; then
  log "[dry-run] 1/4 ssh -o User=root (password from $(wa_tilde "$PW_FILE") via SSH_ASKPASS) $ALIAS 'PUBKEY=<$(wa_tilde "$OPS_KEY").pub> bash -s' < remote/create_operator.sh"
  log "[dry-run] 2/4 ssh $ALIAS true   (abort here if the key does not work)"
  wa_ssh_script "$HOST" "$WA_LIB_DIR/remote/harden_sshd.sh"
  log "[dry-run] 4/4 ssh -o User=root -o PreferredAuthentications=password $ALIAS true   (must be refused)"
  exit 0
fi

[[ -f "${OPS_KEY}.pub" ]] || die "operator public key missing: $(wa_tilde "$OPS_KEY").pub (create: ssh-keygen -t ed25519 -f $(wa_tilde "$OPS_KEY"))"
[[ -f "$PW_FILE" ]] || die "root password file missing: $(wa_tilde "$PW_FILE") (run get_root_password.sh first)"
PUBKEY="$(cat "${OPS_KEY}.pub")"

ASKPASS_DIR="$(mktemp -d)"
trap 'rm -rf "$ASKPASS_DIR"' EXIT
printf '#!/bin/sh\ncat "%s"\n' "$PW_FILE" > "$ASKPASS_DIR/askpass.sh"
chmod 700 "$ASKPASS_DIR/askpass.sh"

log "1/4 creating operator account via administrator password login"
SSH_ASKPASS="$ASKPASS_DIR/askpass.sh" SSH_ASKPASS_REQUIRE=force DISPLAY="${DISPLAY:-none}" \
  ssh -o User=root -o IdentitiesOnly=yes -o IdentityFile=/dev/null -o PubkeyAuthentication=no \
      -o PreferredAuthentications=password -o NumberOfPasswordPrompts=1 -o ConnectTimeout=20 \
      "$ALIAS" "OPS_USER=$(printf '%q' "$WA_SSH_USER") PUBKEY=$(printf '%q' "$PUBKEY") bash -s" \
      < "$WA_LIB_DIR/remote/create_operator.sh"

log "2/4 verifying key login"
# shellcheck disable=SC2086
if ! ssh $WA_SSH_OPTS "$ALIAS" true; then
  die "key login failed - password login was NOT disabled. Check ~/.ssh/config Include and the key path."
fi
log "key login OK"

log "3/4 disabling password and root login"
wa_ssh_script "$HOST" "$WA_LIB_DIR/remote/harden_sshd.sh"

log "4/4 verifying that the administrator password no longer works"
if SSH_ASKPASS="$ASKPASS_DIR/askpass.sh" SSH_ASKPASS_REQUIRE=force DISPLAY="${DISPLAY:-none}" \
   ssh -o User=root -o IdentityFile=/dev/null -o PubkeyAuthentication=no -o PreferredAuthentications=password \
       -o NumberOfPasswordPrompts=1 -o ConnectTimeout=15 "$ALIAS" true >/dev/null 2>&1; then
  die "root password login still works - inspect sshd -T on the VM"
fi
log "[OK] $HOST: key-only SSH (user $WA_SSH_USER), root/password login refused"

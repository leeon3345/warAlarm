#!/usr/bin/env bash
# Runs ON the VM as root (first login with the NCP administrator password).
# Creates the operator account, installs the operator public key and passwordless sudo. Idempotent.
# Inputs (env): PUBKEY (one public-key line, required), OPS_USER (default ubuntu).
set -euo pipefail
OPS_USER="${OPS_USER:-ubuntu}"
: "${PUBKEY:?PUBKEY is required}"
[[ "$PUBKEY" =~ ^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp[0-9]+)\  ]] || { echo "PUBKEY does not look like a public key" >&2; exit 1; }
[[ $EUID -eq 0 ]] || { echo "must run as root" >&2; exit 1; }

if ! id -u "$OPS_USER" >/dev/null 2>&1; then
  adduser --disabled-password --gecos "WarAlarm operator" "$OPS_USER"
fi
HOME_DIR="$(getent passwd "$OPS_USER" | cut -d: -f6)"
install -d -m 0700 -o "$OPS_USER" -g "$OPS_USER" "$HOME_DIR/.ssh"
touch "$HOME_DIR/.ssh/authorized_keys"
grep -qxF "$PUBKEY" "$HOME_DIR/.ssh/authorized_keys" || printf '%s\n' "$PUBKEY" >> "$HOME_DIR/.ssh/authorized_keys"
chown "$OPS_USER:$OPS_USER" "$HOME_DIR/.ssh/authorized_keys"
chmod 0600 "$HOME_DIR/.ssh/authorized_keys"

SUDOERS="/etc/sudoers.d/90-waralarm-ops"
printf '%s ALL=(ALL) NOPASSWD:ALL\n' "$OPS_USER" > "$SUDOERS.tmp"
chmod 0440 "$SUDOERS.tmp"
visudo -cf "$SUDOERS.tmp" >/dev/null
mv "$SUDOERS.tmp" "$SUDOERS"
echo "[info] sshd values BEFORE hardening (image defaults; record them in docs/DEPLOY_RUNBOOK.md s2):"
sshd -T 2>/dev/null | grep -E '^(permitrootlogin|passwordauthentication|pubkeyauthentication) ' || true
echo "[OK] operator '$OPS_USER' ready (key installed, sudo configured)."

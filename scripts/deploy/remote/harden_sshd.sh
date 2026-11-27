#!/usr/bin/env bash
# Runs ON the VM as root (via sudo, after key login was verified): key-only SSH, no direct root login.
# Written as a drop-in named 00-* so it wins over cloud-init's 50-* (sshd uses the FIRST value it sees for global
# options). The lb's chroot-SFTP drop-in (99-waralarm-sftp.conf, `Match User waralarm-backup`) is untouched.
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "must run as root" >&2; exit 1; }
CONF="/etc/ssh/sshd_config.d/00-waralarm-hardening.conf"
install -d -m 0755 /etc/ssh/sshd_config.d
cat > "$CONF.tmp" <<'CFG'
# Managed by scripts/deploy/harden_ssh.sh (T23)
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
CFG
chmod 0644 "$CONF.tmp"
mv "$CONF.tmp" "$CONF"
sshd -t
systemctl reload ssh 2>/dev/null || systemctl reload sshd
echo "[OK] sshd reloaded. Effective values:"
sshd -T 2>/dev/null | grep -E '^(permitrootlogin|passwordauthentication|kbdinteractiveauthentication|pubkeyauthentication) ' || true

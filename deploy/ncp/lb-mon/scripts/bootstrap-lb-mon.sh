#!/usr/bin/env bash
set -euo pipefail

# Bootstrap host hardening, SFTP Chroot jail, 10 GB CB1 mount, UFW, and DOCKER-USER on vm-lb-mon (10.30.1.10)

if [[ $EUID -ne 0 ]]; then
  echo "Run as root" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ADMIN_SSH_CIDR="${ADMIN_SSH_CIDR:?Set ADMIN_SSH_CIDR (never 0.0.0.0/0)}"
BACKUP_VOLUME_DEVICE="${BACKUP_VOLUME_DEVICE:-/dev/vdb}"
JAIL_ROOT="/var/backups/waralarm_jail"
INCOMING_DIR="$JAIL_ROOT/incoming"
RESTORE_DIR="$JAIL_ROOT/restore"
ARCHIVE_DIR="/var/backups/waralarm_archive"

if [[ "$ADMIN_SSH_CIDR" == "0.0.0.0/0" ]] || [[ "$ADMIN_SSH_CIDR" == "::/0" ]]; then
  echo "Refusing unrestricted ADMIN_SSH_CIDR=$ADMIN_SSH_CIDR" >&2
  exit 1
fi

# 1. Create dedicated non-login SFTP user & group
if ! getent group waralarm-backup >/dev/null; then
  groupadd --system waralarm-backup
fi
if ! id -u waralarm-backup >/dev/null 2>&1; then
  useradd --system --gid waralarm-backup --home-dir /nonexistent --shell /usr/sbin/nologin waralarm-backup
fi

# 2. Prepare 10 GB CB1 volume mount (/var/backups/waralarm_jail/incoming) with nodev,nosuid,noexec
mkdir -p "$JAIL_ROOT" "$INCOMING_DIR" "$RESTORE_DIR" "$ARCHIVE_DIR"
chown root:root "$JAIL_ROOT" "$ARCHIVE_DIR"
chmod 0755 "$JAIL_ROOT"
chmod 0700 "$ARCHIVE_DIR"

if ! blkid "$BACKUP_VOLUME_DEVICE" >/dev/null 2>&1; then
  mkfs.ext4 -m 1 -L waralarm_incoming "$BACKUP_VOLUME_DEVICE"
fi
UUID="$(blkid -s UUID -o value "$BACKUP_VOLUME_DEVICE")"
FSTAB_LINE="UUID=${UUID} ${INCOMING_DIR} ext4 defaults,nodev,nosuid,noexec 0 2"
if ! grep -q "$INCOMING_DIR" /etc/fstab; then
  echo "$FSTAB_LINE" >> /etc/fstab
fi
mountpoint -q "$INCOMING_DIR" || mount "$INCOMING_DIR"

chown waralarm-backup:waralarm-backup "$INCOMING_DIR"
chmod 0700 "$INCOMING_DIR"
chown root:waralarm-backup "$RESTORE_DIR"
chmod 0550 "$RESTORE_DIR"

# 3. Install OpenSSH chroot config and atomic archive scripts/timers
install -d -m 0755 -o root -g root /etc/ssh/waralarm_authorized_keys
install -m 0644 "$SCRIPT_DIR/sshd/99-waralarm-sftp.conf" /etc/ssh/sshd_config.d/99-waralarm-sftp.conf
sshd -t
systemctl reload ssh || systemctl reload sshd

install -m 0700 -o root -g root "$SCRIPT_DIR/scripts/waralarm-archive.sh" /usr/local/sbin/waralarm-archive.sh
install -m 0700 -o root -g root "$SCRIPT_DIR/scripts/waralarm-stage-restore.sh" /usr/local/sbin/waralarm-stage-restore.sh
install -m 0644 "$SCRIPT_DIR/systemd/waralarm-archive.service" /etc/systemd/system/waralarm-archive.service
install -m 0644 "$SCRIPT_DIR/systemd/waralarm-archive.timer" /etc/systemd/system/waralarm-archive.timer
systemctl daemon-reload
systemctl enable --now waralarm-archive.timer

# 4. Route apt external repositories via local tinyproxy while keeping repo.ncloud.com DIRECT
# (Note: external apt repos require tinyproxy container running; repo.ncloud.com works immediately)
install -m 0644 "$SCRIPT_DIR/apt/99waralarm-proxy" /etc/apt/apt.conf.d/99waralarm-proxy

# 5. UFW & DOCKER-USER firewall defense (prevent Docker from bypassing UFW, isolate lb_mon_internal
#    away from direct Internet egress, and block 169.254.0.0/16 IMDS proxy/container pivoting)
ufw --force reset
ufw default deny incoming
ufw default allow outgoing
ufw allow from "$ADMIN_SSH_CIDR" to any port 22 proto tcp comment "Admin SSH"
ufw allow 80/tcp comment "HTTP 301 redirect"
ufw allow 443/tcp comment "HTTPS TLS ingress"
ufw allow from 10.30.2.12 to any port 22 proto tcp comment "web02-data SFTP backup/restore"
ufw allow from 10.30.2.11 to any port 8888 proto tcp comment "web01 tinyproxy"
ufw allow from 10.30.2.12 to any port 8888 proto tcp comment "web02-data tinyproxy"
ufw --force enable

iptables -N DOCKER-USER 2>/dev/null || true
iptables -F DOCKER-USER
iptables -A DOCKER-USER -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
iptables -A DOCKER-USER -d 169.254.0.0/16 -j DROP
# Allow intra-bridge monitoring & SSH-tunneled userland-proxy access inside lb_mon_internal
iptables -A DOCKER-USER -s 172.30.10.0/24 -d 172.30.10.0/24 -j RETURN
iptables -A DOCKER-USER -p tcp --dport 9090 -j DROP
iptables -A DOCKER-USER -p tcp --dport 9093 -j DROP
iptables -A DOCKER-USER -p tcp --dport 3000 -j DROP
iptables -A DOCKER-USER -p tcp --dport 9100 -j DROP
# Allow tinyproxy callers (private VMs, lb_mon_internal alertmanager, and local host bridge gateway)
iptables -A DOCKER-USER -p tcp --dport 8888 -s 10.30.2.11 -j RETURN
iptables -A DOCKER-USER -p tcp --dport 8888 -s 10.30.2.12 -j RETURN
iptables -A DOCKER-USER -p tcp --dport 8888 -s 10.30.1.10 -j RETURN
iptables -A DOCKER-USER -p tcp --dport 8888 -s 172.30.10.0/24 -j RETURN
iptables -A DOCKER-USER -p tcp --dport 8888 -s 172.30.88.1/32 -j RETURN
iptables -A DOCKER-USER -p tcp --dport 8888 -j DROP
# tinyproxy_egress (172.30.88.0/24): block RFC1918 pivoting; allow outbound TCP 80/443 only
iptables -A DOCKER-USER -s 172.30.88.0/24 -d 10.0.0.0/8 -j DROP
iptables -A DOCKER-USER -s 172.30.88.0/24 -d 172.16.0.0/12 -j DROP
iptables -A DOCKER-USER -s 172.30.88.0/24 -d 192.168.0.0/16 -j DROP
iptables -A DOCKER-USER -s 172.30.88.0/24 -p tcp --dport 80 -j RETURN
iptables -A DOCKER-USER -s 172.30.88.0/24 -p tcp --dport 443 -j RETURN
iptables -A DOCKER-USER -s 172.30.88.0/24 -j DROP
# lb_mon_internal (172.30.10.0/24): block direct Internet egress; allow only VPC API/exporters & tinyproxy
iptables -A DOCKER-USER -s 172.30.10.0/24 -d 10.30.2.11 -p tcp --dport 8000 -j RETURN
iptables -A DOCKER-USER -s 172.30.10.0/24 -d 10.30.2.11 -p tcp --dport 9100 -j RETURN
iptables -A DOCKER-USER -s 172.30.10.0/24 -d 10.30.2.12 -p tcp --dport 8000 -j RETURN
iptables -A DOCKER-USER -s 172.30.10.0/24 -d 10.30.2.12 -p tcp --dport 9100 -j RETURN
iptables -A DOCKER-USER -s 172.30.10.0/24 -d 10.30.1.10 -p tcp --dport 8888 -j RETURN
iptables -A DOCKER-USER -s 172.30.10.0/24 -j DROP
iptables -A DOCKER-USER -j RETURN

# 6. nginx operator allowlist (T19). Files live in the already-mounted certs dir so docker-compose.yml is untouched.
#    admin_allow.conf        -> /admin, /docs, /openapi.json and mutating verbs
#    rate_limit_exempt.conf  -> sources never counted by limit_req (operator + optional k6 load generator)
NGINX_CERTS_DIR="${NGINX_CERTS_DIR:-/etc/waralarm/certs}"
LOADTEST_CIDR="${LOADTEST_CIDR:-}"
CIDR_RE='^[0-9a-fA-F:.]+(/[0-9]{1,3})?$'
for cidr in "$ADMIN_SSH_CIDR" "$LOADTEST_CIDR"; do
  if [[ -n "$cidr" ]] && ! [[ "$cidr" =~ $CIDR_RE ]]; then
    echo "Refusing malformed CIDR for nginx allowlist: $cidr" >&2
    exit 1
  fi
done
if [[ "$LOADTEST_CIDR" == "0.0.0.0/0" ]] || [[ "$LOADTEST_CIDR" == "::/0" ]]; then
  echo "Refusing unrestricted LOADTEST_CIDR=$LOADTEST_CIDR" >&2
  exit 1
fi
install -d -m 0755 "$NGINX_CERTS_DIR"
tmp_allow="$(mktemp)"; tmp_exempt="$(mktemp)"
printf 'allow %s;\n' "$ADMIN_SSH_CIDR" > "$tmp_allow"
printf '%s 1;\n' "$ADMIN_SSH_CIDR" > "$tmp_exempt"
if [[ -n "$LOADTEST_CIDR" ]]; then printf '%s 1;\n' "$LOADTEST_CIDR" >> "$tmp_exempt"; fi
install -m 0644 -o root -g root "$tmp_allow" "$NGINX_CERTS_DIR/admin_allow.conf"
install -m 0644 -o root -g root "$tmp_exempt" "$NGINX_CERTS_DIR/rate_limit_exempt.conf"
rm -f "$tmp_allow" "$tmp_exempt"
if docker ps --format '{{.Names}}' 2>/dev/null | grep -qx waralarm_lb_nginx; then
  docker exec waralarm_lb_nginx nginx -t && docker exec waralarm_lb_nginx nginx -s reload
fi

echo "[OK] vm-lb-mon bootstrap completed."

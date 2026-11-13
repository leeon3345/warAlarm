#!/usr/bin/env bash
set -euo pipefail

# Bootstrap apt proxy, UFW, and DOCKER-USER firewall on vm-web02-data (10.30.2.12)

if [[ $EUID -ne 0 ]]; then
  echo "Run as root" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

install -m 0644 "$SCRIPT_DIR/apt/99waralarm-proxy" /etc/apt/apt.conf.d/99waralarm-proxy
mkdir -p /etc/waralarm/sftp
chmod 0700 /etc/waralarm/sftp

ufw --force reset
ufw default deny incoming
ufw default allow outgoing
ufw allow from 10.30.1.10 to any port 22 proto tcp comment "Bastion SSH from lb-mon"
ufw allow from 10.30.1.10 to any port 8000 proto tcp comment "Nginx & Prometheus to api #2"
ufw allow from 10.30.1.10 to any port 9100 proto tcp comment "Prometheus to node_exporter"
ufw allow from 10.30.2.11 to any port 5432 proto tcp comment "PostgreSQL 16 access from web01 api #1"
ufw --force enable

# Enforce DOCKER-USER rules: drop link-local/IMDS (169.254.0.0/16) consistently across all VMs,
# permit intra-bridge container & local userland-proxy traffic (172.30.22.0/24), and lock ingress ports.
iptables -N DOCKER-USER 2>/dev/null || true
iptables -F DOCKER-USER
iptables -A DOCKER-USER -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
iptables -A DOCKER-USER -d 169.254.0.0/16 -j DROP
iptables -A DOCKER-USER -s 172.30.22.0/24 -d 172.30.22.0/24 -j RETURN
iptables -A DOCKER-USER -p tcp --dport 8000 -s 10.30.1.10 -j RETURN
iptables -A DOCKER-USER -p tcp --dport 8000 -j DROP
iptables -A DOCKER-USER -p tcp --dport 9100 -s 10.30.1.10 -j RETURN
iptables -A DOCKER-USER -p tcp --dport 9100 -j DROP
iptables -A DOCKER-USER -p tcp --dport 5432 -s 10.30.2.11 -j RETURN
iptables -A DOCKER-USER -p tcp --dport 5432 -s 10.30.2.12 -j RETURN
iptables -A DOCKER-USER -p tcp --dport 5432 -j DROP
iptables -A DOCKER-USER -j RETURN

echo "[OK] vm-web02-data bootstrap completed."

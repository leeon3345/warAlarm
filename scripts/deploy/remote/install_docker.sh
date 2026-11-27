#!/usr/bin/env bash
# Runs ON the VM as root: install Docker Engine + compose plugin from download.docker.com. Idempotent.
#
# Inputs (env):
#   HOST_KIND   lb | web          lb installs DIRECTLY (it owns the public IP and tinyproxy is not up yet);
#                                 web VMs go through the lb's tinyproxy (the only egress they have), so the lb must
#                                 already run `tinyproxy` (bring_up.sh egress).
#   HOST_DIR    deploy/ncp sub-directory (lb-mon | web01 | web02-data), to find the apt proxy file
#   OPS_USER    account added to the docker group (default ubuntu)
# Why here and not in bootstrap-*.sh: the bootstraps assume Docker already exists (the lb one only guards
# `docker ps`) and nothing installs it. docker.com / docker.io are in the tinyproxy allowlist.
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "must run as root" >&2; exit 1; }
HOST_KIND="${HOST_KIND:?HOST_KIND=lb|web}"
HOST_DIR="${HOST_DIR:?HOST_DIR required}"
OPS_USER="${OPS_USER:-ubuntu}"
ROOT="${WA_REMOTE_ROOT:-/opt/waralarm}"
PROXY_URL="http://10.30.1.10:8888"
NO_PROXY_LIST="127.0.0.1,localhost,10.30.1.10,10.30.2.11,10.30.2.12,169.254.169.254,repo.ncloud.com"

if docker compose version >/dev/null 2>&1 && systemctl is-active --quiet docker; then
  echo "[skip] docker already installed: $(docker --version)"
else
  APT_OPTS=()
  CURL_PROXY=()
  if [[ "$HOST_KIND" == "web" ]]; then
    # Private VMs: apt and curl must use the lb tinyproxy. bootstrap-*.sh installs the same file later (idempotent).
    install -m 0644 "$ROOT/deploy/ncp/$HOST_DIR/apt/99waralarm-proxy" /etc/apt/apt.conf.d/99waralarm-proxy
    CURL_PROXY=(-x "$PROXY_URL")
    curl -fsS --max-time 10 "${CURL_PROXY[@]}" -o /dev/null https://download.docker.com/linux/ubuntu/gpg \
      || { echo "cannot reach download.docker.com through tinyproxy: is 'bring_up.sh egress' done on the lb?" >&2; exit 1; }
  else
    APT_OPTS=(-o Acquire::http::Proxy=DIRECT -o Acquire::https::Proxy=DIRECT)
  fi
  export DEBIAN_FRONTEND=noninteractive
  apt-get "${APT_OPTS[@]}" update
  apt-get "${APT_OPTS[@]}" install -y ca-certificates curl gnupg
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL "${CURL_PROXY[@]}" https://download.docker.com/linux/ubuntu/gpg | gpg --dearmor --yes -o /etc/apt/keyrings/docker.gpg
  chmod a+r /etc/apt/keyrings/docker.gpg
  # shellcheck disable=SC1091
  . /etc/os-release
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" \
    > /etc/apt/sources.list.d/docker.list
  apt-get "${APT_OPTS[@]}" update
  apt-get "${APT_OPTS[@]}" install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi

if [[ "$HOST_KIND" == "web" ]]; then
  # The docker DAEMON pulls postgres/redis/exporter images; only the allowlisted proxy can reach the registries.
  install -d -m 0755 /etc/systemd/system/docker.service.d
  cat > /etc/systemd/system/docker.service.d/http-proxy.conf <<CFG
[Service]
Environment="HTTP_PROXY=${PROXY_URL}"
Environment="HTTPS_PROXY=${PROXY_URL}"
Environment="NO_PROXY=${NO_PROXY_LIST}"
CFG
  systemctl daemon-reload
  systemctl restart docker
fi
systemctl enable --now docker
id -nG "$OPS_USER" | tr ' ' '\n' | grep -qx docker || usermod -aG docker "$OPS_USER"
docker --version
docker compose version
echo "[OK] docker ready on $(hostname) ($HOST_KIND)"

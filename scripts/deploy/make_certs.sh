#!/usr/bin/env bash
# TLS certificate for the lb nginx (fullchain.pem / privkey.pem in /etc/waralarm/certs).
#
#   scripts/deploy/make_certs.sh [--force] [--dry-run]            # no domain: self-signed, SAN = lb public IP
#   scripts/deploy/make_certs.sh --domain example.com             # only prints the certbot procedure
#
# * Local files: ~/.waralarm/certs/{fullchain.pem,privkey.pem}. The lb IP comes from `terraform output` and is never
#   printed; an existing certificate is reused only while its SAN still contains the current IP (the IP changes after
#   `destroy` + `apply`).
# * Remote: /etc/waralarm/certs/fullchain.pem (644) and privkey.pem (600, root). Browsers will warn for a self-signed
#   certificate (use `curl -k` / `smoke_ncp.sh --insecure`); that is expected without a domain.
set -euo pipefail
# shellcheck source=lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

FORCE=0
DOMAIN=""
wa_parse_flags "$@"
prev=""
for a in ${WA_ARGS[@]+"${WA_ARGS[@]}"}; do
  case "$a" in
    --force) FORCE=1 ;;
    --domain) ;;
    -*) die "unknown flag: $a" ;;
    *) [[ "$prev" == "--domain" ]] && DOMAIN="$a" ;;
  esac
  prev="$a"
done
CERT_DIR="$WA_HOME/certs"
REMOTE_CERT_DIR="${NGINX_CERTS_DIR:-/etc/waralarm/certs}"

if [[ -n "$DOMAIN" ]]; then
  cat <<TXT
Domain mode ($DOMAIN): certbot is NOT run automatically. Procedure (manual, on your own judgement):
  1. Point the DNS A record of $DOMAIN to the lb public IP.
  2. On wa-lb use the standalone challenge on port 80, e.g.
       ssh wa-lb 'sudo apt-get install -y certbot && sudo certbot certonly --standalone -d $DOMAIN'
     (stop waralarm_lb_nginx briefly if it holds :80, then start it again)
  3. Copy /etc/letsencrypt/live/$DOMAIN/{fullchain,privkey}.pem to $REMOTE_CERT_DIR/ (privkey 600 root).
  4. docker exec waralarm_lb_nginx nginx -t && docker exec waralarm_lb_nginx nginx -s reload
Note: tinyproxy/ACG do not restrict lb egress to Let's Encrypt (lb has direct egress), so certbot works on the lb only.
TXT
  exit 0
fi

wa_init_log make_certs
if [[ "$WA_DRY_RUN" == "1" ]]; then
  log "[dry-run] would read lb_mon_public_ip from terraform output (not printed)"
  log "[dry-run] openssl req -x509 -newkey rsa:2048 -nodes -days 30 (SAN IP:<lb ip>, DNS:waralarm.local) -> $(wa_tilde "$CERT_DIR")"
else
  command -v openssl >/dev/null || die "openssl is required"
  wa_source_ncp_env
  LB_IP="${WA_LB_IP:-$(wa_tf_output lb_mon_public_ip)}"
  [[ "$LB_IP" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "lb public IP unavailable"
  umask 077
  mkdir -p "$CERT_DIR"
  if [[ "$FORCE" == "0" && -f "$CERT_DIR/fullchain.pem" && -f "$CERT_DIR/privkey.pem" ]] \
     && openssl x509 -in "$CERT_DIR/fullchain.pem" -noout -text | grep -q "IP Address:$LB_IP" \
     && openssl x509 -in "$CERT_DIR/fullchain.pem" -noout -checkend 86400 >/dev/null; then
    log "reusing existing certificate (SAN matches the current lb IP, valid > 1 day)"
  else
    cfg="$(mktemp)"
    trap 'rm -f "$cfg"' EXIT
    cat > "$cfg" <<CFG
[req]
distinguished_name = dn
x509_extensions = v3
prompt = no
[dn]
CN = waralarm
[v3]
subjectAltName = IP:${LB_IP},DNS:waralarm.local
basicConstraints = CA:FALSE
CFG
    openssl req -x509 -newkey rsa:2048 -nodes -days 30 -keyout "$CERT_DIR/privkey.pem" -out "$CERT_DIR/fullchain.pem" -config "$cfg" 2>/dev/null
    chmod 600 "$CERT_DIR/privkey.pem"
    chmod 644 "$CERT_DIR/fullchain.pem"
    log "generated self-signed certificate (30 days) in $(wa_tilde "$CERT_DIR")"
  fi
fi

wa_ssh lb "sudo install -d -m 0755 $REMOTE_CERT_DIR"
if [[ "$WA_DRY_RUN" == "1" ]]; then
  printf '[dry-run] ssh %s "sudo tee %s/fullchain.pem >/dev/null && sudo chmod 644 ..."  < %s/fullchain.pem\n' "$WA_SSH_LB" "$REMOTE_CERT_DIR" "$(wa_tilde "$CERT_DIR")"
  printf '[dry-run] ssh %s "sudo tee %s/privkey.pem >/dev/null && sudo chown root:root ... && sudo chmod 600 ..."  < %s/privkey.pem\n' "$WA_SSH_LB" "$REMOTE_CERT_DIR" "$(wa_tilde "$CERT_DIR")"
  exit 0
fi
# shellcheck disable=SC2086
ssh $WA_SSH_OPTS "$WA_SSH_LB" "sudo tee $REMOTE_CERT_DIR/fullchain.pem >/dev/null && sudo chmod 644 $REMOTE_CERT_DIR/fullchain.pem" < "$CERT_DIR/fullchain.pem"
# shellcheck disable=SC2086
ssh $WA_SSH_OPTS "$WA_SSH_LB" "sudo tee $REMOTE_CERT_DIR/privkey.pem >/dev/null && sudo chown root:root $REMOTE_CERT_DIR/privkey.pem && sudo chmod 600 $REMOTE_CERT_DIR/privkey.pem" < "$CERT_DIR/privkey.pem"
wa_ssh lb "sudo ls -l $REMOTE_CERT_DIR | awk '{print \$1, \$3, \$NF}'"
log "[OK] certificate installed on the lb"

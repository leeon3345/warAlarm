#!/usr/bin/env bash
# Fetch the NCP administrator (root) password of a server with its login key and store it in a 600 file.
#
#   source ~/.waralarm/ncp.env      # NCP_ACCESS_KEY / NCP_SECRET_KEY of the sub-account (read here automatically)
#   scripts/deploy/get_root_password.sh <server_instance_no> [label] [--dry-run]
#
# * label defaults to server_<no>; use lb | web01 | web02 so harden_ssh.sh finds it.
# * API: GET https://ncloud.apigw.ntruss.com/vserver/v2/getRootPassword (VPC), signature v2 (HMAC-SHA256).
#   Docs: https://api.ncloud-docs.com/docs/en/compute-vserver-server-getrootpassword
#         https://api.ncloud-docs.com/docs/common-ncpapi
# * Input: ~/.waralarm/ncp.env (keys), login key PEM (WA_LOGIN_KEY, default ~/.ssh/waralarm-login-2612.pem).
# * Output: ~/.waralarm/root_pw/<label> (dir 700, file 600). The password is NEVER printed.
# * The documented format of privateKey is the PEM text with line breaks written as "\n", URL-encoded. If NCP
#   answers with an authentication-key error, retry with WA_PK_NEWLINE=real (sends real line breaks, URL-encoded).
set -euo pipefail
# shellcheck source=lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

wa_parse_flags "$@"
SERVER_NO="${WA_ARGS[0]:-}"
LABEL="${WA_ARGS[1]:-server_${SERVER_NO}}"
[[ "$SERVER_NO" =~ ^[0-9]+$ ]] || die "usage: $0 <server_instance_no> [label] [--dry-run]"
[[ "$LABEL" =~ ^[A-Za-z0-9_.-]+$ ]] || die "label may only contain letters, digits, _ . -"
LOGIN_KEY="${WA_LOGIN_KEY:-$HOME/.ssh/waralarm-login-2612.pem}"
OUT_DIR="$WA_HOME/root_pw"
OUT_FILE="$OUT_DIR/$LABEL"
API_HOST="${NCP_API_HOST:-https://ncloud.apigw.ntruss.com}"

wa_init_log "get_root_password_${LABEL}"
if [[ "$WA_DRY_RUN" == "1" ]]; then
  log "[dry-run] would read keys from $WA_HOME/ncp.env and the login key $LOGIN_KEY"
  log "[dry-run] would GET ${API_HOST}/vserver/v2/getRootPassword?serverInstanceNo=${SERVER_NO}&privateKey=<url-encoded login key>&responseFormatType=json"
  log "[dry-run] would store the password in $OUT_FILE (mode 600); nothing is printed"
  exit 0
fi

wa_source_ncp_env
: "${NCP_ACCESS_KEY:?NCP_ACCESS_KEY missing in ncp.env}" "${NCP_SECRET_KEY:?NCP_SECRET_KEY missing in ncp.env}"
[[ -f "$LOGIN_KEY" ]] || die "login key not found: $LOGIN_KEY"
command -v python3 >/dev/null || die "python3 is required"

umask 077
mkdir -p "$OUT_DIR"
chmod 700 "$OUT_DIR"

# All secrets stay inside the python process (env -> request); only the password goes to the 600 file.
WA_LOGIN_KEY="$LOGIN_KEY" WA_SERVER_NO="$SERVER_NO" WA_API_HOST="$API_HOST" WA_OUT_FILE="$OUT_FILE" \
  python3 - <<'PY'
import base64, hashlib, hmac, json, os, sys, time
from urllib.parse import quote
from urllib.request import Request, urlopen
from urllib.error import HTTPError

access, secret = os.environ["NCP_ACCESS_KEY"], os.environ["NCP_SECRET_KEY"]
pem = open(os.environ["WA_LOGIN_KEY"], encoding="utf-8").read().strip()
if os.environ.get("WA_PK_NEWLINE", "escaped") == "real":
    pk = quote(pem, safe="")
else:
    pk = quote(pem.replace("\r\n", "\n").replace("\n", "\\n"), safe="")
path = "/vserver/v2/getRootPassword"
query = f"serverInstanceNo={os.environ['WA_SERVER_NO']}&privateKey={pk}&responseFormatType=json"
if os.environ.get("NCP_REGION_CODE"):
    query += f"&regionCode={quote(os.environ['NCP_REGION_CODE'])}"
uri = f"{path}?{query}"
ts = str(int(time.time() * 1000))
msg = f"GET {uri}\n{ts}\n{access}".encode()
sig = base64.b64encode(hmac.new(secret.encode(), msg, hashlib.sha256).digest()).decode()
req = Request(os.environ["WA_API_HOST"] + uri, headers={
    "x-ncp-apigw-timestamp": ts, "x-ncp-iam-access-key": access, "x-ncp-apigw-signature-v2": sig,
})
try:
    body = urlopen(req, timeout=30).read().decode()  # noqa: S310 - fixed https API host
except HTTPError as e:
    detail = e.read().decode(errors="replace")
    try:
        err = json.loads(detail).get("responseError", {})
        print(f"NCP API error: HTTP {e.code} returnCode={err.get('returnCode')} returnMessage={err.get('returnMessage')}")
    except ValueError:
        print(f"NCP API error: HTTP {e.code}")
    sys.exit(1)
resp = json.loads(body).get("getRootPasswordResponse", {})
if str(resp.get("returnCode")) != "0" or not resp.get("rootPassword"):
    print(f"NCP API returned returnCode={resp.get('returnCode')} returnMessage={resp.get('returnMessage')}")
    sys.exit(1)
fd = os.open(os.environ["WA_OUT_FILE"], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as fh:
    fh.write(resp["rootPassword"])
print("root password stored (not displayed)")
PY
chmod 600 "$OUT_FILE"
log "saved: $(wa_tilde "$OUT_FILE") (600). Next: scripts/deploy/harden_ssh.sh ${LABEL}"

# NCP 배포 당일 런북 (T23)

- **대상**: `terraform apply`로 VM 3대가 생긴 뒤 앱을 올리고 검증하기까지(최초 배포, 실측 당일)
- **원칙**: 체크박스를 위에서 아래로 실행한다. 각 단계에 명령, 기대 결과, 저장할 증거 파일을 적었다.
- **코드가 하는 일 / 사람이 하는 일**: 스크립트(`scripts/deploy/`)는 로컬에서만 검증했고(shellcheck, `--dry-run`, 단위 테스트, amd64 빌드) **실제 NCP에서는 아직 한 번도 실행하지 않았다.** 첫 실행에서 막히는 곳은 §5 장애 대응 표에 정리했다.
- **증거 위치**: `evidence/infra/deploy_<날짜>/`(스크립트가 자동 기록, 공인 IP·키·비밀번호는 마스킹), `evidence/infra/smoke_<날짜>.txt`
- 모든 스크립트는 `--dry-run`을 지원한다. 처음에는 `scripts/deploy/dryrun_all.sh`로 전체 흐름을 가짜 호스트 이름으로 훑어 보라.

## 1. 경로·이름 표준

| 항목 | 값 |
| :--- | :--- |
| VM 내 앱 경로 | `/opt/waralarm/` (`deploy/ncp/<lb-mon\|web01\|web02-data>/`, 이미지 tar는 `/opt/waralarm/images/`) |
| 호스트 인자 | `lb` = vm-lb-mon(공인 IP, 10.30.1.10), `web01` = 10.30.2.11, `web02` = vm-web02-data(10.30.2.12) |
| SSH 별칭 | `wa-lb`, `wa-web01`(ProxyJump `wa-lb`), `wa-web02`(ProxyJump `wa-lb`) — `ssh_config.sh`가 생성 |
| 로그인 계정 | 운영자 계정 `ubuntu`(키 인증). 최초 1회만 관리자 계정 `root` + 관리자 비밀번호 |
| 비밀 값 저장 | 레포 밖 `~/.waralarm/` (`ncp.env`, `env/<host>.env`, `certs/`, `root_pw/`) |

## 2. SSH 접속 방식 조사 결과 (T23 Step 2)

| 확인 항목 | 결과 | 근거 |
| :--- | :--- | :--- |
| 기본 접속 계정 | **`root`** (Linux는 `login as: root`). 문서에 Ubuntu 전용 계정(`ubuntu`)은 나오지 않는다 | [서버 접속(VPC)](https://guide.ncloud-docs.com/docs/server-access-vpc) · [영문](https://guide.ncloud-docs.com/docs/en/server-access-vpc) |
| 인증 방식 | **관리자 비밀번호** 로그인. 로그인 키(.pem)는 직접 SSH 키가 아니라 **관리자 비밀번호를 조회하는 데 쓴다** | 위 페이지 + [getRootPassword(VPC)](https://api.ncloud-docs.com/docs/en/compute-vserver-server-getrootpassword) |
| 비밀번호 조회 API | `GET https://ncloud.apigw.ntruss.com/vserver/v2/getRootPassword` — 입력 `serverInstanceNo`, `privateKey`(PEM, 개행은 `\n`, URL 인코딩), 선택 `regionCode`, `responseFormatType=json`. 응답 `getRootPasswordResponse.rootPassword`. 헤더 `x-ncp-apigw-timestamp`(epoch ms, 5분 이내), `x-ncp-iam-access-key`, `x-ncp-apigw-signature-v2` | 위 getRootPassword 문서 · [서명 v2](https://api.ncloud-docs.com/docs/common-ncpapi) |
| 서명 v2 | `HMAC-SHA256(secretKey, "GET <경로?쿼리>\n<timestamp>\n<accessKey>")`를 Base64 | 서명 v2 문서 |
| `ubuntu-24.04-base`(KVM) 이미지의 sshd 기본값(`PermitRootLogin`, `PasswordAuthentication`), 비루트 기본 계정 유무 | **문서에서 확인하지 못했다.** 사람이 첫 접속 때 `sudo sshd -T \| grep -E 'permitrootlogin\|passwordauthentication'`로 확인한다 | 미확인 |
| `terraform`의 user-data/init script | `terraform/main.tf`의 `ncloud_server`에는 `init_script`가 없고, 문서에서도 확인하지 못했다. 그래서 계정·키 설정을 첫 SSH 접속 때 스크립트로 한다 | 미확인 |

**설계 결론**: 서브 계정 키(`~/.waralarm/ncp.env`)와 로그인 키(`~/.ssh/waralarm-login-2612.pem`)로 비밀번호를 조회(`get_root_password.sh`) → root+비밀번호로 **1회** 접속해 운영자 계정 `ubuntu`와 공개키를 만들고(`harden_ssh.sh`) → 키 로그인을 확인한 뒤 `PasswordAuthentication no`, `PermitRootLogin no`를 적용한다. 기존 `bootstrap-*.sh`는 sshd를 건드리지 않으므로(lb의 chroot-SFTP 드롭인만 추가) 중복 구현이 아니다. `run_ncp_benchmark.sh`의 `SSH_USER` 기본값 `ubuntu`와도 맞는다.

**알려진 불확실성**: `privateKey`의 개행 표기. 문서는 "개행은 `\n`"이라고만 한다. `get_root_password.sh`는 기본으로 리터럴 `\n`을 보내고, 인증키 오류가 나면 `WA_PK_NEWLINE=real`로 다시 시도한다.

## 3. 사람이 미리 준비할 것

### 3.1 `~/.waralarm/ncp.env` (키 이름 — 이미 N1-b에서 쓴 것과 동일)
`NCP_ACCESS_KEY`, `NCP_SECRET_KEY`, `TF_VAR_ncloud_access_key`, `TF_VAR_ncloud_secret_key`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_ENDPOINT_URL_S3`, `AWS_REQUEST_CHECKSUM_CALCULATION`, `AWS_RESPONSE_CHECKSUM_VALIDATION`

### 3.2 `~/.waralarm/env/{lb,web01,web02}.env` (권한 600, 키 이름만)
`push_env.sh`는 `deploy/ncp/<host>/.env.example`의 **활성 키를 모두** 요구하고, 자리표시자(`<...>`, `placeholder`, `changeme`, 빈 값, 문서용 IP)가 남아 있으면 키 이름만 출력하고 중단한다. 아래는 예시 파일의 키 이름이다.

| 파일 | 필수 키 |
| :--- | :--- |
| `lb.env` | `NGINX_CERTS_DIR`, `GF_SECURITY_ADMIN_USER`, `GF_SECURITY_ADMIN_PASSWORD`, `ADMIN_SSH_CIDR`(k6 PC의 /32), `BACKUP_VOLUME_DEVICE` (선택: `LOADTEST_CIDR`, `NGINX_CONF_PATH`) |
| `web01.env` | `WAR_ALARM_ENVIRONMENT`, `WAR_ALARM_ADMIN_USERNAME`, **`WAR_ALARM_ADMIN_PASSWORD`**(예시에는 주석이지만 운영에서 필수), `WAR_ALARM_IMAGE`, `REDIS_PASSWORD`, `WAR_ALARM_DATABASE_URL`, `WAR_ALARM_TEST_DATABASE_URL`, `WAR_ALARM_REDIS_*`(캐시·URL·타임아웃), `WAR_ALARM_MAP_CACHE_TTL_SEC`, `HTTP(S)_PROXY`/`http(s)_proxy`, `NO_PROXY`/`no_proxy`, `WAR_ALARM_KODIS_DOMAIN`, `WAR_ALARM_KODIS_OBS_CODE`, `WAR_ALARM_AISSTREAM_SAMPLE_SECONDS` (선택: `WAR_ALARM_AISSTREAM_API_KEY` — web01 전용) |
| `web02.env` | web01의 항목 + `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, **`WAR_ALARM_BACKUP_MASTER_KEY`**(64자리 hex, 운영 필수), `WAR_ALARM_BACKUP_SFTP_*`(`ENABLED`, `HOST`, `PORT`, `USERNAME`, `KEY_PATH`, `KNOWN_HOSTS_PATH`, `REMOTE_ROOT`, **`EXPECTED_UID`**, 디스크 한도 3종), `WAR_ALARM_BACKUP_DIR`, `WAR_ALARM_LLM_ENABLED`, `WAR_ALARM_GEMINI_MODEL`, `WAR_ALARM_LLM_CACHE_DIR`, `WAR_ALARM_ALERT_CHANNELS`(`["discord"]`) (선택: `WAR_ALARM_GEMINI_API_KEY`, `WAR_ALARM_GFW_API_TOKEN`, `WAR_ALARM_DISCORD_WEBHOOK_URL` 등 디스코드 웹훅 — 아래 참조. AISStream 키는 넣지 않는다) |

- `WAR_ALARM_BACKUP_SFTP_EXPECTED_UID`는 **lb 부트스트랩 뒤에** 알 수 있다(`ssh wa-lb id -u waralarm-backup`). 그래서 §4 순서에서 web02용 env는 `bring_up.sh egress` 이후에 확정한다.
- **디스코드 알림 (`web02.env`)**: 예시 파일에는 `WAR_ALARM_ALERT_CHANNELS=["discord"]`가 활성이고, `WAR_ALARM_DISCORD_WEBHOOK_URL`은 주석(자리표시자)이다. 주석 키는 `push_env.sh`가 요구하지 않으므로 사람이 `web02.env`에 실제 값을 직접 넣어야 한다. 주제별 웹훅(`..._KOREA_SECURITY_`, `..._DISASTER_`, `..._HYBRID_`, `..._GLOBAL_WEBHOOK_URL`)을 쓰더라도 **기본 웹훅(`WAR_ALARM_DISCORD_WEBHOOK_URL`)을 비워 두면 안 된다.** 알림 라우팅은 주제 조건에 맞는 웹훅이 있을 때만 그쪽으로 보내고, 어느 조건에도 맞지 않으면 기본 `discord` 채널로 보낸다(`src/war_alarm/engine/service.py`의 채널 선택, `src/war_alarm/notifier/worker.py`의 어댑터 생성). 기본 웹훅이 없으면 이 어댑터 자체가 만들어지지 않아 **분야에 맞지 않는 알림이 발송에 실패**한다. 따라서 기본 웹훅에는 **안보(`KOREA_SECURITY`) 웹훅 URL을 재사용**한다. 웹훅 URL은 비밀 값이므로 문서·로그·증거에 남기지 않는다.
- **AISStream 키는 web01에만 넣는다**: `WAR_ALARM_AISSTREAM_API_KEY`는 `web01.env`에만 두고 `web02.env`에는 넣지 않는다. 실시간 AIS WebSocket은 API 컨테이너가 보유하고, 키가 없는 워커는 스냅샷 간격을 늘려 대신 기록하도록 코드가 짜여 있다(`src/war_alarm/worker.py`의 텔레메트리 스냅샷). 두 호스트에 같은 키를 넣으면 키 하나로 연결이 둘 생기는데, AISStream이 키당 동시 연결을 제한하는지는 확인하지 않았으므로 web01 한 곳으로 제한한다. 이미 증거 로그(`evidence/infra/deploy_20261201/push_env_web01.log`)에서도 이 키는 web01에만 있다.
- `WAR_ALARM_IMAGE`는 `ship_image.sh`가 안내하는 값(`war-alarm:<태그>`)으로 맞춘다.
- 로컬 사전 점검(원격 접속 없이): `scripts/deploy/push_env.sh <host> --check-only`

### 3.3 그 밖에
- 운영자 SSH 키: `ssh-keygen -t ed25519 -f ~/.ssh/waralarm_ops_ed25519` (비밀번호 구문 권장)
- 로그인 키 PEM: `~/.ssh/waralarm-login-2612.pem` (권한 600)
- `terraform/terraform.tfvars`, `terraform/backend.hcl`, `admin_ssh_cidr` = **k6를 돌릴 PC의 공인 IP /32**
- 도구: `terraform`, `docker`(buildx), `openssl`, `python3`, `curl`, `ssh`/`scp`/`tar`, (`k6`)

## 4. 당일 절차

### 1) 사전 확인
- [ ] NCP 콘솔: 크레딧·예산 알림 설정, 서브 계정 키 유효
- [ ] `source ~/.waralarm/ncp.env` 후 `env | grep -c '^NCP_\|^AWS_'`(개수만 확인, 값은 보지 않는다)
- [ ] `~/.waralarm/env/` 3개 파일 + `scripts/deploy/push_env.sh <host> --check-only` 3회 통과(web02는 UID 때문에 나중에 다시)
- [ ] 코드: `git checkout release-2026-12-rc2 && git status`(깨끗해야 함). 태그 해시가 `docs/REPORT.md` §3의 값과 같은지 확인
- [ ] `admin_ssh_cidr` = k6 PC 공인 IP: `curl -s https://api.ipify.org`(화면에 남기지 말 것)

### 2) 인프라 생성 (캡처)
```bash
cd terraform
terraform init -backend-config=backend.hcl
terraform plan -var-file=terraform.tfvars -out=waralarm.tfplan     # 사람이 검토: 생성 수(25), 공인 IP 1개
terraform apply waralarm.tfplan                                    # 시작/종료 시각 기록
```
- 기대: `Apply complete! Resources: 25 added`. 증거: 터미널 캡처(공인 IP 가림), 소요 시간

### 3) 재현성 증빙 (앱 배포 전에 하면 짧게 끝난다)
```bash
terraform destroy -var-file=terraform.tfvars      # 소요 시간 기록
terraform plan -var-file=terraform.tfvars -out=waralarm.tfplan && terraform apply waralarm.tfplan   # 소요 시간 기록
```
- 증거: 두 번째 apply 결과와 두 번의 소요 시간 → `docs/REPORT.md` §3.2 `[실측 대기]`
- VM이 새로 만들어졌으므로 `~/.ssh/known_hosts.waralarm`과 `~/.waralarm/root_pw/*`는 다시 만든다(4번이 처리)

### 4) SSH 설정과 접속 확인
```bash
cd terraform
terraform output lb_mon_instance_no web01_instance_no web02_data_instance_no   # 인스턴스 번호 3개(비밀 아님)
cd ..
scripts/deploy/get_root_password.sh <lb_no>    lb     # ~/.waralarm/root_pw/lb (600), 화면에 비밀번호는 안 나온다
scripts/deploy/get_root_password.sh <web01_no> web01
scripts/deploy/get_root_password.sh <web02_no> web02
scripts/deploy/ssh_config.sh --add-include                                      # ~/.ssh/config.d/waralarm 생성
scripts/deploy/harden_ssh.sh lb                                                 # 키 로그인 확인 후 비밀번호 로그인 차단
scripts/deploy/harden_ssh.sh web01
scripts/deploy/harden_ssh.sh web02
ssh wa-lb hostname && ssh wa-web01 hostname && ssh wa-web02 hostname            # IP 대신 호스트 이름만 확인
```
- 기대: 각 `harden_ssh.sh` 끝에 `[OK] <host>: key-only SSH`, 마지막 줄 3개에 `vm-lb-mon`, `vm-web01`, `vm-web02-data`
- 증거: `evidence/infra/deploy_<날짜>/{get_root_password_*,harden_ssh_*}.log`
- 막히면 §5. `harden_ssh_*.log`의 `sshd values BEFORE hardening`(이미지 기본값)와 `Effective values`(적용 후)를 보고 §2의 "미확인" 항목을 채운다.

### 5) 배포 (순서가 중요하다)
> 문서의 "web02 → web01 → lb"와 다르다. 사설 VM은 lb의 tinyproxy로만 외부에 나가므로 Docker 설치와 이미지 pull을 하려면 **lb의 egress가 먼저** 떠 있어야 한다.

```bash
for h in lb web01 web02; do scripts/deploy/sync_config.sh $h; done      # deploy/ncp/<dir> → /opt/waralarm (.env 제외)
scripts/deploy/push_env.sh lb
scripts/deploy/make_certs.sh                                            # 도메인 없으면 자체서명(SAN=lb IP)
scripts/deploy/bring_up.sh egress                                       # lb: Docker, bootstrap, tinyproxy + 프록시 동작 확인
ssh wa-lb id -u waralarm-backup                                         # → web02.env의 WAR_ALARM_BACKUP_SFTP_EXPECTED_UID
scripts/deploy/push_env.sh web01 && scripts/deploy/push_env.sh web02
scripts/deploy/bring_up.sh docker                                       # web02, web01: Docker(프록시 경유)
scripts/deploy/ship_image.sh release-2026-12-rc2                        # amd64 빌드 → scp → sha256 → docker load
#   안내된 WAR_ALARM_IMAGE=war-alarm:release-2026-12-rc2 를 web01.env/web02.env에 반영했다면 push_env.sh를 다시 실행
scripts/deploy/bring_up.sh data app edge                                # web02 → web01 → lb(nginx+모니터링)
```
- 기대(단계별): lb `tinyproxy forwards allowlisted HTTPS` → `docker --version` 3대 → `sha256sum: OK`, `architecture amd64` → web02 `db healthy`, `migrate exited 0`, `healthy: .../health/ready` → web01 `healthy` → lb `nginx -t` OK, `healthy: https://127.0.0.1/health/live`
- 증거: `evidence/infra/deploy_<날짜>/bring_up_*.log`, `compose_ps_<host>_<phase>.txt`; 실패 시 `fail_<host>_<서비스>.log`(마지막 100줄, 마스킹)
- **이미 알고 있는 한계**: 백업 SFTP 키 배치(`/etc/waralarm/sftp/id_ed25519_backup`, `known_hosts`, lb `waralarm-backup`의 `authorized_keys`)는 스크립트가 없다. 백업·복구 드릴(7번) 전에 수동으로 한다.

### 6) 스모크와 화면 확인
```bash
scripts/deploy/smoke_ncp.sh https://<lb 공인 IP 또는 도메인> --insecure    # 자체서명이면 --insecure
scripts/deploy/post_deploy.sh                                            # recheck-corrections dry-run(적용은 사람이 결정), 출처 시드 수
```
- 기대: 표의 모든 행 PASS(`/health/*`, `/api/v1/incidents`, `/api/v1/map/incidents`, `/about` = 200, `Referrer-Policy: strict-origin-when-cross-origin`), 잠금 증빙에서 비운영자 출처 403
- 증거: `evidence/infra/smoke_<날짜>.txt`, `evidence/infra/deploy_<날짜>/recheck_corrections_dryrun_168h.txt`
- [ ] 브라우저로 상황판 확인: 지도 타일(403 안내 이미지가 아닌 실제 지도), KPI, `/about`. **캡처에서 공인 IP 가림.** (자체서명 경고는 예상된 동작)

### 7) 실측
- [ ] `scripts/loadtest/run_ncp_benchmark.sh baseline` → `cache_on` → `failover` (환경변수는 스크립트 `--help` 참고: `BASE_URL`, `LB_MON_SSH`, `REMOTE_REPO_DIR=/opt/waralarm`; `SSH_USER=ubuntu`는 기본값 그대로 맞다. 점프 호스트는 `PROXY_JUMP=ubuntu@<lb>`)
- [ ] 백업·복구 드릴 (`wiki/OPERATIONS.md` §4, §6의 절차. SFTP 키 배치 후)
- [ ] `scripts/evidence_rate_limit.sh`: **예외 해제 → 측정 → 반드시 원복**(스크립트 머리말의 3단계). k6 전에 원복하지 않으면 k6가 429를 받는다

### 8) 시나리오
- [ ] `scenarios/S1_*.md`, `scenarios/S4_*.md` 양식대로 실행하고 증거를 `evidence/scenarios/`에 저장 (T22 Step 3에서 만든 양식)

### 9) 비용 확인
- [ ] NCP 콘솔 이용 요금 화면 캡처 → `docs/REPORT.md` §8의 `[실측 대기]`

### 10) 종료
- [ ] `evidence/` 정리, 이미지에서 IP·키·계정이 보이는지 사람이 확인
- [ ] `terraform destroy -var-file=terraform.tfvars` 후 콘솔에서 서버·공인 IP·블록 스토리지 잔존 확인(과금 중단)
- [ ] 서브 계정 키 사용 중지 또는 삭제 계획 수립, `~/.waralarm/root_pw/*` 삭제(`rm -P`/`shred`), `~/.ssh/known_hosts.waralarm` 초기화

## 5. 장애 대응 표 (자주 막히는 곳)

| 증상 | 가능한 원인 | 확인 명령 | 조치 |
| :--- | :--- | :--- | :--- |
| `get_root_password.sh`가 `NCP API error ... returnCode=24001`(인증키 오류) | 로그인 키가 서버에 연결된 키와 다름 / `privateKey` 개행 표기 | `terraform output login_key_name`, PEM 파일 첫 줄이 `-----BEGIN` 인지 | 키 이름 일치 확인 → `WA_PK_NEWLINE=real`로 재시도 |
| 같은 API가 `HTTP 401/403`, 서명 오류 | 서브 계정 키 권한, 시계 오차(5분) | `date -u`, 콘솔 API 권한 | 시간 동기화, 키 권한 확인 |
| `harden_ssh.sh` 1/4에서 `Permission denied` | 이미지가 root 비밀번호 로그인을 막음(§2의 "미확인" 항목) | `ssh -v -o User=root ...`는 비밀번호를 쓰지 않도록 주의. NCP 콘솔 "서버 접속(VNC/콘솔)" | 콘솔로 접속해 `sshd -T`를 확인하고 계정·키를 수동 설정 후 2/4부터 진행 |
| `harden_ssh.sh web01`이 jump 단계에서 실패 | `harden_ssh.sh lb`를 아직 안 함(점프는 키 로그인) | `ssh wa-lb hostname` | lb부터 처리 |
| `ssh wa-lb`가 `Host key verification failed` | destroy/apply 후 호스트 키 변경 | — | `ssh_config.sh`를 다시 실행(known_hosts 초기화) |
| `bring_up.sh docker`가 `cannot reach download.docker.com through tinyproxy` | tinyproxy 미기동/allowlist, `10.30.1.10:8888` 방화벽 | `ssh wa-lb 'sudo docker compose -f /opt/waralarm/deploy/ncp/lb-mon/docker-compose.yml ps tinyproxy'`, `ssh wa-lb 'sudo docker logs waralarm_tinyproxy --tail 50'` | `bring_up.sh egress` 재실행, `tinyproxy/allowlist.txt`에 `docker.com`, `docker.io`가 있는지 확인(현재 있음) |
| tinyproxy가 막음(403/Filtered) | 도메인이 allowlist(55개 규칙)에 없음 | `ssh wa-lb 'sudo docker logs waralarm_tinyproxy --tail 100'` | 필요한 도메인만 `allowlist.txt`에 추가 → `sync_config.sh lb` → `docker restart waralarm_tinyproxy` |
| `docker pull`이 사설 VM에서 실패 | dockerd 프록시 드롭인 누락 | `ssh wa-web02 'systemctl show docker -p Environment'` | `bring_up.sh docker` 재실행 |
| `ship_image.sh`가 `HEAD is not tag` | 태그 체크아웃 아님 / 작업 트리 더러움 | `git describe --exact-match --tags`, `git status` | 태그로 체크아웃. (로컬 시험만 `--no-git-check`) |
| `exec format error`로 컨테이너가 죽음 | arm64 이미지가 올라감 | `ssh wa-web01 'sudo docker image inspect <img> --format {{.Architecture}}'` | `ship_image.sh`는 amd64가 아니면 중단한다. 다른 경로로 만든 이미지를 쓰지 않는다 |
| `push_env.sh`가 MISSING / PLACEHOLDER 출력 | env 파일에 키 누락·자리표시자 | 출력된 **키 이름**만 보고 `~/.waralarm/env/<host>.env` 수정 | 채운 뒤 `--check-only`로 재확인 |
| migrate 실패(`migrate`가 0이 아님) | DB URL/비밀번호 불일치, DB 미기동 | `ssh wa-web02 'cd /opt/waralarm/deploy/ncp/web02-data && sudo docker compose logs --tail 100 migrate db'`, `.env`의 `WAR_ALARM_DATABASE_URL`과 `POSTGRES_PASSWORD`가 같은 값인지 | env 수정 → `push_env.sh web02` → `bring_up.sh data` |
| api가 `/health/ready` 503 | DB 미연결, Redis(web01) 접근 불가 | `curl -s http://10.30.2.12:8000/health/ready`(VM 안에서), `ufw status` | web01 redis 기동 확인, `WAR_ALARM_REDIS_URL`의 비밀번호 확인(Redis는 fail-open이라 503 원인은 보통 DB) |
| web01 api가 DB에 못 붙음 | web02의 5432가 web01 IP만 허용(UFW/DOCKER-USER) | `ssh wa-web02 'sudo ufw status'` | `bootstrap-web02-data.sh`가 끝났는지, `WAR_ALARM_DATABASE_URL` 호스트가 `10.30.2.12`인지 |
| nginx 기동 실패 / `bring_up.sh edge`가 `admin_allow.conf` 없음을 보고 | lb 부트스트랩 미실행 | `ssh wa-lb 'ls -l /etc/waralarm/certs'` | `bring_up.sh egress`(부트스트랩 포함) 실행 |
| nginx가 인증서 오류 | `fullchain.pem`/`privkey.pem` 없음·권한 | 같은 명령 | `make_certs.sh` 재실행 |
| 지도 타일 403(OSM 정책 안내 이미지) | `Referrer-Policy` 헤더가 너무 엄격하거나 누락 | `curl -skI https://<lb>/about \| grep -i referrer`(`smoke_ncp.sh`가 확인) | 값은 `strict-origin-when-cross-origin`이어야 한다(T21). nginx에서 덮어쓰고 있지 않은지 확인 |
| k6가 429를 받음 | k6 PC가 `rate_limit_exempt.conf`에 없음 / 레이트리밋 증빙 후 원복 안 함 | `ssh wa-lb 'cat /etc/waralarm/certs/rate_limit_exempt.conf'` | `lb.env`의 `LOADTEST_CIDR`을 넣고 `bootstrap-lb-mon.sh` 재실행(또는 해당 줄 복구) 후 nginx reload |
| `smoke_ncp.sh`의 잠금 증빙이 401/403이 아님 | 관리자 PC IP가 `admin_allow.conf`에 포함되어 있음(정상일 수 있음) | 스크립트 표의 "Expected" 열 | 비운영자 네트워크에서 다시 실행 |

## 6. 예상 소요 시간 (첫 실행, 현재 추정치)

| 구간 | 예상 |
| :--- | :--- |
| 1) 사전 확인 | 15분 |
| 2) plan + apply | 10~15분 |
| 3) destroy + 재apply (재현성) | 15~25분 |
| 4) SSH 설정(3대) | 15분 |
| 5) 배포(동기화, env, 인증서, Docker 설치 3대, 이미지 144 MB 전송 2대, 기동) | 40~60분 |
| 6) 스모크와 화면 확인 | 15분 |
| 합계(7~10 제외) | 약 2~2.5시간 |
| 7) 실측(k6 baseline/cache_on/failover, 백업·복구 드릴, 레이트리밋) | 2~3시간(스크립트 기본값 기준) |

위 값은 **측정이 아니라 추정**이다. 첫 실행 후 실제 소요 시간으로 이 표를 갱신한다.

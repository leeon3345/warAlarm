# NCP 배포 당일 런북 (T23)

> 배포 전에 쓴 절차서다. 2026-12-06 ~ 07 NCP에서 이 절차대로 실행을 마쳤다(총 약 3.9시간, `measure.sh bench` 345 s). 실측 결과와 해석은 [`REPORT.md`](REPORT.md)가 기준이고, 아래 "아직 실행하지 않았다"·"추정" 같은 문구는 작성 당시 상태 그대로 둔다.

## 0. 간단 경로 (T27: 원커맨드 래퍼 `scripts/deploy/go.sh`)

배포 당일 사람이 치는 명령은 **단계별 1개**다. 사람이 하는 일은 `go.sh <단계>` 실행, `yes` 확인, 화면 녹화, 화면 캡처뿐이다. 래퍼는 아래 §4의 명령을 순서대로 실행하고, 실패하면 막힌 하위 단계와 §5의 해당 행 제목을 보여 준 뒤 멈춘다.

```bash
git checkout release-2026-12-rc4
scripts/deploy/go.sh preflight
scripts/deploy/go.sh infra
scripts/deploy/go.sh app
scripts/deploy/go.sh measure
scripts/deploy/go.sh s1 && scripts/deploy/go.sh s4
# (NCP 요금 화면 캡처)
scripts/deploy/go.sh collect
scripts/deploy/go.sh down
git checkout main   # → evidence 커밋
```

| 단계 | 하는 일 (요약) | 사람이 하는 것 | 녹화 (런북 🎥) |
| :--- | :--- | :--- | :--- |
| `preflight` | 도구, `ncp.env` 키 개수, env 파일 3개, 태그·깨끗함, 이 PC 공인 IP ↔ `admin_ssh_cidr`·`LOADTEST_CIDR`·`lb.env`의 `ADMIN_SSH_CIDR`(12-11 추가), backend. 실패 항목을 한꺼번에 보고 | 불일치 항목 수정 | — |
| `infra` | init → plan(추가 수 요약) → `yes` → apply → "재현성 destroy→apply?" `yes` → destroy(terraform 자체 확인) → plan → apply. 소요 시간 자동 기록 | `yes` 2~3번 | `02_인프라` |
| `app` | §4의 4)~6): root 비번, SSH, 강화, 동기화, env, 인증서, egress, **백업 SFTP UID 자동 기입**, 이미지(태그 자동), 기동, smoke(`--insecure` 자동), post_deploy | 대기, 브라우저 확인 | `01_서비스소개`(smoke부터) |
| `measure` | bench → backup → drill → ratelimit. `measure <항목>`으로 하나만 | 대기 | `04_성능`, `07_백업복구`, `03_보안` |
| `s1` | 전 smoke → 장애 주입·복구(오늘 bench의 failover 결과가 있으면 **재사용**, `--fresh`로 강제 재실행) → nginx upstream 로그·Prometheus 데이터 → 타임라인 → 후 smoke | Prometheus 캡처 3장 | `05_S1` |
| `s4` | 임시 clone에서 더미 키 → gitleaks 탐지 → clone 삭제, web02 컨테이너 curl 3줄 + tinyproxy 차단 로그, 단계별 시각 | 대기 | `06_S4` |
| `collect` | 새 증거의 마스킹 점검(공인 IPv4, 키, 웹훅, 개인 키, 홈 경로). 하나라도 있으면 `파일:줄`과 마스킹된 값만 출력하고 실패 | 결과 확인 후 커밋 | — |
| `down` | `terraform destroy`(terraform 자체 확인) → 소요 시간 → 콘솔 확인 체크리스트·정리 안내 | `yes`, 콘솔 확인 | `08_정리` |

- 각 단계는 시작할 때 `🎥 지금 녹화 시작: NN_이름`을 크게 출력한다(번호는 아래 🎥 [n/8]과 같다).
- 모든 단계는 `--dry-run`을 지원한다(NCP·SSH 호출 없음). **`scripts/deploy/go.sh <단계> --dry-run`으로 먼저 훑어 보라.**
- 로그는 마스킹되어 `evidence/infra/deploy_<날짜>/go_<단계>.log`에 남고, 하위 단계별 시작·끝 시각(UTC·KST)과 소요 초는 같은 폴더의 `timing.tsv`에 쌓인다. REPORT §3.2의 destroy·재apply 소요 시간은 `infra`가 마지막에 출력한다.
- 실패하면 `go.sh <단계> --from <하위단계>`로 이어서 실행한다(완료 표시는 같은 폴더의 `.go_state`). 하위 단계 목록은 `go.sh <단계> --list`. 자정을 넘기면 `WA_DATE=<yyyymmdd>`로 폴더를 고정한다.
- **래퍼가 하지 않는 것**: 콘솔 크레딧·예산 확인, 디스코드 웹훅 값 입력(§3.2), 지도·KPI 눈으로 확인, 화면 녹화·캡처, 요금 화면 캡처, 증거 커밋, 서브 계정 키 폐기. `ship_image.sh`의 깨끗함 검사는 `evidence/` 아래 untracked 파일을 무시한다(§4의 4)~5)가 만드는 로그 때문).

아래 §1 이후는 **세부 절차(막힐 때 참조)**다. 래퍼가 실행하는 명령과 같다.

- **대상**: `terraform apply`로 VM 3대가 생긴 뒤 앱을 올리고 검증하기까지(최초 배포, 실측 당일)
- **원칙**: 체크박스를 위에서 아래로 실행한다. 각 단계에 명령, 기대 결과, 저장할 증거 파일을 적었다.
- **코드가 하는 일 / 사람이 하는 일**: 스크립트(`scripts/deploy/`)는 로컬에서만 검증했고(shellcheck, `--dry-run`, 단위 테스트, amd64 빌드) **실제 NCP에서는 아직 한 번도 실행하지 않았다.** 첫 실행에서 막히는 곳은 §5 장애 대응 표에 정리했다.
- **증거 위치**: `evidence/infra/deploy_<날짜>/`(스크립트가 자동 기록, 공인 IP·키·비밀번호는 마스킹), `evidence/infra/smoke_<날짜>.txt`
- 모든 스크립트는 `--dry-run`을 지원한다. 처음에는 `scripts/deploy/dryrun_all.sh`로 전체 흐름을 가짜 호스트 이름으로 훑어 보라.
- 아래 §1~§6은 `go.sh`가 부르는 개별 스크립트의 세부 설명이다. 래퍼가 막혔을 때 어느 명령에서 무엇을 확인해야 하는지 찾는 용도로 쓴다.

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
| `web02.env` | web01의 항목 + `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, **`WAR_ALARM_BACKUP_MASTER_KEY`**(64자리 hex, 운영 필수), `WAR_ALARM_BACKUP_SFTP_*`(`ENABLED`, `HOST`, `PORT`, `USERNAME`, `KEY_PATH`, `KNOWN_HOSTS_PATH`, `REMOTE_ROOT`, **`EXPECTED_UID`**, 디스크 한도 3종), `WAR_ALARM_BACKUP_DIR`, **`DRILL_POSTGRES_PASSWORD`**, **`WAR_ALARM_RESTORE_DRILL_DATABASE_URL`**, **`WAR_ALARM_RESTORE_DRILL_ADMIN_URL`**(복구 드릴 DB, T26), `WAR_ALARM_LLM_ENABLED`, `WAR_ALARM_GEMINI_MODEL`, `WAR_ALARM_LLM_CACHE_DIR`, `WAR_ALARM_ALERT_CHANNELS`(`["discord"]`) (선택: `WAR_ALARM_GEMINI_API_KEY`, `WAR_ALARM_GFW_API_TOKEN`, `WAR_ALARM_DISCORD_WEBHOOK_URL` 등 디스코드 웹훅 — 아래 참조. AISStream 키는 넣지 않는다) |

- `WAR_ALARM_BACKUP_SFTP_EXPECTED_UID`는 **lb 부트스트랩 뒤에** 알 수 있다(`ssh wa-lb id -u waralarm-backup`). 그래서 §4 순서에서 web02용 env는 `bring_up.sh egress` 이후에 확정한다.
- **디스코드 알림 (`web02.env`)**: 예시 파일에는 `WAR_ALARM_ALERT_CHANNELS=["discord"]`가 활성이고, `WAR_ALARM_DISCORD_WEBHOOK_URL`은 주석(자리표시자)이다. 주석 키는 `push_env.sh`가 요구하지 않으므로 사람이 `web02.env`에 실제 값을 직접 넣어야 한다. 주제별 웹훅(`..._KOREA_SECURITY_`, `..._DISASTER_`, `..._HYBRID_`, `..._GLOBAL_WEBHOOK_URL`)을 쓰더라도 **기본 웹훅(`WAR_ALARM_DISCORD_WEBHOOK_URL`)을 비워 두면 안 된다.** 알림 라우팅은 주제 조건에 맞는 웹훅이 있을 때만 그쪽으로 보내고, 어느 조건에도 맞지 않으면 기본 `discord` 채널로 보낸다(`src/war_alarm/engine/service.py`의 채널 선택, `src/war_alarm/notifier/worker.py`의 어댑터 생성). 기본 웹훅이 없으면 이 어댑터 자체가 만들어지지 않아 **분야에 맞지 않는 알림이 발송에 실패**한다. 따라서 기본 웹훅에는 **안보(`KOREA_SECURITY`) 웹훅 URL을 재사용**한다. 웹훅 URL은 비밀 값이므로 문서·로그·증거에 남기지 않는다.
- **AISStream 키는 web01에만 넣는다**: `WAR_ALARM_AISSTREAM_API_KEY`는 `web01.env`에만 두고 `web02.env`에는 넣지 않는다. 실시간 AIS WebSocket은 API 컨테이너가 보유하고, 키가 없는 워커는 스냅샷 간격을 늘려 대신 기록하도록 코드가 짜여 있다(`src/war_alarm/worker.py`의 텔레메트리 스냅샷). 두 호스트에 같은 키를 넣으면 키 하나로 연결이 둘 생기는데, AISStream이 키당 동시 연결을 제한하는지는 확인하지 않았으므로 web01 한 곳으로 제한한다. 이미 증거 로그(`evidence/infra/deploy_20261201/push_env_web01.log`)에서도 이 키는 web01에만 있다.
- **복구 드릴 DB (`web02.env`, T26)**: `DRILL_POSTGRES_PASSWORD`와 두 URL(`..._DATABASE_URL`, `..._ADMIN_URL`)이 새 필수 키다. 값 형식은 `postgresql+psycopg://war_alarm:<드릴 비밀번호>@db-drill:5432/war_alarm_drill_test`(`ADMIN_URL`은 끝이 `/postgres`)이며 호스트 `db-drill`은 compose 서비스(프로파일 `drill`)다. **드릴 비밀번호는 운영 DB(`POSTGRES_PASSWORD`)와 다른 값**으로 하고 세 곳(`DRILL_POSTGRES_PASSWORD`, 두 URL)에 같은 값을 넣는다. 사용자 이름 `war_alarm`은 바꾸지 않는다(앱의 카탈로그 감사 SQL이 이 롤 이름을 고정으로 확인하고, 드릴 클러스터에 `war_alarm` 데이터베이스가 있으면 운영 클러스터로 오인돼 거부된다). 운영 DB 사용자(`POSTGRES_USER`)도 `war_alarm`으로 맞추기를 권장한다(다른 이름은 시험하지 못했다). 두 클러스터의 `system_identifier`는 `measure.sh drill`이 실행할 때 각 DB에서 읽어 넘기므로 `.env`에 넣지 않는다.
- `WAR_ALARM_IMAGE`는 `ship_image.sh`가 안내하는 값(`war-alarm:<태그>`)으로 맞춘다.
- 로컬 사전 점검(원격 접속 없이): `scripts/deploy/push_env.sh <host> --check-only`

### 3.3 그 밖에
- 운영자 SSH 키: `ssh-keygen -t ed25519 -f ~/.ssh/waralarm_ops_ed25519` (비밀번호 구문 권장)
- 로그인 키 PEM: `~/.ssh/waralarm-login-2612.pem` (권한 600)
- `terraform/terraform.tfvars`, `terraform/backend.hcl`, `admin_ssh_cidr` = **k6를 돌릴 PC의 공인 IP /32**
- 도구: `terraform`, `docker`(buildx), `openssl`, `python3`, `curl`, `ssh`/`scp`/`tar`, (`k6`)

## 4. 당일 절차 (세부 절차, 막힐 때 참조 — 평소에는 §0의 `go.sh`)

### 1) 사전 확인
- [ ] NCP 콘솔: 크레딧·예산 알림 설정, 서브 계정 키 유효
- [ ] `source ~/.waralarm/ncp.env` 후 `env | grep -c '^NCP_\|^AWS_'`(개수만 확인, 값은 보지 않는다)
- [ ] `~/.waralarm/env/` 3개 파일 + `scripts/deploy/push_env.sh <host> --check-only` 3회 통과(web02는 UID 때문에 나중에 다시)
- [ ] 코드: `git checkout release-2026-12-rc4 && git status`(깨끗해야 함). 태그 해시가 `docs/REPORT.md` §3의 값과 같은지 확인
- [ ] `admin_ssh_cidr` = k6 PC 공인 IP: `curl -s https://api.ipify.org`(화면에 남기지 말 것)

### 2) 인프라 생성 (캡처)
```bash
cd terraform
terraform init -backend-config=backend.hcl
terraform plan -var-file=terraform.tfvars -out=waralarm.tfplan     # 사람이 검토: 생성 수(25), 공인 IP 1개
terraform apply waralarm.tfplan                                    # 시작/종료 시각 기록
```
- 기대: `Apply complete! Resources: 25 added`. 증거: 터미널 캡처(공인 IP 가림), 소요 시간
- 🎥 [2/8] **인프라** — 화면: NCP 콘솔의 서버 3대·VPC 목록과 `terraform apply` 결과(`Resources: 25 added`)를 나란히 / 가릴 것: 공인 IP, 액세스·시크릿 키, 서브 계정 ID, `terraform.tfvars`·`backend.hcl` 내용

### 3) 재현성 증빙 (앱 배포 전에 하면 짧게 끝난다)
```bash
terraform destroy -var-file=terraform.tfvars      # 소요 시간 기록
terraform plan -var-file=terraform.tfvars -out=waralarm.tfplan && terraform apply waralarm.tfplan   # 소요 시간 기록
```
- 증거: 두 번째 apply 결과와 두 번의 소요 시간 → `docs/REPORT.md` §3.2 (2026-12-07 반영 완료)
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
scripts/deploy/setup_backup_sftp.sh                                     # 백업 SFTP 키 배치 + /incoming 쓰기·삭제 시험 (lb 부트스트랩 이후, web02 앱 기동 전)
scripts/deploy/bring_up.sh docker                                       # web02, web01: Docker(프록시 경유)
scripts/deploy/ship_image.sh release-2026-12-rc4                        # amd64 빌드 → scp → sha256 → docker load
#   안내된 WAR_ALARM_IMAGE=war-alarm:release-2026-12-rc4 를 web01.env/web02.env에 반영했다면 push_env.sh를 다시 실행
scripts/deploy/bring_up.sh data app edge                                # web02 → web01 → lb(nginx+모니터링)
```
- 기대(단계별): lb `tinyproxy forwards allowlisted HTTPS` → `setup_backup_sftp.sh` 5단계 끝 `[OK] backup SFTP ready`(로그에 `put`/`ls -ln`/`rm`과 lb `waralarm-backup`의 UID) → `docker --version` 3대 → `sha256sum: OK`, `architecture amd64` → web02 `db healthy`, `migrate exited 0`, `healthy: .../health/ready` → web01 `healthy` → lb `nginx -t` OK, `healthy: https://127.0.0.1/health/live`
- 증거: `evidence/infra/deploy_<날짜>/bring_up_*.log`, `setup_backup_sftp.log`(키 **지문**만 기록), `compose_ps_<host>_<phase>.txt`; 실패 시 `fail_<host>_<서비스>.log`(마지막 100줄, 마스킹)
- **백업 SFTP 키 배치(T26)**: `setup_backup_sftp.sh`가 lb의 `/etc/ssh/waralarm_authorized_keys/waralarm-backup`(`from="10.30.2.12",restrict`)과 web02의 `/etc/waralarm/sftp/id_ed25519_backup`·`known_hosts`(소유자 UID 10001, 600)를 만든다. lb의 호스트 키는 trust-on-first-use 스캔이 아니라 lb에서 직접 읽는다. `waralarm-backup` 계정은 홈이 `/nonexistent`라 기본 `~/.ssh/authorized_keys`로는 로그인할 수 없었으므로(실제 sshd로 확인) lb의 sshd 드롭인에 `AuthorizedKeysFile`을 추가했다. `sync_config.sh lb` 뒤 `bring_up.sh egress`로 이 드롭인이 반영돼 있어야 하며, 오래된 버전이면 스크립트가 중단한다. 키 쌍은 레포 밖 `~/.waralarm/sftp/`에 만든다.

### 6) 스모크와 화면 확인
```bash
scripts/deploy/smoke_ncp.sh https://<lb 공인 IP 또는 도메인> --insecure    # 자체서명이면 --insecure
scripts/deploy/post_deploy.sh                                            # recheck-corrections dry-run(적용은 사람이 결정), 출처 시드 수
```
- 기대: 표의 모든 행 PASS(`/health/*`, `/api/v1/incidents`, `/api/v1/map/incidents`, `/about` = 200, `Referrer-Policy: strict-origin-when-cross-origin`), 잠금 증빙에서 비운영자 출처 403
- 증거: `evidence/infra/smoke_<날짜>.txt`, `evidence/infra/deploy_<날짜>/recheck_corrections_dryrun_168h.txt`
- 🎥 [1/8] **서비스 소개** — 화면: 브라우저에서 상황판(지도·KPI)과 `/about`을 차례로 보이고 옆에 `smoke_ncp.sh` 표 / 가릴 것: 주소창의 공인 IP(도메인이 없으면 주소창을 잘라 촬영), 북마크·확장 프로그램, 자체서명 경고 화면의 상세 정보
- 🎥 [3/8] **보안** — 화면: `smoke_ncp.sh`의 잠금 증빙(비운영자 401/403)과 `ssh wa-lb 'sudo ufw status numbered'`, 이어서 `measure.sh ratelimit`의 429 표 / 가릴 것: 공인 IP, `admin_allow.conf`의 관리자 IP, 인증서 개인키
- [ ] 브라우저로 상황판 확인: 지도 타일(403 안내 이미지가 아닌 실제 지도), KPI, `/about`. **캡처에서 공인 IP 가림.** (자체서명 경고는 예상된 동작)

### 7) 실측 (`scripts/deploy/measure.sh`: 환경변수를 손으로 조합하지 않는다)
```bash
scripts/deploy/measure.sh bench       # k6 baseline → cache_on → failover (run_ncp_benchmark.sh all)
scripts/deploy/measure.sh backup      # web02 백업 잡 + lb에 세트가 도착했는지 확인
scripts/deploy/measure.sh drill       # 드릴 DB 기동 → restore_drill(RTO) → 행 수 대조 → 드릴 DB 삭제
scripts/deploy/measure.sh ratelimit   # 예외 줄 해제 → 200/429 분포 → 원복(체크섬 확인)
```
- 각 명령은 `--dry-run`을 지원한다. 순서는 `backup` → `drill`(드릴은 최신 백업을 쓴다)이고, `bench`는 시작 전에 이 PC가 lb의 `rate_limit_exempt.conf`에 있는지 확인해 없으면 중단한다(429 오염 방지). `ratelimit`은 그 줄을 잠시 껐다가 되돌리므로 `bench` 뒤에 하는 것을 권장한다. 먼저 했다면 `RESTORE=OK`가 찍혔는지 확인한다.
- `bench`: `BASE_URL`은 `terraform output`에서 읽고(화면에 IP를 찍지 않는다) SSH는 `wa-lb`/`wa-web01`/`wa-web02` 별칭과 `PROXY_JUMP=none`, `REMOTE_REPO_DIR=/opt/waralarm`, 인증서가 자체서명이면 `INSECURE_SKIP_TLS_VERIFY=true`(자동 판별)로 넘긴다. 별칭을 쓰는 이유는 `ssh ubuntu@<IP>`가 `known_hosts.waralarm` 설정을 타지 않아 BatchMode에서 호스트 키 확인으로 멈추기 때문이다. 이 PC의 공인 IP는 `https://checkip.amazonaws.com`에서 조회한다(이 PC의 주소만 조회. 건너뛰려면 `K6_PC_IP=<ip>`).
- 기대 출력: `bench` — `this PC is rate-limit exempt on the lb: OK` → 모드별 k6 요약 → `[OK] benchmark finished` / `backup` — `BACKUP_JOB_EXIT=0`, `BACKUP_ID=...`, `LB_COPY: ... .enc`·`.meta.json`(lb `incoming/` 또는 15분 주기 아카이브), `[OK] backup ... is on the lb` / `drill` — `DRILL_JOB_EXIT=0`, `ROWCOUNT_RESULT=PASS`, `CLEANUP=OK`, 요약의 `RTO_SECONDS`·`RPO_DATA_SECONDS`·`RPO_BOUND_SECONDS`, `[OK] drill passed` / `ratelimit` — 상태 코드 표, `RESULT: rate limit engaged (429 observed).`, `RESTORE=OK`
- 증거(IP는 `x.x.x.x`로 마스킹): `evidence/measure/{bench,backup,drill,ratelimit}_<날짜>.txt`(같은 날 재실행하면 `_HHMMSS`가 붙는다), 콘솔 로그 `evidence/infra/deploy_<날짜>/measure_<항목>.log`. bench의 세부 파일은 `run_ncp_benchmark.sh`가 `evidence/`에 만든다.
- **RPO·RTO 산정 방식**(`drill_*.txt` 머리말에도 적힌다): **RTO** = `orchestrator --job restore_drill`의 소요 시간(임시 드릴 DB 생성 → 복호화·`pg_restore` → SHA-256·카탈로그·권한 감사 → 드릴 DB 삭제). 드릴 PostgreSQL 기동 시간은 따로 적는다(`DRILL_DB_START_SECONDS`). 리포트의 RTO는 둘을 더한 종단 시간이다(2026-12-07 실측: 기동 6.7 s + 복원 잡 1.6 s = **8.3 s**). VM 전손 복구는 여기에 VM·스택 재구성 시간이 더해진다(`wiki/OPERATIONS.md` §4). **RPO(데이터)** = 드릴 시작 − 최신 백업의 `created_at_utc`. **RPO(상한)** = max(백업 주기 21600초, RPO 데이터): 백업 직전에 장애가 나면 한 주기만큼의 행을 잃으므로 상한은 주기 이상이다. 보고서에는 둘을 구분해서 쓴다.
- **드릴이 하는 일과 하지 않는 일**: 최신 백업을 web02 로컬 볼륨(`backup_data`)에서 별도 클러스터(`db-drill`)로 복원해 검증한다. lb에서 내려받아 복원하는 경로(`python -m war_alarm.cli backup fetch-sftp`, lb에서 `waralarm-stage-restore.sh` 선행)는 자동화하지 않았다. lb 쪽 보관은 `measure.sh backup`의 `LB_COPY`로 확인한다. 행 수 대조는 "복원본 ≤ 운영 DB 현재 행 수"를 판정하고(운영 DB는 백업 뒤에도 쌓이므로 차이는 백업 이후 행 수) 표로 남긴다. 복원본이 더 크거나 테이블이 없으면 FAIL이다.
- 드릴이 실패해도 `measure-drill.sh`의 EXIT trap이 드릴 DB 컨테이너와 볼륨을 지운다. 앱의 안전장치(별도 서버, `system_identifier` 불일치, 운영 DB 이름 부재, `war_alarm_drill_` 접두사)가 거부하면 `FATAL:` 메시지가 그대로 출력된다(§5 표).
- 🎥 [4/8] **성능** — 화면: 왼쪽에 `measure.sh bench` 진행, 오른쪽에 Grafana(부하 구간의 RPS·p95) / 가릴 것: 공인 IP, Grafana 관리자 비밀번호, 주소창의 IP
- 🎥 [7/8] **백업·복구** — 화면: 왼쪽 터미널에서 `measure.sh backup`과 `drill`, 오른쪽에 `drill_*.txt` 요약(RTO·RPO·행 수 표) / 가릴 것: 공인 IP, `~/.waralarm/` 파일 내용, 비밀번호·키·`DATABASE_URL`

### 8) 시나리오
- [ ] `scenarios/S1_*.md`, `scenarios/S4_*.md` 양식대로 실행하고 증거를 `evidence/scenarios/`에 저장 (T22 Step 3에서 만든 양식)
- 🎥 [5/8] **S1** — 화면: 왼쪽 시나리오 문서의 단계 체크리스트, 오른쪽 상황판과 Grafana(전후 지표) / 가릴 것: 공인 IP, 관리자 계정·비밀번호 입력 장면, 웹훅 URL
- 🎥 [6/8] **S4** — 화면: 같은 배치에 장애 주입 터미널 추가, 복구 시각이 보이게 / 가릴 것: 공인 IP, `docker exec`로 출력되는 환경변수, 웹훅 URL

### 9) 비용 확인
- [ ] NCP 콘솔 이용 요금 화면 캡처 → `docs/REPORT.md` §8 (2026-12-07 반영 완료)

### 10) 종료
- 🎥 [8/8] **정리** — 화면: `terraform destroy` 완료 메시지와 콘솔의 서버·공인 IP·블록 스토리지 목록이 비어 있는 화면 / 가릴 것: 공인 IP(삭제 전 화면), 계정 이메일·서브 계정 키 화면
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
| `setup_backup_sftp.sh`가 `lb sshd drop-in has no AuthorizedKeysFile` | lb에 오래된 sshd 드롭인이 있음(`sync_config.sh lb` 전) | `ssh wa-lb 'cat /etc/ssh/sshd_config.d/99-waralarm-sftp.conf'` | `sync_config.sh lb` → `bring_up.sh egress` 후 재실행 |
| `setup_backup_sftp.sh`의 `UID mismatch` 또는 `.env has no ..._EXPECTED_UID` | web02.env의 `WAR_ALARM_BACKUP_SFTP_EXPECTED_UID`가 lb의 `waralarm-backup` UID와 다름(업로더는 다른 UID 소유 파일을 거부) | 스크립트가 출력하는 두 UID | 출력된 값으로 `~/.waralarm/env/web02.env` 수정 → `push_env.sh web02` → 재실행 |
| 5단계 sftp가 `Permission denied (publickey)` | `AuthorizedKeysFile` 경로·권한(파일은 root:root 644, 디렉터리 755), `from=` 조건(출발지가 10.30.2.12가 아님), UFW 22 | `ssh wa-lb 'sudo journalctl -u ssh -n 30 --no-pager'`, 2단계에 출력된 권한 | 권한을 위 값으로, 출발지가 web02인지 확인 |
| `measure.sh drill`이 `FATAL: ... system identifier ... not configured` / `matches the operational cluster` / `hosts operational/protected database(s)` | 드릴 DB가 운영 클러스터와 같거나(포트 5432를 가리킴) 드릴 클러스터에 `war_alarm` 데이터베이스가 있음 | `ssh wa-web02 'cd /opt/waralarm/deploy/ncp/web02-data && sudo docker compose --profile drill ps'`, `.env`의 두 URL 호스트가 `db-drill`인지 | URL을 `db-drill:5432`로, `POSTGRES_DB`를 건드리지 않은 compose 그대로 사용 |
| `measure.sh drill`이 `Catalog privilege audit failed` | 복원본에 필수 테이블·시퀀스가 없거나 롤 `war_alarm` 권한 불일치 | 출력의 `tables_ok/seqs_ok/schema_ok` | 최신 백업이 마이그레이션 `head` 이후인지(`alembic_version`), 드릴 사용자가 `war_alarm`인지 확인 |
| `measure.sh ratelimit` 끝에 `RESTORE FAILED` 큰 경고 | 원복 중 SSH·nginx 오류 | 경고 상자의 명령 | 경고에 적힌 `sed`와 `nginx -s reload`를 lb에서 실행. **k6 전에 반드시 해결** |

## 6. 예상 소요 시간 (첫 실행, 현재 추정치)

| 구간 | 예상 |
| :--- | :--- |
| 1) 사전 확인 | 15분 |
| 2) plan + apply | 10~15분 |
| 3) destroy + 재apply (재현성) | 15~25분 |
| 4) SSH 설정(3대) | 15분 |
| 5) 배포(동기화, env, 인증서, Docker 설치 3대, 이미지 144 MB 전송 2대, 기동) | 40~60분 |
| 5-a) 백업 SFTP 키 배치(`setup_backup_sftp.sh`) | 5~10분 |
| 6) 스모크와 화면 확인 | 15분 |
| 합계(7~10 제외) | 약 2~2.7시간 |
| 7-a) `measure.sh bench`(k6 baseline/cache_on/failover) | 2~3시간(스크립트 기본값 기준) |
| 7-b) `measure.sh backup` + `drill` | 10~20분(추정: 백업 1~3분, lb 도착 확인 최대 2분, 드릴 DB 기동·복원 2회·삭제 5~10분) |
| 7-c) `measure.sh ratelimit` | 5분 |

위 값은 **측정이 아니라 추정**이다. 첫 실행 후 실제 소요 시간으로 이 표를 갱신한다.

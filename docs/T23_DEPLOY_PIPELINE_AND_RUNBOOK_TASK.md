# T23 Task: NCP 배포 파이프라인 스크립트 + 배포 당일 런북

- **작성일**: 2026-11-26
- **시작 조건**: T22 Step 1(`release-2026-12-rc1` 태그)이 끝난 뒤. T22 Step 2~4(문서 작업)와는 병렬로 진행해도 된다.
- **목적**: `terraform apply`로 VM이 생긴 다음 **앱을 올리고 띄우는 과정**을 스크립트와 런북으로 만든다. 배포 당일 사람이 순서대로 실행만 하면 되게 한다.
- **현재 빈틈 (2026-11-26 점검)**
  - compose는 `war-alarm:latest` 이미지를 쓰는데, 이미지를 어디서 빌드해 VM에 어떻게 넣는지 정의가 없다.
  - 경로가 서로 다르다. `run_ncp_benchmark.sh`는 `/opt/waralarm`, `wiki/OPERATIONS.md`의 복구 런북은 `/home/ubuntu/warAlarm`(git clone)을 쓴다.
  - 사설 VM은 tinyproxy allowlist(55개 규칙)로만 외부에 나간다. VM에서 직접 빌드하면 막힐 위험이 크다(apt pgdg 저장소 등).
  - 운영자 맥은 Apple Silicon(arm64), VM은 x86_64다. 맥에서 그냥 빌드한 이미지는 VM에서 돌지 않는다.
  - SSH 접속 방식(계정, 키 인증 여부)이 문서화돼 있지 않다. NCP 서버는 로그인 키로 **관리자 비밀번호를 조회**하는 방식이 기본일 수 있다.
  - `.tflock` 잠금 검증 절차(OPERATIONS §6.3)의 `terraform console` 방식이 실제로는 잠금을 잡지 않았다(아래 Step 1).
- **절대 하지 말 것**
  - 실제 NCP 환경에 접속하거나 명령을 실행하지 않는다. 스크립트 작성과 로컬 검증만 한다. 실행은 사람이 한다.
  - `terraform apply`/`destroy`를 실행하지 않는다.
  - 실제 키, 비밀번호, IP를 파일에 쓰지 않는다. 모든 비밀 값은 레포 밖 `~/.waralarm/`에서 읽는다.
  - main 병합은 사람이 승인한 뒤에만 한다(브랜치 `claude/t23-deploy-pipeline`).

---

## Step 1. 원격 상태 잠금 검증 절차 수정 (30분)

### 실측 결과 (2026-11-26, 사용자 실행)
- 터미널 1에서 `terraform console -var-file=terraform.tfvars`를 열어 둔 상태에서, 터미널 2의 `aws s3 ls .../ncp/prod/` 결과에 `.tflock`가 **없었다.**
- 같은 상태에서 `terraform plan`이 **차단되지 않고 정상 완료됐다**(Plan: 25 to add).
- 결론: 이 절차로는 잠금을 검증할 수 없다. NCP의 잠금 미지원인지, console이 잠금을 잡지 않는 것인지 구분되지 않았다.

### To-Do
- [ ] `wiki/OPERATIONS.md` §6.3의 5~7번을 **apply 승인 대기 방식**으로 바꾼다.
  - 터미널 1: `terraform apply -var-file=terraform.tfvars`를 실행하고 `Enter a value:` 프롬프트에서 **멈춘다. 절대 yes를 입력하지 않는다.** apply는 승인 대기 중에 잠금을 잡고 있다.
  - 터미널 2: `aws s3 ls`로 `.tflock` 존재를 확인하고, `terraform plan`이 `Error acquiring the state lock`으로 막히는지 본다.
  - 터미널 1에서 **`no`**를 입력해 종료한다. 자원은 생성되지 않는다. 그 뒤 `.tflock`가 사라지고 plan이 정상 동작하는지 확인한다.
  - 경고 문구를 굵게 넣는다: "yes를 입력하면 실제 자원이 생성되고 과금이 시작된다."
- [ ] 이 방식으로도 `.tflock`가 생기지 않거나 plan이 막히지 않으면 **NCP Object Storage가 조건부 쓰기(`If-None-Match`)를 지원하지 않는 것**으로 본다. 대응은 사람이 결정한다. 문서에는 두 선택지와 장단점만 적는다.
  - (a) `use_lockfile` 유지 + "단일 운영자, CI `concurrency` 직렬화로 보완"을 알려진 한계로 기록
  - (b) 다른 잠금 수단 검토
  - 어느 쪽이든 `use_lockfile = true`를 임의로 지우지 않는다.
- [ ] REPORT §3.1에 "console 방식 검증 실패 → 절차 수정" 경위를 한 줄로 남긴다(⑥ AI 오류 사례 후보: AI가 작성한 검증 절차가 실제로는 잠금을 잡지 않음). `ai-log.md`에도 1건 추가한다.

---

## Step 2. SSH 접속 방식 확정 (조사 + 스크립트, 1h)

- [ ] NCP 공식 문서와 terraform-provider-ncloud 문서로 다음을 확인하고 런북에 근거 링크와 함께 적는다.
  - `ubuntu-24.04-base`(KVM) 이미지의 기본 SSH 계정과 인증 방식(로그인 키로 관리자 비밀번호 조회 방식인지, 키 인증인지)
  - 관리자 비밀번호 조회 API(`getRootPassword` 등)와 필요한 입력(로그인 키 비공개키)
- [ ] 비밀번호 방식이면 `scripts/deploy/get_root_password.sh <server_instance_no>`를 만든다.
  - 입력: `~/.waralarm/ncp.env`의 서브 계정 키, `~/.ssh/waralarm-login-2612.pem`
  - NCP API Gateway 서명 v2로 호출한다. 결과 비밀번호는 **화면에 출력하지 않고** macOS 키체인(`security add-generic-password`)이나 `~/.waralarm/root_pw/<host>`(권한 600)에 저장한다.
- [ ] 첫 접속 후 **키 인증으로 전환**하는 단계를 bootstrap에 넣거나 별도 스크립트 `harden_ssh.sh`로 만든다.
  - 운영자 공개키를 `authorized_keys`에 등록
  - `PasswordAuthentication no`, root 직접 로그인 제한(정책은 기존 bootstrap과 충돌하지 않게)
  - 이미 bootstrap에 있으면 중복 구현하지 않는다.
- [ ] `scripts/deploy/ssh_config.sh`: `terraform output`(`lb_mon_public_ip` 등)으로 `~/.ssh/config.d/waralarm` 블록을 생성한다.
  - 호스트 별칭: `wa-lb`(공인 IP), `wa-web01`(10.30.2.11, `ProxyJump wa-lb`), `wa-web02`(10.30.2.12, `ProxyJump wa-lb`)
  - IP는 화면에 출력하지 않는다. `ssh wa-web01 hostname`으로 확인하라고 안내만 한다.

---

## Step 3. 배포 스크립트 (`scripts/deploy/`, 3~4h)

공통 규칙: `set -euo pipefail`, 실행마다 `--dry-run` 지원(실행할 명령만 출력), 모든 출력은 `evidence/infra/deploy_<날짜>/`에 로그로 저장, 비밀 값은 마스킹.

- [ ] **`ship_image.sh <git-tag>`**
  - 현재 체크아웃이 해당 태그이고 작업 트리가 깨끗한지 확인한다.
  - `docker buildx build --platform linux/amd64 -t war-alarm:<tag> -t war-alarm:latest .`
  - `docker save war-alarm:<tag> | gzip > dist/war-alarm_<tag>_amd64.tar.gz`와 sha256 파일
  - `wa-web01`, `wa-web02`로 `scp` → 원격에서 sha256 검증 → `docker load` → `docker image inspect`로 아키텍처가 amd64인지 확인한다.
  - 원격 `.env`의 `WAR_ALARM_IMAGE`를 바꾸지는 않는다(사람이 관리). 대신 맞춰야 할 값을 안내한다.
- [ ] **`sync_config.sh <lb|web01|web02>`**
  - `deploy/ncp/<host>/`(`.env` 제외)와 필요한 스크립트를 원격 **`/opt/waralarm/`**로 rsync한다(경로 표준을 `/opt/waralarm`으로 통일).
  - 로컬 `.env`는 절대 복사하지 않는다(`--exclude='.env'`).
- [ ] **`push_env.sh <lb|web01|web02>`**
  - 레포 밖 `~/.waralarm/env/<host>.env`를 원격 `/opt/waralarm/deploy/ncp/<host>/.env`로 복사하고 `chmod 600`.
  - 복사 전에 같은 폴더의 `.env.example`과 **키 이름만** 비교해서 빠진 키 이름을 출력하고 중단한다. 값은 출력하지 않는다.
  - `placeholder`, `<...>`, `changeme` 같은 자리표시자 값이 남아 있으면 키 이름만 출력하고 중단한다.
- [ ] **`make_certs.sh`**
  - 도메인이 없으면 자체서명 인증서(`fullchain.pem`, `privkey.pem`)를 `~/.waralarm/certs/`에 만든다. SAN에 lb 공인 IP를 넣는다(IP는 terraform output에서 읽고 화면에 출력하지 않는다).
  - `wa-lb`의 `/etc/waralarm/certs/`로 복사한다(권한 600/644).
  - 도메인이 있으면 certbot 절차만 문서로 안내한다(자동 실행하지 않음).
- [ ] **`bring_up.sh`** — 순서와 단계마다의 헬스 체크
  1. `wa-web02`: `bootstrap-web02-data.sh` → compose `postgres` → `migrate` 종료 코드 0 확인 → `api`, `worker`, `orchestrator` → `curl :8000/health/ready`
  2. `wa-web01`: `bootstrap-web01.sh` → compose `redis`, `api` → `/health/ready`
  3. `wa-lb`: `bootstrap-lb-mon.sh`(allowlist 생성 포함) → compose `nginx`, `tinyproxy`, `prometheus`, `alertmanager`, `grafana` → `nginx -t`
  4. 각 단계 `docker compose ps` 출력을 evidence에 저장한다. 실패하면 그 단계에서 멈추고, 해당 서비스 로그 마지막 100줄을 마스킹해서 저장한다.
  - bootstrap 스크립트가 Docker 설치를 포함하지 않으면 설치 단계를 추가한다(apt는 bootstrap의 프록시 규칙을 따름). 이미 있으면 중복하지 않는다.
- [ ] **`smoke_ncp.sh <BASE_URL> [--insecure]`**
  - `/health/live`, `/health/ready`, `/api/v1/incidents?limit=1`, `/api/v1/map/incidents`, `/about` 상태코드
  - `scripts/evidence_admin_lockdown.sh` 실행(외부 IP에서 403/401 기대)
  - 지도 타일 정책: 응답의 `Referrer-Policy` 헤더 값 확인
  - 결과 표를 `evidence/infra/smoke_<날짜>.txt`로 저장한다.
- [ ] **`post_deploy.sh`**: 배포 후 1회 작업
  - `war-alarm incidents recheck-corrections --hours 168` dry-run 출력 저장(apply는 사람이 결정)
  - 소스 시드 확인

---

## Step 4. 배포 당일 런북 `docs/DEPLOY_RUNBOOK.md` (1.5h)

체크박스 형태로, 명령어·기대 출력·저장할 증거 파일 이름을 같이 적는다.

1. 사전 확인: 크레딧·예산 알림, `source ~/.waralarm/ncp.env`, `~/.waralarm/env/*.env` 3개, 인증서, k6 PC IP = `admin_ssh_cidr`
2. `terraform plan -out=waralarm.tfplan` → 사람이 검토 → `terraform apply waralarm.tfplan` (캡처)
3. **재현성 증빙**: 바로 `terraform destroy` → 다시 `plan/apply`(소요 시간 기록). 앱 배포 전에 하면 짧게 끝난다.
4. SSH 설정 → 접속 확인(Step 2)
5. `ship_image.sh release-2026-12-rc1` → `sync_config.sh` ×3 → `push_env.sh` ×3 → `make_certs.sh` → `bring_up.sh`
6. `smoke_ncp.sh` → 브라우저로 상황판 확인(지도 타일, KPI, /about) → 캡처(공인 IP 마스킹)
7. 실측: `run_ncp_benchmark.sh`(baseline/cache_on, failover), 백업·복구 드릴, `evidence_rate_limit.sh`(예외 해제 → 측정 → **원복**)
8. 시나리오 S1, S4(`scenarios/` 양식대로)
9. 비용 확인(콘솔 이용 요금 캡처)
10. 종료: 증거 정리 → `terraform destroy` → 서브 계정 키 사용 중지 계획

- [ ] `wiki/OPERATIONS.md`에서 `/home/ubuntu/warAlarm` 경로를 `/opt/waralarm`으로 통일하고, 런북 링크를 추가한다.
- [ ] 장애 대응 표: 자주 막힐 지점과 확인 명령. 예: tinyproxy 차단 → allowlist 확인, migrate 실패 → DB URL/비밀번호, nginx 기동 실패 → `admin_allow.conf` 존재 여부, 지도 403 → Referrer 헤더.

---

## Step 5. 로컬 검증 (1h)

- [ ] 모든 스크립트 `bash -n`, `shellcheck` 통과
- [ ] `--dry-run`으로 전체 흐름(ship → sync → env → certs → bring_up → smoke)을 실행하고 출력 예시를 `evidence/infra/dryrun_<날짜>.txt`로 저장한다(가짜 호스트 이름 사용).
- [ ] `push_env.sh`의 키 누락·자리표시자 검사를 테스트한다(임시 폴더의 가짜 env 파일 사용, 값은 무작위 문자열).
- [ ] `ship_image.sh`의 buildx amd64 빌드를 로컬에서 실제로 1회 실행해 이미지 아키텍처를 확인한다. 이미지 저장 파일은 `dist/`(gitignore 확인)에 남긴다.
- [ ] `verify_all.py`와 PG pytest가 계속 통과하는지 확인한다(스크립트만 추가했어도 회귀 확인).

## 완료 보고 (이 파일 맨 아래 `## 완료 보고`)
- Step별 상태, 커밋 해시, 추가한 스크립트 목록과 사용법 한 줄씩
- Step 2 조사 결과: SSH 계정과 인증 방식, 근거 링크
- dry-run 출력 위치, shellcheck 결과, amd64 빌드 확인 결과
- 사람이 직접 준비해야 할 파일 목록(`~/.waralarm/env/*.env` 키 이름 목록 등)과 배포 당일 예상 소요 시간

---

## 완료 보고

> **범위 (2026-11-27 작성)**: Step 2~5. Step 1은 이미 완료(6/6 PASS). 브랜치 `claude/t23-deploy-pipeline`(main `2dc4457` 위). **실제 NCP 접속·`terraform apply/destroy`·push는 하지 않았다.** 스크립트는 로컬 검증만 거쳤고 **NCP에서 실행해 본 적이 없다.**

### Step별 상태

| Step | 상태 | 내용 |
| :--- | :--- | :--- |
| 2 SSH 방식 조사·스크립트 | 완료(조사 일부 미확인) | `get_root_password.sh`, `ssh_config.sh`, `harden_ssh.sh`(+`remote/create_operator.sh`, `remote/harden_sshd.sh`) |
| 3 배포 스크립트 | 완료 | `ship_image.sh`, `sync_config.sh`, `push_env.sh`, `make_certs.sh`, `bring_up.sh`(+`remote/install_docker.sh`, `remote/run_lb_bootstrap.sh`), `smoke_ncp.sh`, `post_deploy.sh`, 공통 `lib.sh`, 전체 흐름 `dryrun_all.sh` |
| 4 런북 | 완료 | `docs/DEPLOY_RUNBOOK.md`(경로 표준, SSH 조사표, 준비물, 10단계, 장애 대응 표 17행, 예상 소요), `wiki/OPERATIONS.md`의 `/home/ubuntu/warAlarm` 7곳 → `/opt/waralarm`, 런북 링크 |
| 5 로컬 검증 | 완료(아래) | |

### 스크립트와 사용법 (모두 `--dry-run` 지원, 실행 로그는 `evidence/infra/deploy_<날짜>/`에 마스킹 저장)

| 스크립트 | 한 줄 사용법 |
| :--- | :--- |
| `get_root_password.sh <server_no> [label]` | 서브 계정 키 + 로그인 키로 관리자 비밀번호 조회 → `~/.waralarm/root_pw/<label>`(600), 화면 출력 없음 |
| `ssh_config.sh [--add-include]` | `terraform output`으로 `~/.ssh/config.d/waralarm`(`wa-lb`, `wa-web01`, `wa-web02`) 생성, IP 미출력 |
| `harden_ssh.sh <lb\|web01\|web02>` | root+비밀번호 1회 접속 → `ubuntu`+공개키 → 키 로그인 확인 후 비밀번호·root 로그인 차단 |
| `ship_image.sh <git-tag> [--build-only]` | amd64 buildx → `dist/*.tar.gz`+sha256 → web01/web02 scp·검증·`docker load`·아키텍처 확인 |
| `sync_config.sh <host>` | `deploy/ncp/<dir>`(.env 제외)를 `/opt/waralarm`로 복사 |
| `push_env.sh <host> [--check-only]` | 키 누락·자리표시자를 **키 이름만** 보고 검사 후 `.env`(600) 설치 |
| `make_certs.sh [--force]` | 자체서명 인증서(SAN=lb IP) 생성·lb 설치, 도메인이면 certbot 절차 안내 |
| `bring_up.sh <egress\|docker\|data\|app\|edge\|all>` | VM별 기동과 단계별 헬스 체크, 실패 시 서비스 로그 100줄 저장 |
| `smoke_ncp.sh <BASE_URL> [--insecure]` | 상태코드·`Referrer-Policy`·관리 표면 잠금 → `evidence/infra/smoke_<날짜>.txt` |
| `post_deploy.sh` | `recheck-corrections --hours 168` dry-run 저장, 출처 시드 수 확인 |
| `dryrun_all.sh` | 가짜 호스트로 전체 흐름 출력(비밀 없음) |

### Step 2 조사 결과 (근거 링크는 `docs/DEPLOY_RUNBOOK.md` §2)
- **SSH 계정·인증**: NCP 문서상 Linux는 **`root` + 관리자 비밀번호**. 로그인 키(.pem)는 SSH 키가 아니라 `getRootPassword`(VPC: `https://ncloud.apigw.ntruss.com/vserver/v2/getRootPassword`, 서명 v2 HMAC-SHA256)로 **비밀번호를 조회**하는 데 쓴다. 근거: <https://guide.ncloud-docs.com/docs/server-access-vpc>, <https://api.ncloud-docs.com/docs/en/compute-vserver-server-getrootpassword>, <https://api.ncloud-docs.com/docs/common-ncpapi>.
- **확인하지 못한 것**: `ubuntu-24.04-base` 이미지의 sshd 기본값(`PermitRootLogin`, `PasswordAuthentication`), 비루트 기본 계정 유무, user-data/init script 지원, `privateKey` 개행 표기(문서는 "`\n`"만 언급). 첫 접속 로그(`sshd values BEFORE hardening`)로 사람이 채운다. 이 때문에 기존 `run_ncp_benchmark.sh`의 `SSH_USER=ubuntu` 기본값은 `harden_ssh.sh`가 `ubuntu` 계정을 만든다는 전제에서만 맞다.

### 배포 순서가 문서와 다른 점 (판단 필요 없음, 근거만)
문서의 "web02 → web01 → lb"로는 진행할 수 없다. 사설 VM은 lb의 tinyproxy(allowlist)로만 외부에 나가는데 Docker 설치(`download.docker.com`)와 이미지 pull(Docker Hub)에 그 프록시가 필요하다. 그래서 `egress`(lb: Docker, bootstrap, tinyproxy) → `docker`(web02, web01) → 이미지 반입 → `data` → `app` → `edge` 순서로 만들었다. 또한 web02 env의 `WAR_ALARM_BACKUP_SFTP_EXPECTED_UID`는 lb 부트스트랩 뒤에야 알 수 있어 `push_env.sh web02`는 `egress` 이후에 한다.

### 문서와 실제 코드가 달랐던 점
- 문서는 "`bootstrap-lb-mon.sh`(allowlist 생성 포함)"라 했지만 allowlist는 레포의 정적 파일(`deploy/ncp/lb-mon/tinyproxy/allowlist.txt`)이고 스크립트가 생성하지 않는다. 그대로 두었다.
- 세 bootstrap 스크립트 모두 **Docker를 설치하지 않는다**. `remote/install_docker.sh`를 추가했다(lb는 직접, 사설 VM은 tinyproxy + dockerd 프록시 드롭인).
- rsync 대신 **tar over ssh**로 `sync_config.sh`를 만들었다(VM 이미지에 rsync가 있다는 보장이 없고, 프록시 전에는 설치할 수 없다). `--exclude '*/.env'`는 테스트로 확인했다.
- `.env.example`에서 `WAR_ALARM_ADMIN_PASSWORD`, `WAR_ALARM_BACKUP_MASTER_KEY`는 주석인데 운영 필수다. `push_env.sh`가 호스트별로 추가 요구한다.
- 백업 SFTP 키 배치(web02 `/etc/waralarm/sftp/*`, lb `waralarm-backup`의 `authorized_keys`)를 자동화한 스크립트가 레포에 없다. 이번 범위 밖이라 만들지 않았고 런북에 "알려진 한계"로 적었다.

### 로컬 검증 결과 (Step 5)
| 항목 | 결과 | 증거 |
| :--- | :--- | :--- |
| `bash -n` + shellcheck(0.11 계열) | 새 스크립트 16개 **무결점**. 기존 `deploy/ncp/lb-mon/scripts/waralarm-{archive,stage-restore}.sh`에 `SC2034`(미사용 변수) 경고 2건이 **이미 있다**(동작 변경 금지라 두었다) | `evidence/infra/shellcheck_20261127.txt` |
| `--dry-run` 전체 흐름(ssh_config → harden → sync → push_env → certs → bring_up egress/docker → ship → data/app/edge → smoke → post_deploy) | 통과, 가짜 호스트 이름, 로컬 경로·공인 IP 마스킹 | `evidence/infra/dryrun_20261127.txt` |
| `push_env.sh` 키 누락·자리표시자 검사 | `tests/test_t23_deploy_scripts.py` 20개 통과(누락 키, 관리자 비밀번호 필수, 자리표시자 6종, 값이 출력에 없음, 임의 값 사용) | pytest |
| `ship_image.sh` buildx amd64 **실제 빌드 1회** | `linux/amd64`, 이미지 137 MB, tar.gz 144 MB, sha256 일치, `dist/`는 gitignore. 호스트는 Apple Silicon이라 교차 빌드. 로컬 이미지 태그(`war-alarm:local-test`, `:latest`)는 확인 후 삭제, 파일은 `dist/`에 남김 | `evidence/infra/ship_image_local_20261127.txt` |
| 회귀 | PG 포함 pytest **822 passed, skipped 0**, `verify_all.py` **5/5 PASS**(offline pytest 768 passed, PG 전용 54 skipped는 의도) | |
| gitleaks(dir) | `scripts/deploy`, `docs`, `evidence/infra`, 새 테스트 파일 이상 없음 | |

### 사람이 직접 해야 하는 것
- **준비 파일**: 런북 §3 — `~/.waralarm/ncp.env`(키 이름 9개), `~/.waralarm/env/{lb,web01,web02}.env`(키 이름 목록 포함), 운영자 SSH 키 `~/.ssh/waralarm_ops_ed25519`, 로그인 키 PEM, `terraform.tfvars`/`backend.hcl`.
- **첫 실행에서 검증할 가정**: ① root 비밀번호 로그인이 이미지에서 허용되는지 ② `privateKey` 개행 표기 ③ `docker compose run`/`up --no-build` 동작과 DOCKER-USER 규칙이 Docker 설치 후 유지되는지(bootstrap을 Docker 설치 **뒤에** 돌리므로 규칙을 다시 쓴다) ④ Docker Hub 레지스트리 도메인이 allowlist(`docker.io`/`docker.com` 규칙)로 모두 통과하는지.
- **예상 소요**: 7~10단계(실측·시나리오·종료)를 뺀 배포 당일 구간 약 2~2.5시간(추정치, 런북 §6). 실측 포함 4.5~6시간.
- **main 병합**은 사람이 승인한 뒤에만 한다(이 브랜치는 아직 병합하지 않았다).

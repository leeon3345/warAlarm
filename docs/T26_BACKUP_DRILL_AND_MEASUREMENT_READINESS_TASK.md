# T26 Task: 백업·복구 드릴과 실측 명령을 배포 당일 바로 쓸 수 있게 만들기

- **작성일**: 2026-12-01
- **배경**: 런북 §4-7(실측)을 점검하다가 배포 당일 막힐 빈틈 두 가지를 찾았다. 채점 ④ "백업·복구와 RPO·RTO 측정"(3점)이 이 단계에 걸려 있다.
  1. **백업 SFTP 키 배치 스크립트가 없다.** 런북에 "수동으로 한다"고만 적혀 있다. 대상은 web02의 `/etc/waralarm/sftp/id_ed25519_backup`과 `known_hosts`, lb `waralarm-backup` 계정의 `authorized_keys`다.
  2. **복구 드릴용 DB가 NCP 구성에 없다.**
     - `restore_drill_database_url`의 기본값이 `localhost:5433`인데, `deploy/ncp/web02-data/docker-compose.yml`과 `.env.example`에 드릴 DB가 없다.
     - 그대로 `--job restore_drill`을 돌리면 연결에 실패한다.
  - 또 런북 §4-7은 "OPERATIONS §4, §6의 절차"를 가리키는데, §4는 VM 완전 손실 복구 런북이고 §6은 NCP 제한 사항이다. 드릴 절차를 직접 가리키지 않는다.
- **범위**: 스크립트·compose·문서·테스트. 실제 NCP 접속 금지. `src/`를 바꿔야 하면 사람에게 먼저 보고한다(그러면 rc3가 필요해서 배포 일정에 영향이 있다).
- **브랜치**: `claude/t26-backup-drill-readiness`. main 병합과 push는 사람이 승인한 뒤에 한다.

---

## Step 1. 백업 SFTP 키 배치 자동화 (`scripts/deploy/setup_backup_sftp.sh`, 1h)

- [x] 로컬에서 백업 전용 키쌍(ed25519, 패스프레이즈 없음)을 `~/.waralarm/sftp/`에 만든다. 이미 있으면 재사용한다.
- [x] lb: `waralarm-backup` 계정의 `authorized_keys`에 공개키를 등록한다. chroot SFTP 규칙(`99-waralarm-sftp.conf`)과 권한(소유자·모드)이 `bootstrap-lb-mon.sh` 설계와 맞는지 확인하고, 필요하면 `restrict` 옵션을 붙인다.
- [x] web02: 비공개키를 `/etc/waralarm/sftp/id_ed25519_backup`(컨테이너가 `/app/data/sftp`로 읽기 전용 마운트하는 경로, compose의 `SFTP_KEYS_DIR` 기본값과 일치시킬 것)에 600으로, `known_hosts`에는 `ssh-keyscan 10.30.1.10` 결과를 넣는다. 컨테이너 UID 10001이 읽을 수 있게 소유자와 권한을 설정한다.
- [x] 확인: web02에서 `sftp -i ... waralarm-backup@10.30.1.10`으로 `/incoming`에 쓰기와 삭제가 되는지 시험하고, 결과를 로그로 남긴다.
- [x] `--dry-run` 지원, 로그는 `evidence/infra/deploy_<날짜>/setup_backup_sftp.log`(키 지문만 기록, 키 내용 금지)

## Step 2. 복구 드릴 DB 준비 (1~1.5h)

- [x] web02 compose에 **드릴 전용 PostgreSQL**을 추가한다. compose profile `drill`로 평소에는 뜨지 않게 하고, `127.0.0.1:5433`에만 바인딩한다. 운영 DB와 같은 메이저 버전(16)을 쓰고, 볼륨은 따로 두고, 드릴이 끝나면 내릴 수 있게 한다.
- [x] 메모리 예산(`deploy/docker-compose.yml`의 4 GB 예산 주석과 web02 8 GB)을 넘지 않는지 확인하고, 드릴 DB에 `mem_limit`을 건다.
- [x] `.env.example`에 `WAR_ALARM_RESTORE_DRILL_DATABASE_URL`(필요하면 `..._ADMIN_URL`)을 추가한다. orchestrator 컨테이너에서 드릴 DB에 닿는 주소를 쓴다(compose 네트워크 서비스 이름 등). 설정 검증 규칙(운영 DB와 host/port가 달라야 함)을 통과하는지 확인한다.
- [x] `push_env.sh`가 새 키를 요구하게 되면, 사람이 `~/.waralarm/env/web02.env`에 넣을 키 이름과 값 형식을 완료 보고에 적는다(값은 운영 DB와 다른 비밀번호를 쓰도록 안내).
- [x] 로컬 compose에서 같은 구성으로 `python -m war_alarm.orchestrator --job backup` → `--job restore_drill`을 실제로 1회 실행해서 동작을 확인한다. SFTP는 로컬에서 끄거나 모의로 처리한다.

## Step 3. 실측 명령 정리 (`scripts/deploy/measure.sh`, 1h)

사람이 배포 당일 환경변수를 손으로 조합하지 않게 감싼다.
- [x] `measure.sh bench` → `run_ncp_benchmark.sh all`(baseline → cache_on → failover)을 올바른 환경변수로 실행한다.
  - 사용할 값: `BASE_URL`, `LB_MON_SSH=ubuntu@<lb>`, `PROXY_JUMP`, `REMOTE_REPO_DIR=/opt/waralarm`, `INSECURE_SKIP_TLS_VERIFY=true`(자체서명일 때), `SSH_KEY=~/.ssh/waralarm_ops_ed25519`
  - lb 공인 IP는 `terraform output`에서 읽고 화면에 출력하지 않는다.
  - 실행 전에 k6 PC IP가 `rate_limit_exempt.conf`에 있는지 확인하고, 없으면 중단한다(429 오염 방지).
- [x] `measure.sh backup` → web02에서 `--job backup` 실행 → SFTP 업로드 확인 → 시작·종료 시각과 백업 시각을 기록한다.
- [x] `measure.sh drill` → 드릴 DB 기동 → `--job restore_drill` 실행 → 소요 시간(RTO), 마지막 백업 시각과 드릴 시점의 차이(RPO), 행 수 대조 결과 → 드릴 DB 정리
  - RPO/RTO **산정 방식**을 결과 파일 머리말에 적는다. 예: RPO = 백업 주기와 실제 마지막 백업 이후 경과 시간 중 큰 값, RTO = 복구 시작부터 검증 통과까지.
- [x] `measure.sh ratelimit` → `evidence_rate_limit.sh`를 실행하는 3단계(예외 줄 주석 처리 → 측정 → **원복**)를 자동화하고, 원복이 실패하면 큰 경고를 띄운다. 원복 여부를 마지막에 다시 확인한다.
- [x] 모든 결과를 `evidence/measure/<항목>_<날짜>.txt`로 저장하고 IP를 마스킹한다.

## Step 4. 런북 갱신 (30분)

- [x] 런북 §4-5에 `setup_backup_sftp.sh`(lb 부트스트랩 이후, web02 기동 전)를 넣는다.
- [x] §4-7을 `measure.sh bench / backup / drill / ratelimit` 네 줄과 기대 출력, 증거 파일 경로로 바꾼다. 잘못 가리키던 OPERATIONS 참조를 고친다.
- [x] 시연 영상 녹화 지점 🎥을 넣는다(서비스 소개, 인프라, 보안, 성능, S1, S4, 백업·복구, 정리). 각 지점에 화면 배치와 화면에 띄우면 안 되는 것을 한 줄씩 적는다.
- [x] §6 예상 소요 시간에 백업·드릴 시간을 더한다.

## Step 5. 검증

- [x] 새 스크립트 shellcheck, `--dry-run` 전체 흐름(`dryrun_all.sh`에 추가)
- [x] 단위 테스트 추가, PG pytest skipped 0, `verify_all` PASS
- [x] `src/` 변경이 없는지 확인한다(있으면 rc3 필요 여부 보고).

## 완료 보고 (이 파일 맨 아래)
- 추가·변경 파일, 커밋 해시
- 사람이 `~/.waralarm/env/web02.env`에 새로 넣을 키 이름
- 로컬 드릴 실행 결과(소요 시간, 성공 여부)
- 배포 당일 실측 단계의 예상 소요 시간

---

## 완료 보고

- **브랜치**: `claude/t26-backup-drill-readiness`(작업 중이던 `claude/phase-a-completion-ci-validation-404c1c`의 T25 Phase A 커밋 위에 만들었다). main 병합·push는 하지 않았다.
- **`src/` 변경 없음**(`git diff abeba30 -- src`가 비어 있다). **rc3 불필요, rc2 유지.** 드릴 DB 연결, 클러스터 식별자 전달, 행 수 대조는 모두 설정과 `deploy/`·`scripts/`·`tests/`의 스크립트로 해결했다.

### 커밋
`d765964` 백업 SFTP 키 배치 + lb sshd 수정 · `fe13eee` 드릴 DB + web02 측정 스크립트 · `3e25c6c` `measure.sh` + `dryrun_all.sh` · 마지막 커밋(런북, 테스트, 이 보고서; `git log -1 --format=%h`)

### 추가·변경 파일
| 구분 | 파일 |
| :--- | :--- |
| 새 스크립트 | `scripts/deploy/setup_backup_sftp.sh`, `scripts/deploy/measure.sh` |
| web02에서 실행(sync로 배포됨) | `deploy/ncp/web02-data/scripts/measure-backup.sh`, `measure-drill.sh`, `drill_rowcount.py` |
| 설정 | `deploy/ncp/web02-data/docker-compose.yml`(`db-drill`), `deploy/ncp/web02-data/.env.example`, `deploy/ncp/lb-mon/sshd/99-waralarm-sftp.conf`, `deploy/ncp/lb-mon/scripts/bootstrap-lb-mon.sh` |
| 문서·테스트 | `docs/DEPLOY_RUNBOOK.md`, `scripts/deploy/dryrun_all.sh`, `tests/test_t26_backup_drill_readiness.py`(12건), `tests/test_ncp_infra_and_deploy.py`(NCP 셸 스크립트 수 5→7) |

### 이 작업에서 새로 찾은 문제 (문서에 없던 것)
1. **lb의 sshd 드롭인으로는 백업 키 로그인이 되지 않는다.** `waralarm-backup`의 홈이 `/nonexistent`라서 기본 `~/.ssh/authorized_keys`를 읽지 못한다. 실제 sshd(Ubuntu 24.04, 도커)로 재현했다: 드롭인에서 `AuthorizedKeysFile`을 빼면 `Permission denied (publickey)`. 드롭인에 `AuthorizedKeysFile /etc/ssh/waralarm_authorized_keys/%u`를 넣고 부트스트랩이 디렉터리를 만들게 했다.
2. **컨테이너(UID 10001)가 `/etc/waralarm/sftp`를 읽을 수 없다.** 부트스트랩이 root 0700으로 만든다. 스크립트가 소유자를 10001로 맞춘다.
3. **드릴은 `system_identifier` 두 개가 필요하다**(`WAR_ALARM_OPERATIONAL_CLUSTER_SYSTEM_IDENTIFIER`, `WAR_ALARM_RESTORE_DRILL_EXPECTED_CLUSTER_ID`). 없으면 `FATAL ... fail-closed`로 거부한다(로컬에서 확인). 이 값은 DB를 만든 뒤에야 알 수 있어 `measure-drill.sh`가 실행 때 각 클러스터에서 읽어 `exec -e`로 넘긴다. `.env`에는 넣지 않는다.
4. **카탈로그 감사 SQL이 롤 이름 `war_alarm`을 고정으로 쓴다.** 드릴 DB 사용자는 `war_alarm`이어야 하고, 드릴 클러스터에 `war_alarm` 데이터베이스가 없어야 한다(`POSTGRES_DB=postgres`).
5. 문서의 `python -m war_alarm.orchestrator --job ...`는 컨테이너에서 쓰는 `python -m war_alarm.orchestrator.cli --job ...`가 정확하다(compose의 command와 같다).
6. 참고(수정하지 않음): 일반 `deploy/docker-compose.yml`과 `deploy/.env.example`은 호스트 `db-drill`을 가리키지만 그 compose에는 `db-drill` 서비스가 없다. NCP 경로(`deploy/ncp/web02-data`)에는 이번에 추가했다.

### 사람이 `~/.waralarm/env/web02.env`에 새로 넣을 키 (3개, `push_env.sh web02`가 요구)
| 키 | 값 형식 |
| :--- | :--- |
| `DRILL_POSTGRES_PASSWORD` | 임의의 긴 문자열. **`POSTGRES_PASSWORD`와 다른 값** |
| `WAR_ALARM_RESTORE_DRILL_DATABASE_URL` | `postgresql+psycopg://war_alarm:<위 비밀번호>@db-drill:5432/war_alarm_drill_test` |
| `WAR_ALARM_RESTORE_DRILL_ADMIN_URL` | `postgresql+psycopg://war_alarm:<위 비밀번호>@db-drill:5432/postgres` |

또 `WAR_ALARM_BACKUP_SFTP_EXPECTED_UID`는 lb 부트스트랩 뒤 `ssh wa-lb id -u waralarm-backup` 값이어야 한다(`setup_backup_sftp.sh`가 일치를 검사한다). 운영 DB 사용자 `POSTGRES_USER`는 `war_alarm`을 권장한다.

### 로컬 실행 결과 (NCP 아님, 이 Mac의 Docker, 앱 이미지를 빌드해 web02 compose 그대로 사용)
- `--job backup`: 성공(0.1 s, 43 KB, 빈 DB에 `sources` 7행). SFTP는 껐다.
- `--job restore_drill`: **성공**(`status=success`, `tables=True`, 드릴 DB 생성·삭제 확인, 작업 0.27 s). 식별자 없이 실행하면 `exit 1`로 거부된다.
- `drill_rowcount.py`: 13개 테이블 모두 `OK`, `ROWCOUNT_RESULT=PASS`, 드릴 DB 삭제 확인.
- `measure.sh backup`, `measure.sh drill`을 `ssh`/`sudo` 대역을 끼워 **실제 모드**로 실행: 결과 파일 생성, RTO 1.0 s, RPO(데이터) 8 s, RPO(상한) 21600 s, `CLEANUP=OK`(컨테이너·볼륨 없음).
- `setup_backup_sftp.sh`를 도커 안의 실제 sshd(chroot + `internal-sftp`) 두 개와 `10.30.0.0/16` 네트워크에서 **실제 모드**로 실행: 5단계 모두 통과, `put`/`ls -ln`/`rm` 성공, 업로드 파일 소유 UID가 `id -u waralarm-backup`과 같고 모드 0600. 로그에 개인키 본문 0건(지문만).
- 이 수치는 **빈 데이터에 가까운 로컬 값이라 배포 당일 NCP 측정값이 아니다.** 보고서에 쓰지 않는다. `ratelimit`과 `bench`의 실제 모드는 NCP 없이 시험하지 못했다(`--dry-run`과 코드 검토만).

### 검증
- shellcheck: 새 스크립트 5개와 `dryrun_all.sh` 클린(`tests/test_t23_deploy_scripts.py`의 전체 shellcheck 테스트 포함 통과).
- `dryrun_all.sh`: `setup_backup_sftp.sh`와 `measure.sh` 4종이 가짜 호스트로 통과, 실제 경로·공인 IP 유출 없음.
- pytest(로컬 PostgreSQL 16 연결): **847 passed, 0 skipped**(이전 835 + 신규 12). CI(PG 없음)에서는 PG 전용 테스트가 skip된다.
- `scripts/verify_all.py`: **PASS**(ruff, mypy, 시크릿 스캔, pytest, e2e 스모크). `scripts/output/verification_*`는 rc2 증거이므로 되돌려 두었다(숫자는 이 보고서가 기록).

### 배포 당일 실측 단계의 예상 소요 시간 (추정, 미측정)
`setup_backup_sftp.sh` 5~10분, `measure.sh backup`+`drill` 10~20분, `ratelimit` 5분, `bench` 2~3시간(기존 추정). §6 표에 반영했다.

### 사람이 할 일
1. `~/.waralarm/env/web02.env`에 위 3개 키 추가 → `push_env.sh web02 --check-only`.
2. 런북 §4-5의 `setup_backup_sftp.sh`를 `push_env.sh web02` 뒤, `bring_up.sh docker` 앞에 실행.
3. 배포 후 §4-7의 `measure.sh backup` → `drill` → `bench` → `ratelimit` 순서로 실행하고 `evidence/measure/`를 확인.


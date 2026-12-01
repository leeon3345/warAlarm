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

- [ ] 로컬에서 백업 전용 키쌍(ed25519, 패스프레이즈 없음)을 `~/.waralarm/sftp/`에 만든다. 이미 있으면 재사용한다.
- [ ] lb: `waralarm-backup` 계정의 `authorized_keys`에 공개키를 등록한다. chroot SFTP 규칙(`99-waralarm-sftp.conf`)과 권한(소유자·모드)이 `bootstrap-lb-mon.sh` 설계와 맞는지 확인하고, 필요하면 `restrict` 옵션을 붙인다.
- [ ] web02: 비공개키를 `/etc/waralarm/sftp/id_ed25519_backup`(컨테이너가 `/app/data/sftp`로 읽기 전용 마운트하는 경로, compose의 `SFTP_KEYS_DIR` 기본값과 일치시킬 것)에 600으로, `known_hosts`에는 `ssh-keyscan 10.30.1.10` 결과를 넣는다. 컨테이너 UID 10001이 읽을 수 있게 소유자와 권한을 설정한다.
- [ ] 확인: web02에서 `sftp -i ... waralarm-backup@10.30.1.10`으로 `/incoming`에 쓰기와 삭제가 되는지 시험하고, 결과를 로그로 남긴다.
- [ ] `--dry-run` 지원, 로그는 `evidence/infra/deploy_<날짜>/setup_backup_sftp.log`(키 지문만 기록, 키 내용 금지)

## Step 2. 복구 드릴 DB 준비 (1~1.5h)

- [ ] web02 compose에 **드릴 전용 PostgreSQL**을 추가한다. compose profile `drill`로 평소에는 뜨지 않게 하고, `127.0.0.1:5433`에만 바인딩한다. 운영 DB와 같은 메이저 버전(16)을 쓰고, 볼륨은 따로 두고, 드릴이 끝나면 내릴 수 있게 한다.
- [ ] 메모리 예산(`deploy/docker-compose.yml`의 4 GB 예산 주석과 web02 8 GB)을 넘지 않는지 확인하고, 드릴 DB에 `mem_limit`을 건다.
- [ ] `.env.example`에 `WAR_ALARM_RESTORE_DRILL_DATABASE_URL`(필요하면 `..._ADMIN_URL`)을 추가한다. orchestrator 컨테이너에서 드릴 DB에 닿는 주소를 쓴다(compose 네트워크 서비스 이름 등). 설정 검증 규칙(운영 DB와 host/port가 달라야 함)을 통과하는지 확인한다.
- [ ] `push_env.sh`가 새 키를 요구하게 되면, 사람이 `~/.waralarm/env/web02.env`에 넣을 키 이름과 값 형식을 완료 보고에 적는다(값은 운영 DB와 다른 비밀번호를 쓰도록 안내).
- [ ] 로컬 compose에서 같은 구성으로 `python -m war_alarm.orchestrator --job backup` → `--job restore_drill`을 실제로 1회 실행해서 동작을 확인한다. SFTP는 로컬에서 끄거나 모의로 처리한다.

## Step 3. 실측 명령 정리 (`scripts/deploy/measure.sh`, 1h)

사람이 배포 당일 환경변수를 손으로 조합하지 않게 감싼다.
- [ ] `measure.sh bench` → `run_ncp_benchmark.sh all`(baseline → cache_on → failover)을 올바른 환경변수로 실행한다.
  - 사용할 값: `BASE_URL`, `LB_MON_SSH=ubuntu@<lb>`, `PROXY_JUMP`, `REMOTE_REPO_DIR=/opt/waralarm`, `INSECURE_SKIP_TLS_VERIFY=true`(자체서명일 때), `SSH_KEY=~/.ssh/waralarm_ops_ed25519`
  - lb 공인 IP는 `terraform output`에서 읽고 화면에 출력하지 않는다.
  - 실행 전에 k6 PC IP가 `rate_limit_exempt.conf`에 있는지 확인하고, 없으면 중단한다(429 오염 방지).
- [ ] `measure.sh backup` → web02에서 `--job backup` 실행 → SFTP 업로드 확인 → 시작·종료 시각과 백업 시각을 기록한다.
- [ ] `measure.sh drill` → 드릴 DB 기동 → `--job restore_drill` 실행 → 소요 시간(RTO), 마지막 백업 시각과 드릴 시점의 차이(RPO), 행 수 대조 결과 → 드릴 DB 정리
  - RPO/RTO **산정 방식**을 결과 파일 머리말에 적는다. 예: RPO = 백업 주기와 실제 마지막 백업 이후 경과 시간 중 큰 값, RTO = 복구 시작부터 검증 통과까지.
- [ ] `measure.sh ratelimit` → `evidence_rate_limit.sh`를 실행하는 3단계(예외 줄 주석 처리 → 측정 → **원복**)를 자동화하고, 원복이 실패하면 큰 경고를 띄운다. 원복 여부를 마지막에 다시 확인한다.
- [ ] 모든 결과를 `evidence/measure/<항목>_<날짜>.txt`로 저장하고 IP를 마스킹한다.

## Step 4. 런북 갱신 (30분)

- [ ] 런북 §4-5에 `setup_backup_sftp.sh`(lb 부트스트랩 이후, web02 기동 전)를 넣는다.
- [ ] §4-7을 `measure.sh bench / backup / drill / ratelimit` 네 줄과 기대 출력, 증거 파일 경로로 바꾼다. 잘못 가리키던 OPERATIONS 참조를 고친다.
- [ ] 시연 영상 녹화 지점 🎥을 넣는다(서비스 소개, 인프라, 보안, 성능, S1, S4, 백업·복구, 정리). 각 지점에 화면 배치와 화면에 띄우면 안 되는 것을 한 줄씩 적는다.
- [ ] §6 예상 소요 시간에 백업·드릴 시간을 더한다.

## Step 5. 검증

- [ ] 새 스크립트 shellcheck, `--dry-run` 전체 흐름(`dryrun_all.sh`에 추가)
- [ ] 단위 테스트 추가, PG pytest skipped 0, `verify_all` PASS
- [ ] `src/` 변경이 없는지 확인한다(있으면 rc3 필요 여부 보고).

## 완료 보고 (이 파일 맨 아래)
- 추가·변경 파일, 커밋 해시
- 사람이 `~/.waralarm/env/web02.env`에 새로 넣을 키 이름
- 로컬 드릴 실행 결과(소요 시간, 성공 여부)
- 배포 당일 실측 단계의 예상 소요 시간

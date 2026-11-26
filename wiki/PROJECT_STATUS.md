# WAR-ALARM 프로젝트 현재 상태 (PROJECT_STATUS)

- 최종 갱신: 2026-11-26 (Task N1-b `.tflock` 원격 상태 잠금 실환경 검증 완료 반영 · 이전 갱신 2026-11-15: Task N1-a 대안 A 위험 수용 근거 확정)
- 기준 상태: T00~T13 + NCP 확장 애플리케이션/인프라 구성 + 로컬 실행/Docker 실측 완료 (`064d8ad`, GitHub Actions Run `#43659237482` 전 Job 통과) + **Task N1-a 완료 / Task N1-b 2026-11-26 검증 완료(6/6 PASS, 로그 `evidence/infra/state_lock_20261126_235806.log`, 절차 `wiki/OPERATIONS.md` §6.3) (`terraform apply` 미실행)**

---

## 1. 구현 상태 요약 (T01~T13 & 로컬/클라우드 확장)

| Task / 단계 | 영역 | 상태 | 비고 |
| :--- | :--- | :--- | :--- |
| T01 | 설정·도메인 모델·DB 스키마 | DONE | `config.py`, `db/models.py`, Alembic `0001` (Docker PG16 검증 완료) |
| T02 | Collector 인터페이스·RSS 어댑터 | DONE | `collector/` |
| T03 | 체크포인트·재시도·출처 상태 | DONE | Alembic `0002` (Docker PG16 `SKIP LOCKED` 11건 통과) |
| T04 | 영속 처리 큐·정규화 | DONE | Alembic `0003` (Docker PG16 3건 통과) |
| T05 | 사건 병합·규칙 엔진 | DONE | Alembic `0004` (Docker PG16 4건 통과) |
| T06 | 알림 아웃박스·전달 워커 | DONE | Alembic `0005` (Docker PG16 3건 통과) |
| T07 | API·대시보드 | DONE | `api/`, `web/` (Docker PG16·Redis 7.4·Prometheus 실연동 확인) |
| T08 | 외부 heartbeat·장애 감시 | DONE | Alembic `0006`, `monitoring/` (Docker PG16 1건 통과) |
| T09 | 백업·복구 자동화 | DONE | `backup/`, 컨테이너 내 `pg_dump`/`pg_restore 16.16` 포함 (단위·모의 복구 29건 + Fail-closed 종료코드 분류 + 로컬 독립 2-PG16 교차 백업·복구 드릴 완료; SFTP 전송은 VM 환경 대기) |
| T10 | 스케줄러·오케스트레이터 | DONE | `orchestrator/` (Docker `--daemon` `watchdog` 0.039s 정상 실행 확인) |
| T11 | 통합 장애 테스트·운영 문서·배포 명세 | DONE | `Dockerfile`, `deploy/docker-compose.yml` |
| T12 | 무인 마이그레이션·Terraform IaC·설정 동기화·Wiki 마감 | DONE | `migrate` 서비스, `deploy/terraform/` |
| T13 | 한반도 전구 필터·사건 클러스터링·지도/신선도 게이트 | DONE | Alembic `0007`~`0009`, `war-alarm incidents mark-stale` |
| NCP 확장 | Redis L2 캐시·Prometheus 지표·SFTP 복구·3-VM 구성 | DONE(로컬/Docker 검증) | `api/cache.py`, `api/metrics.py`, `backup/sftp.py`, `deploy/ncp/*`, `terraform/` (클라우드 VM·k6 실측 대기) |
| 로컬 정비 | 오프라인 E2E 실행·SQLite 마이그레이션·Compose/헬스체크 보완 | DONE | `scripts/run_local_mock.py`, `InMemoryRedisClient`, `docker-compose.yml` |
| Task N1-a | NCP KVM `g3`+`CB1` At-Rest 비암호화 수용 결정 | DONE | **대안 A 채택(2026-11-15)**: 공개 스크랩 데이터 전제(`OPERATIONS.md` §6.2), RHV/LUKS 현 단계 미진행; 비공개·민감·개인정보 추가 또는 암호화 요구 시 배포 보류·대안 B 우선 확인 |
| Task N1-b | NCP Object Storage 원격 상태 잠금(`.tflock`) 검증 | DONE (2026-11-26 검증 완료(6/6 PASS, 로그 `evidence/infra/state_lock_20261126_235806.log`, 절차 `wiki/OPERATIONS.md` §6.3)) | 조건부 쓰기 412, `.tflock` 생성·동시 `plan` 차단·해제 후 삭제·`plan` 복구 확인; `use_lockfile = true` 유지 |

> [!NOTE]
> - 오프라인 실행(`WAR_ALARM_TEST_DATABASE_URL` 미설정 시)에는 `@pytest.mark.postgres` 30건이 자동 skip되어 `439 passed, 30 skipped`가 됩니다.
> - Docker PostgreSQL 16(`WAR_ALARM_TEST_DATABASE_URL` 지정) 연동 실행에서는 **469 passed, 0 skipped**로 전수 통과했습니다.
> - **Alembic `0001~0005` 수정 검토 결과**: [demo.db](../demo.db)는 `alembic_version` 없이 생성되어 있고 기존 Docker 볼륨(`war_alarm_postgres`)·`backups/`·NCP 환경에도 이미 마이그레이션이 적용된 DB가 없음을 확인했습니다. 또한 `0002~0005`는 `op.get_context().dialect.name == "sqlite"`일 때만 `batch_alter_table`을 타도록 제한해 `HEAD` 대비 PostgreSQL `upgrade`/`downgrade` `--sql` DDL이 바이트 단위로 동일(`0 diff`)함을 검증했습니다.

## 2. 로컬 개발 실행 절차

### A. 완전 오프라인 목(Mock) 실행 (PostgreSQL/Redis/인터넷 불필요)

```bash
# 1) Stage 1~4 파이프라인 + Watchdog + FastAPI(/health/*, /api/v1/*, /metrics, /) 일괄 스모크 검증
.venv/bin/python scripts/run_local_mock.py --smoke

# 2) 오프라인 목 데이터를 적재한 로컬 대시보드/API 서빙 (루프백 8000포트)
.venv/bin/python scripts/run_local_mock.py --serve --host 127.0.0.1 --port 8000
```

- `scripts/run_local_mock.py`는 SQLite + `httpx.MockTransport` + `memory://`(`InMemoryRedisClient`) + `mock` 알림 어댑터를 사용하며 루트 `demo.db`는 절대 수정하지 않습니다.

### B. 로컬 Docker Compose 전체 스택 (`docker-compose.yml`)

```bash
# 1) 환경 변수 템플릿 복사 (필요 시 커스터마이징)
cp .env.example .env

# 2) DB + Redis만 먼저 기동 (127.0.0.1:5432, 127.0.0.1:6379)
docker compose up -d

# 3) migrate -> api -> worker -> orchestrator 전체 스택 기동
docker compose --profile app up -d --build --wait
```

- 참고: 기존 `postgres_data` 볼륨이 다른 비밀번호로 초기화된 상태라면 포트·프로젝트를 분리해 실행하거나(`POSTGRES_PORT=15432 REDIS_PORT=16379 API_PORT=18000 docker compose -p <project> --profile app up -d --build`) 볼륨 비밀번호를 맞춰야 합니다.

### C. Python 가상환경 직접 실행 (`Python >= 3.12`)

```bash
# 1) 가상환경 및 의존성
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"

# 2) 환경 변수 템플릿 복사 후 플레이스홀더(<...>) 교체 (.env는 git-ignore 대상)
cp .env.example .env

# 3) DB 기동(docker compose up -d postgres 등) 후 스키마 마이그레이션
# (macOS에서 .venv 내 .pth 파일 hidden 속성으로 임포트가 실패하면 PYTHONPATH=src를 함께 지정)
PYTHONPATH=src .venv/bin/alembic upgrade head

# 4) 실행
PYTHONPATH=src .venv/bin/uvicorn war_alarm.api.app:create_app --factory --host 127.0.0.1 --port 8000
PYTHONPATH=src .venv/bin/python -m war_alarm.worker --once --seed-sources
PYTHONPATH=src .venv/bin/python -m war_alarm.orchestrator --daemon
PYTHONPATH=src .venv/bin/war-alarm --help
```

- 복구 드릴은 운영 DB와 **다른 PostgreSQL 인스턴스**(로컬 `localhost:5433`, DB명에 `drill` 포함)가 필요합니다. `Settings` 검증기가 동일 서버 지정을 거부합니다.

## 3. Docker Compose 프로덕션 실행 절차 (단일 VM 및 NCP 분산)

```bash
# 1) VM 준비: terraform (사용자 승인 후에만 apply) 또는 수동 프로비저닝
# 2) 설정
cp deploy/.env.example deploy/.env      # 플레이스홀더 교체, 마스터 키는 openssl rand -hex 32로 새로 생성
# 3) 기동 — 빈 DB에서도 migrate 서비스가 스키마를 자동 생성
docker compose -f deploy/docker-compose.yml up -d
# 4) 확인
docker compose -f deploy/docker-compose.yml ps -a        # migrate: Exited (0)
curl -f http://127.0.0.1:8000/health/live
curl -f http://127.0.0.1:8000/health/ready
```

기동 순서(의존성 체인):

```text
db (service_healthy) → migrate (service_completed_successfully) → api (service_healthy) → worker, orchestrator
```

- `migrate`가 실패(비정상 종료)하면 `api`/`worker`/`orchestrator`는 기동되지 않습니다. `docker compose -f deploy/docker-compose.yml logs migrate`로 원인을 확인합니다.
- NCP 3-VM 분산 구성 명세는 `deploy/ncp/{lb-mon,web01,web02-data}/docker-compose.yml`에 정의되어 있습니다.
- 상세 운영·복구 절차: [OPERATIONS.md](OPERATIONS.md)

## 4. 테스트 현황

| 범위 | 명령 / 대상 | 결과 (2026-11-14) | 구분 |
| :--- | :--- | :--- | :--- |
| 전체 회귀 (Docker PG16 포함) | `WAR_ALARM_TEST_DATABASE_URL=... .venv/bin/pytest -q -rs` | **`469 passed, 0 skipped`** | 로컬 Docker PG16 (오프라인 외 DB 연동) |
| 전체 회귀 (오프라인 기본) | `.venv/bin/pytest -q -rs` | `439 passed, 30 skipped` | 완전 오프라인 재현 가능 |
| 로컬 런타임 완성도 | `.venv/bin/pytest -v tests/test_local_runtime_completeness.py` | `12 passed` | 완전 오프라인 재현 가능 |
| 오프라인 E2E 스모크 | `.venv/bin/python scripts/run_local_mock.py --smoke` | 종료 코드 0 (`httpx.MockTransport` 8 피드, 사건 3건/지도 2건, mock 알림 1건, 캐시 miss→hit) | 완전 오프라인 재현 가능 |
| Alembic SQLite 왕복 / PG DDL 비교 | `alembic upgrade head` ↔ `downgrade base`, `HEAD` 대비 `--sql` `diff -u` | `0001`→`0009` PG `upgrade`/`downgrade` DDL `0 diff` + SQLite 왕복 정상 | 완전 오프라인 재현 가능 |
| Docker 풀 스택 기동·실연동 | `docker compose -p waralarm_verify --profile app up -d --build --wait` | `migrate` Exited 0, 5개 상시 서비스 정상 기동/Healthy (외부 피드 실수집 포함) | 로컬 Docker 통합 (외부 통신 포함) |
| 독립 2-PG16 교차 백업·복구 드릴 | `postgres:16-alpine` (`15432`/`15433`, 별도 볼륨·클러스터 ID) + `pg_dump`/`pg_restore 16.16` | `pg_restore` 종료 코드 0(경고 0건) AES-256-GCM 교차 복원, 10개 테이블 행 일치, 임시 DB drop, 손상 아카이브/동일 클러스터 ID Fail-closed 거부 (`run_sftp=False`) | 로컬 Docker 통합 (외부 통신 불필요) |
| Compose 구문·예산 | `docker-compose config -q` (루트/`deploy`/`deploy/ncp/*`) | 종료 코드 0 | 완전 오프라인 재현 가능 |
| 클라우드(NCP) 인프라·실측 | `Task N1-a`(At-Rest 대안 A 수용 결정) 완료 / `Task N1-b`(실버킷 `.tflock` 잠금 검증) 및 `Task N2~N3`(`plan`/`apply`·3-VM 기동) | N1-a DONE / N1-b DONE / apply 미실행 | N1-b: 2026-11-26 검증 완료(6/6 PASS, 로그 `evidence/infra/state_lock_20261126_235806.log`, 절차 `wiki/OPERATIONS.md` §6.3); `terraform apply`는 아직 미실행 (N2~N3 대기) |

## 5. 로컬 Docker 풀 스택 통합 측정 결과 (2026-11-14, 외부 피드 통신 포함)

- 검증 범위 구분: 본 절의 `worker` 수집 수치(`source_records=272`, `incidents=270`)는 컨테이너에서 실제 외부 OSINT RSS 피드에 접속한 **로컬 통합 확인 결과**입니다. 외부 통신 없이 결정적으로 재현 가능한 오프라인 파이프라인 검증은 [run_local_mock.py](../scripts/run_local_mock.py)(`--smoke`)로 분리해 유지합니다.
- 격리 방식: 기존 레거시 볼륨(`war_alarm_postgres`, 2026-10-29 생성, 포트 5432, 테이블 없음)과의 충돌을 피하기 위해 격리 프로젝트(`POSTGRES_PORT=15432 REDIS_PORT=16379 API_PORT=18000 docker compose -p waralarm_verify --profile app up -d --build --wait`)로 기동 후 측정하고 `down -v`로 정리했습니다.
- **컨테이너 기동 및 리소스 (`docker stats --no-stream`)**:
  - `postgres` (`postgres:16-alpine`): `healthy` / `63.81 MiB`
  - `redis` (`redis:7.4-alpine`): `healthy` / `9.598 MiB`
  - `migrate`: `Alembic 0001 -> 0009` 적용 후 `Exited (0)`
  - `api` (`uvicorn`, `pg_dump`/`pg_restore 16.16` 포함): `healthy` / `77.91 MiB` (초기 풀 스택 측정 후 `Dockerfile` 클라이언트 PG 16으로 정합화)
  - `worker` (`--seed-sources --interval 5.0 --batch-size 50`): `Up` / `63.64 MiB`
  - `orchestrator` (`--daemon`): `Up`, `Job 'watchdog'` `0.039s` 완료 / `62.72 MiB`
  - 상시 5개 컨테이너 합계 RAM: **약 277.7 MiB**
- **실시간 DB/수집 상태 (`/api/v1/status`, `/api/v1/sources`, `psql`)**:
  - `/health/live` (`200`, `27.73 ms`), `/health/ready` (`200`, `6.23 ms`), `/api/v1/status` (`200`, `43.34 ms`, `database.latency_ms=0.23`, `status="healthy"`)
  - `sources=10` (활성 8 `healthy` / 폐기 2 `disabled`), `collection_runs=8`, `source_records=272`, `incidents=270`, `/` SSR HTML `57,441 bytes` (`36.67 ms`)
- **Redis 7.4 L2 캐시 및 Fail-open 측정 (`/api/v1/map/incidents`, `/metrics`)**:
  - 1회차(`miss`): `79.03 ms` → Redis 키 `map:v1:d7:sevcaution,critical,high:res0` 적재
  - 2~5회차(`hit`): `2.68 ms`, `2.04 ms`, `4.09 ms`, `1.98 ms`
  - Redis 강제 중지 시: `HTTP 200 OK`, `x-redis-cache: error` (PostgreSQL 폴백으로 무중단 응답)
  - Redis 재기동 직후: `HTTP 200 OK`, `x-redis-cache: hit` 자동 복구
  - Prometheus `/metrics`: `war_alarm_map_cache_requests_total{outcome="miss"=1.0, "hit"=6.0, "error"=1.0}` 및 `war_alarm_http_requests_total` 노출 확인

## 6. 독립 2-PG16 교차 백업·암호화·복구 드릴 결과 (2026-11-15, SFTP 전송 제외)

- **구성**: 별도 Docker 볼륨·네트워크·포트(`15432` 운영 / `15433` 드릴)의 독립 `postgres:16-alpine` 2대(`pg_control_system()` `system_identifier` 상이) + `Dockerfile` 내 PGDG `postgresql-client-16`(`pg_dump (PostgreSQL) 16.16` / `pg_restore (PostgreSQL) 16.16`).
- **실행 결과**:
  1. `BackupService.create_backup(run_sftp=False)`로 시드된 운영 DB(10개 테이블, `alembic_version=0009_t13_incident_event_time`)를 HKDF-SHA256/AES-256-GCM(`.enc` + `.meta.json`)으로 백업·검증(`status="verified"`).
  2. `DisasterRecoveryRestorer.restore_and_verify()`로 드릴 PG16에 교차 복원해 **`pg_restore` 종료 코드 0(경고 0건)**, 암호문/평문 SHA-256 일치, `alembic_version=0009_t13_incident_event_time`, 카탈로그 권한 감사(`tables_verified=true`, `sequences_verified=true`, `schema_verified=true`), **10개 테이블 전체 행 수 완전 일치** 확인.
  3. `BackupService.restore_drill(allow_destructive_restore=True)`로 임시 드릴 DB 생성(`TEMPLATE template0`)→교차 복원→검증→삭제(`ephemeral_dropped=true`) 및 손상 아카이브 복원 시도 시 `DrillVerificationFailedError`·동일 `system_identifier` 설정 시 `DestructiveRestoreGuardError` Fail-closed 거부 확인.
- **드릴 및 후속 검토에서 발견·수정 사항**:
  - Compose 단일 라벨 호스트명(`db`, `postgres` 등)에 `PGSSLMODE=require`가 강제되던 문제를 `resolve_pg_sslmode()`로 정리([dumper.py](../src/war_alarm/backup/dumper.py))하고, Python `Popen.communicate()` 직전 닫힌 `proc.stdin` 플러시 `ValueError` 수정([restorer.py](../src/war_alarm/backup/restorer.py)) 및 드릴 DB명(`war_alarm_drill_test`) 규칙 일치([docker-compose.yml](../docker-compose.yml), [deploy/.env.example](../deploy/.env.example)).
  - `restorer.py`가 `pg_restore` 0이 아닌 종료 코드를 경고로만 삼키던 동작을 `validate_pg_restore_exit()`로 Fail-closed 전환하고(엄격히 분류된 무해 경고 외 모든 오류·혼합 오류·종료 코드 ≥2·비밀번호 미마스킹 전 원시 stderr 파싱 후 마스킹 거부), [Dockerfile](../Dockerfile)에 `postgresql-client-16`을 고정해 `postgres:16-alpine`과 메이저 버전을 일치시킴.
- **클라우드 이관 전 남은 확인 항목**: Task N1-a(대안 A 비암호화 위험 수용)는 공개 스크랩 데이터 전제로 2026-11-15 문서화 완료되었으며(비공개·민감·개인정보 추가 또는 암호화 요구 시 즉시 보류 후 플랫폼 암호화 우선 재검토), 실제 NCP Object Storage `.tflock` 상태 잠금 검증(Task N1-b)은 2026-11-26 검증 완료(6/6 PASS, 로그 `evidence/infra/state_lock_20261126_235806.log`, 절차 `wiki/OPERATIONS.md` §6.3)했으며 첫 `terraform apply` 전 게이트를 통과했습니다.

## 7. 세션 2 인계 상태 요약 (`Task N1` → `Task N2~N3`)

- **완료 사항 (`Task N1-a`)**:
  - 현재 서비스의 주 저장 데이터는 공개된 출처에서 수집한 스크랩 정보이며 비공개 자료·민감·개인정보를 저장 대상으로 하지 않으므로, 현 단계에서는 KVM `g3` + `CB1` 총 100 GB(루트 `30+20+40 GB` + 백업 볼륨 `10 GB`) 구성을 유지하고 VM 블록 디스크에 플랫폼 At-Rest 암호화가 적용되지 않는 위험을 **대안 A(비암호화 위험 수용)**로 확정해 [OPERATIONS.md](OPERATIONS.md#L241-L253) §6.2에 기록했습니다.
  - 이를 암호화된 구성으로 표현하지 않으며, RHV 전환이나 OS 계층 LUKS 도입은 현 단계에서 진행하지 않습니다. 백업 아카이브(`*.enc`) 암호화와 접근 통제는 위험 완화 수단으로 유지하되 VM 디스크 암호화를 대체한다고 간주하지 않습니다. 서비스 자격 증명과 암호화 키는 저장 데이터와 별도로 관리하고 저장소에 커밋하지 않습니다.
  - **재검토 및 배포 보류 조건**: 수집 범위에 비공개 자료, 민감정보 또는 개인정보가 추가되거나 계약·규정상 At-Rest 암호화가 요구되면 인프라 배포(`terraform apply`)를 보류하고 암호화 지원 구성을 다시 검토합니다(NCP 플랫폼 암호화 지원 여부 우선 확인, OS 계층 LUKS는 부팅 잠금 해제·키 관리 방안 마련 후 검토).
- **선행 원칙 및 검증 결과 (`Task N1-b`, 2026-11-26 검증 완료)**:
  - [backend.hcl.example](../terraform/backend.hcl.example)에 KR 리전 콘솔 Object Versioning 확인·이전 버전 저장 용량 과금 유의 및 버킷/오브젝트(`ncp/prod/terraform.tfstate*`) 최소 권한 범위 제한 안내를 보강했습니다.
  - **검증 결과 (2026-11-26)**: 버킷·자격 증명 준비 후 `scripts/infra/verify_state_lock.sh`로 6개 항목 모두 PASS를 확인했습니다 (로그 `evidence/infra/state_lock_20261126_235806.log`). 실행 전 `~/.waralarm/ncp.env`에 체크섬 설정 2줄(`AWS_REQUEST_CHECKSUM_CALCULATION`, `AWS_RESPONSE_CHECKSUM_VALIDATION` = `when_required`)이 필요합니다. 절차·트러블슈팅은 `wiki/OPERATIONS.md` §6.3. (`terraform apply`는 미실행)
  - **로컬 실행 환경 참고**: 현재 호스트(`darwin_arm64`)에 `terraform` CLI(`>= 1.11.0`)가 설치되어 있지 않으며(`terraform/.terraform` 캐시는 `linux_arm64`), 환경 변수 `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY`는 미설정 상태입니다.
- **세션 2 (`Task N2~N3`) 진입 전 선행 실행 항목**:
  1. NCP 콘솔에서 상태 전용 프라이빗 버킷(`Public Access OFF`, KR 리전 버저닝 지원 여부 확인 및 필요 시 `Versioning ON`)과 최소 권한(`ListBucket`, `GetObject`, `PutObject`, `DeleteObject` scoped to 상태 버킷/`ncp/prod/terraform.tfstate*`) Sub Account 키를 준비합니다.
  2. 준비 완료 시점에 `terraform/backend.hcl`(버킷명 등 실제 값 확인, `use_lockfile = true` 유지) 및 `terraform/terraform.tfvars`를 로컬에서 작성하고 `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY`를 환경 변수로 주입합니다.
  3. (완료 2026-11-26) `terraform -chdir=terraform init -backend-config=backend.hcl` 후 `scripts/infra/verify_state_lock.sh`로 `.tflock` 생성·충돌 차단(`Error acquiring the state lock`)·해제를 검증 완료했습니다 (6/6 PASS).
  4. `Task N1-b` 통과(2026-11-26 확인) 후 세션 2(`Task N2~N3`: `terraform plan/apply` 재현성 검증 및 3-VM 기동)로 진입합니다. (`backend.hcl`, `*.tfvars`, `.env`, 키 파일은 절대 커밋 금지)

- 장애 주입 시나리오별 결과: [TEST_PLAN.md](TEST_PLAN.md)

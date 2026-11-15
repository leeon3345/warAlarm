# warAlarm (WAR-ALARM)

OSINT 위기정보 수집·정규화·사건 병합·규칙 기반 판정·중복 방지 알림(Outbox)·관제 API/대시보드 시스템입니다.

---

## 주요 구성요소

- **수집기 (`src/war_alarm/collector/`)**: RSS/Atom 피드 수집, ETag/Last-Modified 조건부 요청, Full Jitter 지수 백오프, 10개 기본 OSINT 출처 시드(활성 8개 · 상류 종료로 비활성 2개)
- **정규화·사건 병합·규칙 엔진 (`src/war_alarm/pipeline/`, `src/war_alarm/engine/`)**: `FOR UPDATE SKIP LOCKED` + `claim_generation` 펜싱 기반 영속 큐, 한반도 전구 지명·좌표 정규화 및 사건 클러스터링, 3축(`action`, `severity`, `verification_status`) 버전 관리 판정
- **알림 아웃박스 (`src/war_alarm/notifier/`)**: 동일 트랜잭션 Outbox 적재, Telegram · Discord · Slack 어댑터 및 비프로덕션 `mock` 채널
- **관제 API · 웹 대시보드 (`src/war_alarm/api/`, `src/war_alarm/web/`)**: FastAPI 읽기 전용 API (`/health/live`, `/health/ready`, `/api/v1/status`, `/api/v1/sources`, `/api/v1/incidents`, `/api/v1/map/incidents`, `/metrics`), Fail-open L2 캐시(`redis://` 또는 비프로덕션 `memory://`), Leaflet/SSR 대시보드(`/`)
- **오케스트레이터 · 백업·복구 (`src/war_alarm/orchestrator/`, `src/war_alarm/backup/`)**: 6시간 암호화 백업, 월간 격리 복구 드릴, 60초 Watchdog 및 SFTP/Heartbeat 모니터링

---

## 로컬 실행 경로

### 1) 오프라인 목(Mock) 환경에서 즉시 실행·검증 (DB/Redis/인터넷 불필요)

임시 SQLite(Alembic `0001`~`0009` 전체 마이그레이션) + `httpx.MockTransport` 오프라인 RSS 피드 + `memory://` L2 캐시 + `mock` 알림 어댑터를 연결해 Stage 1~4 파이프라인과 FastAPI/SSR 엔드포인트를 한 번에 검증합니다. (루트 `demo.db`는 수정하지 않으며 인자로 전달해도 차단됩니다.)

```bash
# 1. 엔드투엔드 오프라인 스모크 검증 (임시 SQLite 사용 후 자동 정리)
.venv/bin/python scripts/run_local_mock.py --smoke

# 2. 샘플 위기 사건이 적재된 로컬 웹 대시보드/API 서버 기동
.venv/bin/python scripts/run_local_mock.py --serve --host 127.0.0.1 --port 8000
```

### 2) 로컬 Docker Compose 전체 스택 (`docker-compose.yml`)

```bash
# (선택) 로컬 개발용 .env 준비
cp .env.example .env

# A. PostgreSQL + Redis(루프백 바인딩)만 기동
docker compose up -d

# B. DB 마이그레이션 + API + Worker + Orchestrator까지 함께 기동
docker compose --profile app up -d
```

- 단일 VM 운영형 Compose 명세는 `deploy/docker-compose.yml` (`db` → `migrate` → `api` → `worker`, `orchestrator`, 상시 메모리 예산 4096 MB)입니다.

### 3) Python 가상환경 직접 실행 (`Python >= 3.12`)

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
cp .env.example .env

# Alembic 마이그레이션 및 개별 프로세스 실행
# (macOS에서 .venv 내 editable .pth 파일에 hidden 플래그가 걸려 임포트가 안 되면 PYTHONPATH=src 지정)
PYTHONPATH=src .venv/bin/alembic upgrade head
PYTHONPATH=src .venv/bin/uvicorn war_alarm.api.app:create_app --factory --host 127.0.0.1 --port 8000
PYTHONPATH=src .venv/bin/python -m war_alarm.worker --once --seed-sources
PYTHONPATH=src .venv/bin/python -m war_alarm.orchestrator --daemon
PYTHONPATH=src .venv/bin/war-alarm --help
```

---

## 로컬 검증 범위와 클라우드 검증 필요 범위

- **완전 오프라인·재현 가능 검증 (외부 네트워크 불필요)**:
  - 오프라인 단위·통합 회귀 테스트: `.venv/bin/pytest -q -rs` (`439 passed, 30 skipped`) 및 Docker PostgreSQL 16 연동 전체 테스트 (`WAR_ALARM_TEST_DATABASE_URL` 지정 시 **`469 passed, 0 skipped`**)
  - 오프라인 E2E 스모크: `.venv/bin/python scripts/run_local_mock.py --smoke` (`httpx.MockTransport` 오프라인 RSS 피드 + SQLite + `memory://` 캐시 + `mock` 알림)
  - Alembic 스키마 검증: SQLite `upgrade head` / `downgrade base` 왕복, `0001`~`0005`의 SQLite 전용 방언 분기를 통한 PostgreSQL `upgrade`/`downgrade` DDL `HEAD` 대비 바이트 동일성, Compose 문법 검증(`docker-compose config -q`)
- **로컬 Docker 통제 통합 확인 (외부 OSINT 피드 통신 및 2-PG16 교차 복구 포함)**:
  - `docker compose --profile app up -d --build --wait`: `postgres:16-alpine` · `redis:7.4-alpine` · `migrate` (`0001`→`0009`, `Exited 0`) · `api` · `worker` · `orchestrator` 실연동, `worker`의 실제 외부 피드 수집(`sources=10`, `source_records=272`, `incidents=270` 관측), Redis L2 캐시 히트/미스(`79.03 ms` → `1.98~4.09 ms`) 및 Redis 중단 시 Fail-open(`HTTP 200`, `x-redis-cache: error` → 재기동 후 `hit`), Prometheus `/metrics` 실노출 확인
  - 독립 2-PostgreSQL 16 교차 백업·암호화·복구 드릴(`postgres:16-alpine` 별도 포트 `15432`/`15433`·별도 볼륨·상이한 `system_identifier` + 컨테이너 내 `pg_dump`/`pg_restore 16.16`): `BackupService.create_backup(run_sftp=False)` AES-256-GCM/HKDF 스트리밍 백업 → 격리 드릴 인스턴스 교차 복원(`pg_restore exit code 0`, 경고 0건, `alembic_version=0009_t13_incident_event_time`), 10개 테이블 행 수 완전 일치, 임시 드릴 DB 생성/삭제, 손상 아카이브 및 동일 클러스터 ID Fail-closed 거부 확인 (SFTP 오프사이트 전송 제외 로컬 구간 실검증)
- **NCP 클라우드/외부 연동에서 나중에 확인 필요 (`terraform apply` 전 게이트 포함)**:
  - `apply` 전 필수 확인 게이트: NCP 블록/Object Storage At-Rest 암호화 범위 수용 결정 및 실제 NCP Object Storage `.tflock` 상태 잠금 검증, Terraform `init/plan/apply`
  - NCP 3-VM(`lb-mon`, `web01`, `web02-data`) 실배포, Paramiko SFTP 백업 서버 연동·클라우드 환경 교차 복구 리허설, k6 부하/페일오버 실측

---

## 문서 안내

- [wiki/HOME.md](wiki/HOME.md) — 시스템 개요 및 위키 인덱스
- [wiki/PROJECT_STATUS.md](wiki/PROJECT_STATUS.md) — 구현 상태, 로컬 개발·Docker Compose 절차, 테스트 현황
- [wiki/TASKS.md](wiki/TASKS.md) — Task 목록 및 산출물 매핑
- [wiki/OPERATIONS.md](wiki/OPERATIONS.md) — 운영·백업·복구·NCP 원격 상태 점검 런북
- [wiki/TEST_PLAN.md](wiki/TEST_PLAN.md) — 장애 주입 테스트 시나리오
- [wiki/DECISIONS.md](wiki/DECISIONS.md) — 아키텍처 결정 기록(ADR)

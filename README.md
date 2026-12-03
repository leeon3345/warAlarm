# warAlarm (WAR-ALARM)

OSINT 위기정보 수집·정규화·사건 병합·규칙 기반 판정·중복 방지 알림(Outbox)·관제 API/대시보드 시스템입니다.

- **공개 저장소**: `[공개 전환 후 기입]` — **공개로 바꾸기 전에 반드시 gitleaks를 다시 실행**하세요. 워크트리가 아니라 **일반 `git clone` 사본**에서 `gitleaks detect`를 돌려야 합니다(워크트리에서는 스캔이 실패해도 "no leaks found"가 출력됩니다). `scripts/package_submission.sh`가 같은 방식으로 검사합니다.
- **리포트**: [`docs/REPORT.md`](docs/REPORT.md) · PDF [`docs/REPORT.pdf`](docs/REPORT.pdf) (`scripts/build_report_pdf.sh`) · 배포 당일 런북 [`docs/DEPLOY_RUNBOOK.md`](docs/DEPLOY_RUNBOOK.md) · 시나리오 [`scenarios/`](scenarios/)
- **배포 대상 태그**: `release-2026-12-rc4` (이 태그의 코드로 한 번만 배포·실측; `scripts/deploy/go.sh` 래퍼 포함)

### 주요 수치 (실측 당일에 채움)

| 지표 | 목표(SLO) | 결과 |
| :--- | :--- | :--- |
| 피크 RPS (`k6`, `cache_on`) | 위기 가정 150 req/s 이상 처리 | `[실측 대기]` |
| `/api/v1/incidents` p95 | ≤ 300 ms | `[실측 대기]` |
| `/api/v1/map/incidents` p95 | ≤ 150 ms | `[실측 대기]` |
| 오류율 | < 1 % | `[실측 대기]` |
| 페일오버(`vm-web01` 정지) 안정화 시간 | ≤ 30 s, 장애 구간 실패 0건 | `[실측 대기]` |
| RPO / RTO | ≤ 6시간 / ≤ 30분 | `[실측 대기]` |
| 월 비용 | 공식 요금표로 추정(리포트 §8.1) | `[실측 대기]` |

로컬에서 이미 확인한 값: PostgreSQL 포함 pytest **835 passed, 0 skipped**, `scripts/verify_all.py` 전 게이트 PASS, Chromium·WebKit 교차 브라우저 점검 16/16 PASS(2026-11-27, `release-2026-12-rc2`).

---

## 주요 구성요소

- **수집기 ([`src/war_alarm/collector/`](src/war_alarm/collector/))**: RSS/Atom(`RSSCollectorAdapter`) 및 JSON Feed/API(`JSONCollectorAdapter`) 수집, 커서 페이지네이션 전달/종료 가드, `ETag`/`Last-Modified` 조건부 요청, Full Jitter 지수 백오프, 10개 기본 OSINT 출처 시드(활성 8개 · 상류 종료로 비활성 2개)
- **정규화·사건 병합·규칙 엔진 ([`src/war_alarm/pipeline/`](src/war_alarm/pipeline/), [`src/war_alarm/engine/`](src/war_alarm/engine/))**: `FOR UPDATE SKIP LOCKED` + `claim_generation` 펜싱 기반 영속 큐, 한반도 전구 지명·좌표 정밀도(`exact`/`representative`/`area`) 정규화 및 사건 클러스터링, 3축(`action`, `severity`, `verification_status`) 버전 관리 판정
- **알림 아웃박스 ([`src/war_alarm/notifier/`](src/war_alarm/notifier/))**: 동일 트랜잭션 Outbox 적재, Telegram · Discord · Slack 어댑터 및 비프로덕션 `mock` 채널
- **관제 API · 웹 대시보드 ([`src/war_alarm/api/`](src/war_alarm/api/), [`src/war_alarm/web/`](src/war_alarm/web/))**: FastAPI 읽기 전용 API (`/health/live`, `/health/ready`, `/api/v1/status`, `/api/v1/sources`, `/api/v1/incidents`, `/api/v1/map/incidents`, `/api/v1/alerts/status`, `/metrics`), Fail-open L2 캐시(`redis://` 또는 비프로덕션 `memory://`), Leaflet/SSR 상황판 대시보드(`/`, 위험 지표 요약 보드, 좌표 정밀도·검토 상태 구분, 다축 필터·커서 로딩, `unlocated_events` 보조 패널, 15초 실시간 폴링 및 동기화 상태 표시) 및 사건 상세 화면(`/incidents/{id}`)
- **오케스트레이터 · 백업·복구 · CLI ([`src/war_alarm/orchestrator/`](src/war_alarm/orchestrator/), [`src/war_alarm/backup/`](src/war_alarm/backup/), [`src/war_alarm/cli.py`](src/war_alarm/cli.py))**: 6시간 암호화 백업(HKDF/AES-256-GCM), 월간 격리 복구 드릴, 60초 Watchdog 및 SFTP/Heartbeat 모니터링, 운영 CLI(`war-alarm incidents mark-stale`, `incidents recalculate-map`, `alerts requeue-dead-letter`, `gazetteer audit`, `backup fetch-sftp`)

---

## 저장소 폴더 구조

```text
warAlarm/
├── src/war_alarm/               # 애플리케이션 핵심 Python 패키지
│   ├── api/                     # FastAPI 앱, 읽기 전용 REST v1 엔드포인트, L2 캐시, Prometheus 지표
│   ├── web/                     # SSR 상황판/상세 HTML 템플릿 및 프론트엔드 정적 자산(CSS/JS)
│   ├── collector/               # RSS/JSON 수집 어댑터, HTTP 클라이언트, 재시도·스케줄러, 시드 정의
│   ├── pipeline/                # 원문 정규화, 본문 추출, 사건 클러스터링, 영속 처리 워커
│   ├── engine/                  # 사건 연결기(Linker), 규칙 정의·위험 분야 분류·평가 엔진
│   ├── notifier/                # AlertOutbox 배달 워커 및 Telegram/Webhook(Discord·Slack)/Mock 어댑터
│   ├── orchestrator/            # 백업·복구 드릴·Watchdog 주기 작업 스케줄러 및 데몬 CLI
│   ├── backup/                  # pg_dump/pg_restore, AES-256-GCM 스트리밍 암호화, SFTP 전송, 보존 정책
│   ├── monitoring/              # 파이프라인 Watchdog, 외부 Heartbeat 핑거, 보안 헬퍼
│   ├── db/                      # SQLAlchemy 2.0 ORM 모델, 트랜잭션 리포지토리, 세션 팩토리
│   ├── domain/                  # Enum, Pydantic 값 객체, 중복키/UTC 유틸, 한반도 가제티어 좌표
│   ├── config.py                # Pydantic Settings 환경 설정 및 유효성 검증
│   ├── cli.py                   # `war-alarm` 운영 CLI (지도 재계산, 데드레터 재인큐, 가제티어 감사, SFTP 복구)
│   ├── worker.py                # 4단계(수집→정규화→평가→알림) 통합 파이프라인 워커 데몬
│   └── repositories.py          # 지도/대시보드 조회용 DB 리포지토리 함수 재노출 래퍼
├── migrations/                  # Alembic 스키마 마이그레이션 (`0001` ~ `0013`)
├── deploy/                      # 단일 VM Docker Compose, OCI 1-VM Terraform, NCP 3-VM 노드별 스택 구성
│   ├── docker-compose.yml       # 단일 VM 운영형 Compose 명세 (`db` → `migrate` → `api`/`worker`/`orchestrator`)
│   ├── terraform/               # Oracle Cloud(OCI) 단일 VM 기본 Terraform IaC (T12)
│   └── ncp/                     # NCP 3-VM 분산 구성 (`lb-mon/`, `web01/`, `web02-data/`)
├── terraform/                   # NCP 3-VM 운영 인프라 Terraform IaC (`ncloud_*`) 및 보안/용량 정책 검증
│   └── policies/                # NACL, 포트 노출 금지, CB1 100GB 스토리지 예산 정적 정책
├── scripts/                     # 오프라인 목 실행기, 가제티어/클러스터링 검증 스크립트, k6 부하 테스트
│   ├── loadtest/                # k6 부하 테스트 스크립트 및 NCP 벤치마크 실행 셸
│   └── output/                  # 가제티어 Wikidata 검증 리포트(JSON/MD) 및 클러스터링 측정 결과 아티팩트
├── tests/                       # pytest 단위·통합·거버넌스 테스트 스위트 (`test_*.py` 23개)
│   └── fixtures/                # 오프라인 테스트용 RSS/XML 샘플 피드 (`multisource_20261108/`, `yonhap_northkorea_83.xml`)
├── wiki/                        # 프로젝트 운영 런북, 상태, 결정(ADR), 태스크 및 세션 인계 문서
├── docs/                        # NCP 3-VM 아키텍처 전환 및 고가용성 검증 리포트 초안 (`REPORT.md`)
├── tasks/                       # 단계별 구현 보고서 (`T04_TASK.md` ~ `T13_TASK.md`)
├── Dockerfile                   # PostgreSQL 16 클라이언트 포함 프로덕션 멀티서비스 이미지
├── docker-compose.yml           # 로컬 개발용 Docker Compose 스택 (`postgres`, `redis`, `app` 프로파일)
├── alembic.ini                  # Alembic 마이그레이션 설정
├── pyproject.toml               # 패키지 메타데이터, 의존성, `war-alarm` 콘솔 엔트리포인트, pytest 설정
├── demo.db                      # 로컬 샘플 SQLite 스냅샷 (목 스모크 실행 시 변경 차단 대상)
├── backups/                     # 로컬 백업 출력 디렉터리 (`.gitkeep` 제외 실아카이브 gitignore 대상)
├── ai-log.md                    # 개발 과정 작업 이력 로그
├── LICENSE                      # 프로젝트 라이선스
└── THIRD_PARTY.md               # 서드파티 라이선스 고지
```

### 폴더별 상세 내용

#### 1) 애플리케이션 핵심 패키지 (`src/war_alarm/`)

| 경로 | 주요 파일 | 역할 및 포함 내용 |
| :--- | :--- | :--- |
| [`src/war_alarm/api/`](src/war_alarm/api/) | `app.py`, `routes.py`, `v1/*`, `schemas/*`, `cache.py`, `metrics.py`, `deps.py`, `errors.py` | FastAPI 애플리케이션 팩토리, `/health/live`·`/health/ready`·`/api/v1/{status,sources,incidents,map/incidents,alerts/status}` 라우트, Redis L2 Fail-open 캐시, Prometheus `/metrics` 계측 |
| [`src/war_alarm/web/`](src/war_alarm/web/) | `router.py`, `templates/{base,dashboard,incident_detail}.html`, `static/css/dashboard.css`, `static/js/dashboard.js` | SSR 상황판(`/`) 및 사건 상세(`/incidents/{id}`) 화면, Leaflet 지도 정밀도 마커·범례, 위험 지표 요약 보드, 다축 필터·커서 페이지네이션, 15초 실시간 폴링 |
| [`src/war_alarm/collector/`](src/war_alarm/collector/) | `base.py`, `http_client.py`, `feed_parser.py`, `rss_adapter.py`, `json_adapter.py`, `retry.py`, `scheduler.py`, `seed.py`, `service.py` | 출처 유형별 수집 어댑터(`RSSCollectorAdapter`, `JSONCollectorAdapter`), `ParserType.JSON` 자동 디스패치, 커서 페이지네이션, 조건부 요청·응답 크기 제한, Full Jitter 백오프, 기본 OSINT 출처 10종 시드 |
| [`src/war_alarm/pipeline/`](src/war_alarm/pipeline/) | `base.py`, `normalizer.py`, `fulltext.py`, `clustering.py`, `worker.py` | 72시간 신선도 게이트, 한국어/영문 전구 지명 정규화, 본문 추출, 동일 사건 클러스터링, 영속 큐 정규화 워커 |
| [`src/war_alarm/engine/`](src/war_alarm/engine/) | `base.py`, `linker.py`, `rules.py`, `evaluator.py`, `service.py` | 2시간 윈도우 사건 병합(`IncidentLinker`), 버전 관리 규칙(`R001`~`R008`) 및 5대 위험 분야 분류(`RISK_DOMAIN_RULES`), 3축 평가 및 Outbox 적재 |
| [`src/war_alarm/notifier/`](src/war_alarm/notifier/) | `base.py`, `worker.py`, `telegram_adapter.py`, `webhook_adapter.py`, `mock_adapter.py` | `AlertOutbox` 상태 머신 기반 중복 억제 알림 전송 워커, Telegram·Discord·Slack 어댑터, 비프로덕션 `mock` 어댑터 |
| [`src/war_alarm/backup/`](src/war_alarm/backup/) | `service.py`, `dumper.py`, `restorer.py`, `crypto.py`, `retention.py`, `sftp.py` | PostgreSQL 논리 백업·격리 복구 검증(`validate_pg_restore_exit`), HKDF/AES-256-GCM 암호화, GFS 보존 정책, Paramiko SFTP Chroot 업로드/다운로드 |
| [`src/war_alarm/monitoring/`](src/war_alarm/monitoring/) | `watchdog.py`, `heartbeat.py`, `lifecycle.py`, `security.py` | 4개 파이프라인 단계 SLA 감시 Watchdog, 외부 Heartbeat(BetterStack/Healthchecks.io/Webhook), 민감정보 마스킹 |
| [`src/war_alarm/orchestrator/`](src/war_alarm/orchestrator/) | `scheduler.py`, `job.py`, `cli.py`, `__main__.py` | 백업·복구 드릴·Watchdog 주기 스케줄링 및 `--once`/`--job`/`--daemon` 실행 엔트리포인트 |
| [`src/war_alarm/db/`](src/war_alarm/db/) | `base.py`, `models.py`, `session.py`, `repositories.py` | `sources`, `source_state`, `source_records`, `incidents`, `alert_outbox` 등 10개 테이블 ORM 모델 및 트랜잭션 리포지토리 |
| [`src/war_alarm/domain/`](src/war_alarm/domain/) | `enums.py`, `models.py`, `keys.py`, `coordinates.py` | 상태 Enum, Pydantic 도메인 계약, 3계층 중복키/URL 정규화/UTC 검증, `KOREA_THEATER_GAZETTEER` 한반도 전구 좌표 사전 |
| 루트 모듈 (`src/war_alarm/`) | `config.py`, `cli.py`, `worker.py`, `repositories.py` | `Settings` 환경변수 검증, `war-alarm` 관리 CLI, 통합 파이프라인 데몬, 대시보드 리포지토리 재노출 |

#### 2) 데이터베이스 마이그레이션 (`migrations/`)
- `env.py`, `script.py.mako`: Alembic 실행 환경 및 마이그레이션 템플릿 (`Settings.database_url` 연동)
- `versions/`:
  - `0001_initial_schema.py`: 초기 핵심 테이블 및 인덱스 생성
  - `0002_t03_source_state_fields.py`: 출처 상태 체크포인트·ETag·임대 잠금 필드
  - `0003_t04_record_normalization.py`: 정규화 상태·지명 추출·처리 큐 컬럼
  - `0004_t05_incident_linking_state.py`: 사건 병합 상태·규칙 평가 필드
  - `0005_t06_alert_outbox_fencing_and_delivery_telemetry.py`: 알림 Outbox `claim_generation` 펜싱·전송 텔레메트리
  - `0006_t08_pipeline_stage_heartbeats.py`: 단계별 하트비트 테이블(`pipeline_stage_heartbeats`)
  - `0007_t13_map_eligibility_fields.py` ~ `0009_t13_incident_event_time.py`: 지도 적격성(`map_eligible`), `report_kind`, 사건 기준 `event_time`
  - `0010_t16_alert_prefs.py` ~ `0013_t21_correction_kind.py`: 알림 수신 설정, 텔레메트리 스냅샷, 정정 보도(`correction_note`/`corrected_at`), 정정 종류(`correction_kind`)

#### 3) 배포 및 인프라 구성 (`deploy/`, `terraform/`)
- **`deploy/docker-compose.yml`**: 단일 Ubuntu VM용 Compose (`db` → `migrate` → `api`, `worker`, `orchestrator`, 루프백 포트 바인딩 및 메모리 상한 4096 MB)
- **`deploy/ncp/`**: NCP 3-VM 분산 배포 구성
  - `lb-mon/`: Public VM용 `Nginx`(L7 로드밸런싱/L1 캐시), `Tinyproxy`(화이트리스트 기반 아웃바운드 프록시), `Prometheus`/`Alertmanager`/`Grafana`, `sshd` Chroot SFTP + `systemd` 백업 아카이브 타이머 및 부트스트랩 스크립트
  - `web01/`: Private 웹 VM용 `api #1` + `Redis 7.4` + `node_exporter` + 부트스트랩 스크립트
  - `web02-data/`: Private 데이터/워커 VM용 `migrate` + `PostgreSQL 16` + `api #2` + `worker` + `orchestrator` + 부트스트랩 스크립트
- **`deploy/terraform/`**: OCI A1 Flex 단일 VM용 기본 Terraform 구성 (`main.tf`, `variables.tf`, `outputs.tf`, `versions.tf`)
- **`terraform/`**: NCP 3-VM 프로덕션 인프라 Terraform 코드 (`main.tf`, `variables.tf`, `outputs.tf`, `versions.tf`, `backend.hcl.example`, `terraform.tfvars.example`) 및 정적 컴플라이언스 정책(`terraform/policies/`)

#### 4) 실행·검증·벤치마크 스크립트 (`scripts/`)
- [`scripts/deploy/`](scripts/deploy/): NCP 배포 파이프라인(SSH 부트스트랩, 이미지 반입, 설정·환경 파일·인증서 배포, 단계별 기동, 스모크) — 사용법은 [`docs/DEPLOY_RUNBOOK.md`](docs/DEPLOY_RUNBOOK.md)
- [`scripts/build_report_pdf.sh`](scripts/build_report_pdf.sh), [`scripts/package_submission.sh`](scripts/package_submission.sh): 리포트 PDF 생성, 제출 zip 패키징(제외 패턴 검사 + 일반 clone 기반 gitleaks)
- [`scripts/run_local_mock.py`](scripts/run_local_mock.py): SQLite + `httpx.MockTransport` + `memory://` 캐시 기반 완전 오프라인 스모크(`--smoke`) 및 로컬 대시보드 서버(`--serve`)
- [`scripts/verify_gazetteer_wikidata.py`](scripts/verify_gazetteer_wikidata.py): `KOREA_THEATER_GAZETTEER` 좌표와 Wikidata Q-ID/P625 좌표 검증 도구
- [`scripts/analyze_cluster_alert_suppression.py`](scripts/analyze_cluster_alert_suppression.py), [`scripts/analyze_linker_vs_cluster.py`](scripts/analyze_linker_vs_cluster.py), [`scripts/measure_multisource_corroboration.py`](scripts/measure_multisource_corroboration.py), [`scripts/verify_b_prime_stage.py`](scripts/verify_b_prime_stage.py): 클러스터링·복수 출처 교차검증·Stage B' 정량 분석 스크립트
- [`scripts/loadtest/`](scripts/loadtest/): `k6_waralarm_loadtest.js` 및 `run_ncp_benchmark.sh` 부하 테스트 스크립트
- [`scripts/output/`](scripts/output/): `gazetteer_wikidata_verification.{json,md}` 등 정적 검증 리포트 및 수치 측정 산출물

#### 5) 테스트 스위트 (`tests/`)
- `conftest.py`: PostgreSQL 격리 테스트 DB(`WAR_ALARM_TEST_DATABASE_URL`) 및 Alembic 세션 픽스처
- `fixtures/`: 오프라인 RSS XML 테스트 픽스처(`multisource_20261108/*.xml`, `yonhap_northkorea_83.xml`)
- **테스트 모듈 (`test_*.py` 23개)**:
  - 수집/피드: `test_collector.py`, `test_checkpoint_and_state.py`, `test_seed_sources_and_usfk_vocabulary.py`
  - 정규화/지리/신선도: `test_normalization_and_queue.py`, `test_gazetteer_normalization.py`, `test_sea_area_homonym_mapping.py`, `test_article_age_gate_and_map_filtering.py`, `test_cross_source_clustering.py`, `test_korea_theater_filter_and_discord.py`
  - 엔진/알림/장애: `test_engine_and_linking.py`, `test_alert_outbox_and_notifier.py`, `test_heartbeat_and_watchdog.py`, `test_integrated_fault_injection.py`
  - API/대시보드/지도: `test_api_and_dashboard.py`, `test_map_api_and_coordinates.py`, `test_local_runtime_completeness.py`
  - 도메인/스키마/백업/인프라: `test_domain_and_config.py`, `test_schema_and_constraints.py`, `test_backup_and_recovery.py`, `test_scheduler_and_orchestrator.py`, `test_ncp_app_extensions.py`, `test_ncp_infra_and_deploy.py`, `test_deployment_and_governance.py`

#### 6) 문서 및 작업 기록 (`wiki/`, `docs/`, `tasks/`)
- [`wiki/`](wiki/): 시스템 아키텍처 위키 인덱스(`HOME.md`), 현황(`PROJECT_STATUS.md`), 태스크(`TASKS.md`), 운영·DR 런북(`OPERATIONS.md`), 장애 테스트 계획(`TEST_PLAN.md`), ADR(`DECISIONS.md`), 설계 기준(`PROJECT_GUIDELINE.md`), 세션 인계(`SESSION_HANDOFF.md`)
- [`docs/REPORT.md`](docs/REPORT.md) / [`docs/REPORT.pdf`](docs/REPORT.pdf): NCP 3-VM 아키텍처 전환 및 고가용성 검증 리포트(초안, 실측 후 완성) · [`docs/DEPLOY_RUNBOOK.md`](docs/DEPLOY_RUNBOOK.md): 배포 당일 런북
- [`scenarios/`](scenarios/): 운영 시나리오 S1(`vm-web01` 정지), S4(더미 시크릿·비인가 아웃바운드)
- [`tasks/`](tasks/): `T04_TASK.md` ~ `T13_TASK.md` 단계별 작업 요약 및 완료 보고서

---

## 로컬 실행 경로

### 1) 오프라인 목(Mock) 환경에서 즉시 실행·검증 (DB/Redis/인터넷 불필요)

임시 SQLite(Alembic `0001`~`0013` 전체 마이그레이션) + `httpx.MockTransport` 오프라인 RSS 피드 + `memory://` L2 캐시 + `mock` 알림 어댑터를 연결해 Stage 1~4 파이프라인과 FastAPI/SSR 엔드포인트를 한 번에 검증합니다. (루트 `demo.db`는 수정하지 않으며 인자로 전달해도 차단됩니다.)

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

### 3) Python 가상환경 직접 실행 (**기준 Python 3.12**)

> 컨테이너 이미지(`Dockerfile`)와 CI(`infra-ci.yml`)는 **Python 3.12**를 씁니다. 로컬에서는 3.14에서도 동작하지만 제출·배포 기준은 3.12입니다.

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
  - 오프라인 단위·통합 회귀 테스트: `.venv/bin/pytest -q` (오프라인 `768 passed, 54 skipped`, 2026-11-27 `rc2` 기준, 경고 0건; `@pytest.mark.postgres` 30건은 `WAR_ALARM_TEST_DATABASE_URL` 연동 시 실행되며 2026-11-15 Docker PostgreSQL 16 기준 당시 전체 469건 전수 통과 확인)
  - 오프라인 E2E 스모크: `.venv/bin/python scripts/run_local_mock.py --smoke` (`httpx.MockTransport` 오프라인 RSS 피드 + SQLite + `memory://` 캐시 + `mock` 알림)
  - Alembic 스키마 검증: SQLite `upgrade head` / `downgrade base` 왕복, `0001`~`0005`의 SQLite 전용 방언 분기를 통한 PostgreSQL `upgrade`/`downgrade` DDL `HEAD` 대비 바이트 동일성, Compose 문법 검증(`docker-compose config -q`)
- **로컬 Docker 통제 통합 확인 (외부 OSINT 피드 통신 및 2-PG16 교차 복구 포함)**:
  - `docker compose --profile app up -d --build --wait`: `postgres:16-alpine` · `redis:7.4-alpine` · `migrate` (`0001`→`0013`, `Exited 0`) · `api` · `worker` · `orchestrator` 실연동, `worker`의 실제 외부 피드 수집(`sources=10`, `source_records=272`, `incidents=270` 관측), Redis L2 캐시 히트/미스(`79.03 ms` → `1.98~4.09 ms`) 및 Redis 중단 시 Fail-open(`HTTP 200`, `x-redis-cache: error` → 재기동 후 `hit`), Prometheus `/metrics` 실노출 확인
  - 독립 2-PostgreSQL 16 교차 백업·암호화·복구 드릴(`postgres:16-alpine` 별도 포트 `15432`/`15433`·별도 볼륨·상이한 `system_identifier` + 컨테이너 내 `pg_dump`/`pg_restore 16.16`): `BackupService.create_backup(run_sftp=False)` AES-256-GCM/HKDF 스트리밍 백업 → 격리 드릴 인스턴스 교차 복원(`pg_restore exit code 0`, 경고 0건, `alembic_version=0009_t13_incident_event_time`), 10개 테이블 행 수 완전 일치, 임시 드릴 DB 생성/삭제, 손상 아카이브 및 동일 클러스터 ID Fail-closed 거부 확인 (SFTP 오프사이트 전송 제외 로컬 구간 실검증)
- **NCP 클라우드/외부 연동에서 나중에 확인 필요 (`terraform apply` 전 게이트 포함)**:
  - `apply` 전 필수 확인 게이트: NCP 블록/Object Storage At-Rest 암호화 범위 수용 결정(`N1-a` 완료) 및 실제 NCP Object Storage `.tflock` 상태 잠금 검증(`N1-b` 환경 준비 후 진행), Terraform `init/plan/apply`
  - NCP 3-VM(`lb-mon`, `web01`, `web02-data`) 실배포, Paramiko SFTP 백업 서버 연동·클라우드 환경 교차 복구 리허설, k6 부하/페일오버 실측

---

## 문서 안내

- [wiki/HOME.md](wiki/HOME.md) — 시스템 개요 및 위키 인덱스
- [wiki/PROJECT_STATUS.md](wiki/PROJECT_STATUS.md) — 구현 상태, 로컬 개발·Docker Compose 절차, 테스트 현황
- [wiki/TASKS.md](wiki/TASKS.md) — Task 목록 및 산출물 매핑
- [wiki/OPERATIONS.md](wiki/OPERATIONS.md) — 운영·백업·복구·NCP 원격 상태 점검 런북
- [wiki/TEST_PLAN.md](wiki/TEST_PLAN.md) — 장애 주입 테스트 시나리오
- [wiki/DECISIONS.md](wiki/DECISIONS.md) — 아키텍처 결정 기록(ADR)

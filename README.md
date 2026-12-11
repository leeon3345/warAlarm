# warAlarm (WAR-ALARM)

이미 보도·발표된 한반도·동북아 및 글로벌 공개 위기정보(OSINT)를 주기 수집·정규화·사건 병합·규칙/AI 이중 판정·중복 방지 알림(Outbox)으로 구조화해 상황판으로 전달하는 관제 시스템입니다. *(사건을 미리 예측하는 조기경보나 투자·종목 추천 서비스가 아닌, 공개 사실 기반 등급 분류·정리 전용 서비스입니다.)*

- **공개 저장소**: `[공개 전환 후 기입]` *(+2점 가산 항목)* — **공개로 바꾸기 전에 반드시 gitleaks를 다시 실행**하세요. 워크트리가 아니라 **일반 `git clone` 사본**에서 `gitleaks detect`를 돌려야 합니다(워크트리에서는 스캔이 실패해도 "no leaks found"가 출력됩니다). `scripts/package_submission.sh`가 같은 방식으로 검사합니다.
- **시연 영상**: 제출 zip의 [`demo/warAlarm_demo.mp4`](demo/warAlarm_demo.mp4) (3분 20초 · 1080p · 자막 포함 · 공인 IP·계정 정보·외부 사이트 광고 가림) · 온라인: `[유튜브 일부공개 링크 기입]`
- **리포트**: [`docs/REPORT.md`](docs/REPORT.md) · PDF [`docs/REPORT.pdf`](docs/REPORT.pdf) (`scripts/build_report_pdf.sh`) · 채점 대조표 [`docs/GRADING_CHECKLIST.md`](docs/GRADING_CHECKLIST.md) · 채우기 지도 [`docs/REPORT_FILL_MAP.md`](docs/REPORT_FILL_MAP.md)
- **운영 · 시나리오**: 배포 당일 런북 [`docs/DEPLOY_RUNBOOK.md`](docs/DEPLOY_RUNBOOK.md) · 시나리오 [`scenarios/`](scenarios/)
- **배포 대상 태그**: `release-2026-12-rc4` (이 태그로 2026-12-06~07 NCP에 배포·실측 후 전부 `destroy`. 실측 후 고친 3건(지표 경로 라벨, `proxy_denied` 분류, preflight `ADMIN_SSH_CIDR` 대조)은 `main`에만 있고 재배포하지 않음)

![WarAlarm 3-VM 아키텍처 구성도](docs/img/diagram_01.svg)

### 주요 수치 (NCP 실측 2026-12-06~07)

| 지표 | 목표(SLO) | 결과 |
| :--- | :--- | :--- |
| 처리량 (`k6` 20 VU, `cache_on`) | 위기 가정 150 req/s 근접 | **131.4 RPS**, 실패 0 % (baseline 99.2 RPS) |
| `/api/v1/incidents` p95 | ≤ 300 ms | ✅ **90.5 ms** |
| `/api/v1/map/incidents` p95 | ≤ 150 ms | ✅ **44.1 ms** (캐시 OFF 190.9 ms, nginx L1 적중 약 99 %) |
| 오류율 | < 1 % | ✅ **0 %** (baseline·cache_on·failover) |
| 페일오버(`vm-web01` 정지) | ≤ 30 s, 장애 구간 실패 0건 | ✅ **실패 0건, 안정화 1.19 s** |
| RPO / RTO | ≤ 6시간 / ≤ 30분 | ✅ **10 s / 1.6 s** (복구 드릴, 13개 테이블 행 수 일치) |
| 재현성 | `apply` → `destroy` → 재`apply` | 295 s → 353 s → 294 s, 콘솔 수동 생성 0건 |
| 비용 (VAT 별도) | 월 비용·사용자당 비용 | 월 약 **267,600원**(s2-g3a × 3), 사용자당 평시 약 5,350원 · 실청구 **1,380원**(3.9시간) |

로컬 검증: PostgreSQL 16 포함 pytest **1,077 passed, 26 skipped**(skip은 브라우저·shellcheck 미설치, `evidence/ci/pytest_pg_20261211.txt`), Checkov **42 / 0 / 7**, `.tflock` 상태 잠금 6/6 PASS.


---

## 주요 구성요소

- **수집기 ([`src/war_alarm/collector/`](src/war_alarm/collector/))**: RSS/Atom(`RSSCollectorAdapter`) 및 JSON Feed/API(`JSONCollectorAdapter`) 수집, 커서 페이지네이션 전달/종료 가드, `ETag`/`Last-Modified` 조건부 요청, Full Jitter 지수 백오프, **30개 기본 OSINT 출처 시드(활성 27 · 공식 11 · 상류 종료 등으로 비활성 3)**
- **정규화·사건 병합·규칙/AI 이중 판정 ([`src/war_alarm/pipeline/`](src/war_alarm/pipeline/), [`src/war_alarm/engine/`](src/war_alarm/engine/))**: `FOR UPDATE SKIP LOCKED` + `claim_generation` 펜싱 기반 영속 큐, 한반도·글로벌 2계층 가제티어 좌표 정밀도(`exact`/`representative`/`area`) 정규화, 정정 보도 2분류(`경보 문자 정정`/`정정 보도`), 4대 위험 분야(`war_geopolitics`·`finance_macro`·`cyber_security`·`disease_health`), 결정론적 규칙 엔진 + 무료 Gemini REST(`store=false`, Fail-Open, 7일 디스크 캐시) 및 AI 이견 보류 정책
- **알림 아웃박스 ([`src/war_alarm/notifier/`](src/war_alarm/notifier/))**: 동일 트랜잭션 Outbox 적재, Discord 웹훅 어댑터(토픽 채널 5개, 운영에서 연결된 유일한 채널) 및 비프로덕션 `mock` 채널 (Telegram 어댑터 코드는 남아 있으나 미사용)
- **관제 API · 웹 대시보드 ([`src/war_alarm/api/`](src/war_alarm/api/), [`src/war_alarm/web/`](src/war_alarm/web/))**: FastAPI API (`/health/live`, `/health/ready`, `/api/v1/{status,sources,incidents,map/incidents,alerts/status,analysis/maritime}`, `/metrics`), Fail-open L2 캐시(`redis://` 또는 비프로덕션 `memory://`), **관리 표면 503 fail-closed**(production에서 `WAR_ALARM_ADMIN_PASSWORD` 미설정 시 `/admin`·`PUT /api/v1/alerts/preferences` 차단 및 `/docs`·`/openapi.json` 비활성), 자체 호스팅 `Leaflet 1.9.4` + 인라인 SVG 차트 대시보드(`/`, `/about`, `/incidents/{id}`, `/admin`)
- **오케스트레이터 · 백업·복구 · CLI ([`src/war_alarm/orchestrator/`](src/war_alarm/orchestrator/), [`src/war_alarm/backup/`](src/war_alarm/backup/), [`src/war_alarm/cli.py`](src/war_alarm/cli.py))**: 6시간 암호화 백업(HKDF/AES-256-GCM + Paramiko SFTP Chroot), 격리 복구 드릴(`db-drill` + 13개 테이블 행 수 대조), 60초 Watchdog 및 운영 CLI(`war-alarm`)

---

## 저장소 폴더 구조

```text
warAlarm/
├── src/war_alarm/               # 애플리케이션 핵심 Python 패키지 (과제 구성: app/)
│   ├── api/                     # FastAPI 앱, REST v1 엔드포인트, L2 캐시, Prometheus 지표
│   ├── web/                     # SSR 상황판/소개/상세/관리자 템플릿 및 정적 자산(자체 호스팅 Leaflet)
│   ├── collector/               # RSS/JSON 수집 어댑터, HTTP 클라이언트, 재시도·스케줄러, 시드 30종
│   ├── pipeline/                # 원문 정규화, 본문 추출, 정정 감지, 영속 처리 워커
│   ├── engine/                  # 사건 연결기(Linker), 규칙 정의·위험 분야 분류·AI 오버레이·Outbox 적재
│   ├── analysis/                # 해상 동향 커버리지 필터 분석 등 보조 분석 모듈
│   ├── notifier/                # AlertOutbox 배달 워커 및 Discord 웹훅/Mock 어댑터 (Telegram 어댑터는 미사용)
│   ├── orchestrator/            # 백업·복구 드릴·Watchdog 주기 작업 스케줄러 및 데몬 CLI
│   ├── backup/                  # pg_dump/pg_restore, AES-256-GCM 스트리밍 암호화, SFTP 전송, 보존 정책
│   ├── monitoring/              # Watchdog, 외부 Heartbeat, 텔레메트리 신호(ADS-B/해상/지진/시장), 마스킹
│   ├── db/                      # SQLAlchemy 2.0 ORM 모델, 트랜잭션 리포지토리, 세션 팩토리
│   ├── domain/                  # Enum, Pydantic 값 객체, 중복키/UTC 유틸, 한반도/글로벌 가제티어
│   ├── config.py                # Pydantic Settings 환경 설정 및 유효성 검증
│   ├── cli.py                   # `war-alarm` 운영 CLI (지도 재계산, 데드레터 재인큐, 가제티어 감사, SFTP 복구)
│   └── worker.py                # 4단계(수집→정규화→평가→알림) 통합 파이프라인 워커 데몬
├── migrations/                  # Alembic 스키마 마이그레이션 (`0001` ~ `0013`)
├── deploy/                      # 단일 VM Docker Compose, OCI 1-VM Terraform, NCP 3-VM 구성 (과제 구성: config/)
│   ├── docker-compose.yml       # 단일 VM 운영형 Compose 명세 (`db` → `migrate` → `api`/`worker`/`orchestrator`)
│   ├── terraform/               # Oracle Cloud(OCI) 단일 VM 기본 Terraform IaC (T12)
│   └── ncp/                     # NCP 3-VM 분산 구성 (`lb-mon/`, `web01/`, `web02-data/`) + Grafana 대시보드
├── terraform/                   # NCP 3-VM 운영 인프라 Terraform IaC (`ncloud_*`) 및 보안/용량 정책 검증
│   └── policies/                # NACL, 포트 노출 금지, CB1 100GB 스토리지 예산 커스텀 Checkov 정책 4종
├── scripts/                     # 오프라인 목 실행기, 검증 파이프라인, 배포/측정/PDF/패키징 스크립트
│   ├── deploy/                  # 원커맨드 `go.sh`, `measure.sh`, `setup_backup_sftp.sh`, SSH/이미지 배포 스크립트
│   ├── infra/                   # `verify_state_lock.sh` (NCP Object Storage `.tflock` 검증)
│   ├── loadtest/                # `k6_waralarm_loadtest.js` 및 `run_ncp_benchmark.sh`
│   ├── fill_report.py           # 실측 evidence → `REPORT.md`/`README.md` 매핑·채우기 보조(`--dry-run`/`--apply`)
│   └── output/                  # 가제티어 Wikidata 검증, T14 벤치마크, `verify_all.py` 요약 산출물
├── tests/                       # pytest 단위·통합·거버넌스 테스트 스위트 (`test_*.py` 51개 모듈)
│   └── fixtures/                # 오프라인 테스트용 RSS/XML 샘플 피드 (`multisource_20261108/`, `yonhap_northkorea_83.xml`)
├── scenarios/                   # 운영 장애·보안 시나리오 S1(`vm-web01` 정지), S4(더미 시크릿·비인가 egress)
├── evidence/                    # CI 캡처, `.tflock` 로그, 규모 산정 SQL/출력, 최종 UI 캡처, T24 대조 등 증빙
├── wiki/                        # 프로젝트 아키텍처 위키, 현황, ADR(`DECISIONS.md`), 운영 런북(`OPERATIONS.md`)
├── docs/                        # 리포트(`REPORT.md`, `REPORT.pdf`, `img/`), 런북(`DEPLOY_RUNBOOK.md`), 체크리스트·지도
├── tasks/                       # 초기 구현 단계 보고서 (`T04_TASK.md` ~ `T13_TASK.md`)
├── Dockerfile                   # PostgreSQL 16 클라이언트 포함 프로덕션 멀티서비스 이미지 (Python 3.12)
├── docker-compose.yml           # 로컬 개발용 Docker Compose 스택 (`postgres`, `redis`, `app` 프로파일)
├── alembic.ini                  # Alembic 마이그레이션 설정
├── pyproject.toml               # 패키지 메타데이터, 의존성, `war-alarm` 콘솔 엔트리포인트, pytest/ruff/mypy 설정
├── ai-log.md                    # AI 역할·사전지침·준수 내역(§0) 및 오류 교정 사례 23건(§1)
├── LICENSE                      # MIT 라이선스
└── THIRD_PARTY.md               # 서드파티 오픈소스·외부 API·공개 피드 라이선스 고지
```

---

## 실행 방법

### 1) 로컬 실행 — 오프라인 목(Mock) 환경 (DB/Redis/인터넷 불필요)

임시 SQLite(Alembic `0001`~`0013` 전체 마이그레이션) + `httpx.MockTransport` 오프라인 RSS 피드 + `memory://` L2 캐시 + `mock` 알림 어댑터를 연결해 파이프라인과 FastAPI/SSR 대시보드를 한 번에 검증합니다. (루트 `demo.db`는 수정하지 않으며 인자로 전달해도 차단됩니다.)

```bash
# 1. 엔드투엔드 오프라인 스모크 검증 (임시 SQLite 사용 후 자동 정리)
.venv/bin/python scripts/run_local_mock.py --smoke

# 2. 샘플 위기 사건이 적재된 로컬 웹 대시보드/API 서버 기동
.venv/bin/python scripts/run_local_mock.py --serve --host 127.0.0.1 --port 8000
```

### 2) 로컬 Docker Compose 전체 스택 (`docker-compose.yml`)

```bash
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

### 4) NCP 3-VM 클라우드 원커맨드 배포·실측 (`scripts/deploy/go.sh`, [`docs/DEPLOY_RUNBOOK.md`](docs/DEPLOY_RUNBOOK.md) §0)

비밀 값(`ncp.env`, `env/{lb,web01,web02}.env`, SSH 키)은 저장소 밖 `~/.waralarm/`에 준비합니다. 배포 당일 실행 순서는 다음 8단계입니다.

```bash
git checkout release-2026-12-rc4
scripts/deploy/go.sh preflight   # 도구·env 키·태그·PC 공인 IP 일치·backend 확인
scripts/deploy/go.sh infra       # terraform plan 검토 → apply → (재현성 destroy → 재apply)
scripts/deploy/go.sh app         # SSH 강화 · SFTP 키 자동화 · amd64 이미지 반입 · compose 기동 · smoke
scripts/deploy/go.sh measure     # k6 bench(baseline/cache_on/failover) · backup · drill · ratelimit
scripts/deploy/go.sh s1 && scripts/deploy/go.sh s4   # 운영 장애·보안 시나리오 재현
# (NCP 콘솔 요금 화면 캡처)
scripts/deploy/go.sh collect     # 증거 마스킹 점검(공인 IP/키/웹훅 0건 확인)
scripts/deploy/go.sh down        # terraform destroy 및 자원 반납 확인
```

---

## 검증 현황

- **클라우드 실측 완료 (NCP, 2026-12-06 21:04 ~ 12-07 01:08 KST, 이후 자원 전부 `destroy`)**: 재현성 타이밍(`evidence/infra/deploy_20261206/timing.tsv`), `k6` 부하·페일오버(`evidence/k6_*.json`), 백업·복구 드릴(`evidence/measure/`), 레이트 리밋 429, 시나리오 S1·S4(`evidence/scenarios/`), 실청구 요금(`evidence/infra/billing_*.png`). 상세는 [`docs/REPORT.md`](docs/REPORT.md) §3·§5~§8.
- **로컬 검증 (2026-12-11)**: PostgreSQL 16 포함 pytest **1,077 passed, 26 skipped**(`evidence/ci/pytest_pg_20261211.txt`), Checkov 3.4.5 **42 / 0 / 7** + 정책 위반 시험 3건 FAILED(`evidence/ci/checkov_20261211.txt`·`pac_violation_test_20261211.txt`), 시나리오 개선 3건 전후(`evidence/ci/scenario_fixes_20261211.txt`).
- `infra-ci.yml`: GitHub Actions Run `46554948018` 전 Job 통과 (`evidence/ci/green_run.png`). CI에는 PostgreSQL이 없어 PG 테스트는 로컬에서만 실행.
- NCP Object Storage `.tflock` 원격 상태 잠금: `scripts/infra/verify_state_lock.sh` 6/6 PASS (`evidence/infra/state_lock_20261126_235806.log`)

---

## 문서 안내

- [docs/REPORT.md](docs/REPORT.md) / [docs/REPORT.pdf](docs/REPORT.pdf) — NCP 3-VM 아키텍처 전환 및 고가용성 검증 리포트
- [docs/DEPLOY_RUNBOOK.md](docs/DEPLOY_RUNBOOK.md) — 배포 당일 런북 (`go.sh` 간단 경로 및 트러블슈팅)
- [docs/GRADING_CHECKLIST.md](docs/GRADING_CHECKLIST.md) — 과제 채점 기준·필수 목차·저장소 구성 대조표
- [docs/REPORT_FILL_MAP.md](docs/REPORT_FILL_MAP.md) — 실측값 ↔ evidence 출처 파일·필드·SLO 판정 지도(반영 완료, 이력용)
- [scenarios/](scenarios/) — 운영 시나리오 S1(`vm-web01` 정지), S4(더미 시크릿·비인가 아웃바운드)
- [ai-log.md](ai-log.md) — AI 역할 분담·사전지침·준수 내역(§0) 및 오류·교정 사례 23건
- [wiki/HOME.md](wiki/HOME.md) — 시스템 아키텍처 위키 인덱스 ([OPERATIONS.md](wiki/OPERATIONS.md), [DECISIONS.md](wiki/DECISIONS.md), [PROJECT_GUIDELINE.md](wiki/PROJECT_GUIDELINE.md))

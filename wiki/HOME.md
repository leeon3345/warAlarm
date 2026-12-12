# WAR-ALARM Wiki (HOME)

> 이 위키는 초기 설계·구현 단계(2026-11)의 기록이다. 최종 NCP 실배포·실측 기준은 [`docs/REPORT.md`](../docs/REPORT.md)와 [`README.md`](../README.md)를 본다.

OSINT 위기정보 수집·알림 시스템(WAR-ALARM)의 위키 첫 페이지입니다.
기준 문서는 [PROJECT_GUIDELINE.md](PROJECT_GUIDELINE.md)이며, 본 위키는 같은 문서 제13.1절 권장 구조를 따릅니다.

- 최종 갱신: 2026-11-14 (로컬 실행·Docker/PostgreSQL 16/Redis 7.4 실측 반영)
- 현재 단계: T00~T13, 3단계 애플리케이션 확장, 로컬 Docker Compose/PostgreSQL 16/Redis 7.4 및 독립 2-PG16 교차 백업·복구 드릴 검증 완료 (`469 passed`) — NCP 클라우드 실배포(At-Rest 암호화 수용 결정 및 Object Storage `.tflock` 잠금 확인 선행 후 Terraform apply)는 **사용자 승인 대기**

---

## 1. 프로젝트 개요

- **목표**: 공개 출처(RSS/Atom/JSON API/공식 웹페이지)의 위기 신호를 지속 수집하고, 출처·사실 확인 상태·심각도를 분리 판정한 뒤, 중복 없이 신뢰할 수 있는 알림을 전달합니다.
- **우선순위**: 데이터 무손실 → 중복 알림 억제 → 장애 감지 → 복구 가능성 → 기능 확장.
- **운영 형태**: 단일 Ubuntu VM(`deploy/docker-compose.yml`, 4096 MB 상시 예산) 또는 NCP 3-VM 분산 구성(`deploy/ncp/`) + 로컬 개발 스택(`docker-compose.yml` 및 오프라인 목 스크립트 `scripts/run_local_mock.py`).
- **기술 스택**: Python >= 3.12, FastAPI, SQLAlchemy 2 + Alembic, PostgreSQL 16, Redis 7(옵션 L2 캐시, 비프로덕션 `memory://` 지원), httpx, feedparser, cryptography, Docker Compose, Terraform.
- **판정 방식**: 규칙 기반(버전 관리되는 Rule Engine). 서버 측 LLM은 필수 구성요소가 아닙니다.

## 2. 아키텍처 요약

```text
Public Sources (RSS / Atom / JSON API / Official Pages)
   ↓  Collector (타임아웃·응답 크기 제한, 지수 백오프, ETag/Last-Modified)
PostgreSQL: source_records + source_state (체크포인트, ETag/Last-Modified, 10분 overlap)
   ↓  영속 처리 큐 (FOR UPDATE SKIP LOCKED + locked_until + claim_generation CAS)
Normalize → Incident Linking / Dedup → Versioned Rule Engine (3축 판정)
   ↓  동일 트랜잭션
alert_outbox (pending → processing → sent / retry_wait / dead_letter)
   ↓  Notification Worker → Telegram / Discord / Slack
FastAPI (/health/live, /health/ready, 읽기 전용 API) → SSR Dashboard

Orchestrator (비차단 스케줄러): 6h 백업 · 월 1회 격리 복구 드릴 · 60s Watchdog
Separate failure domain:
  External Health Monitor ←── HTTPS Heartbeat (Zero-PII)
  Offsite SFTP Storage    ←── HKDF / AES-256-GCM 암호화 백업
```

배포 토폴로지(`deploy/docker-compose.yml`):

| 서비스 | 역할 | mem_limit | 비고 |
| :--- | :--- | :--- | :--- |
| `db` | PostgreSQL 16 | 1536m | `127.0.0.1:5432` 루프백 바인딩 |
| `migrate` | `alembic upgrade head` (1회성) | 256m | `restart: "no"`, 정상 상태 예산 제외 |
| `api` | FastAPI/Uvicorn | 768m | `127.0.0.1:8000` 루프백 바인딩 |
| `worker` | 통합 파이프라인 워커 | 1024m | 수집→정규화→병합/판정→발송 |
| `orchestrator` | 백업·드릴·Watchdog | 768m | 백업 볼륨 마운트 |

상시 실행 컨테이너 메모리 합계: **4096 MB** (호스트 OS/캐시용 약 2 GB 여유).
인프라(`deploy/terraform/`)는 SSH(22)·선택적 HTTPS(443)만 관리자 CIDR에 개방하며 5432/5433/8000 인바운드는 원천 금지합니다.

## 3. 전체 Wiki 문서 인덱스

| 문서 | 내용 |
| :--- | :--- |
| [PROJECT_GUIDELINE.md](PROJECT_GUIDELINE.md) | 프로젝트 기준 문서(Blueprint) — 범위·설계 제약·작업 규칙 |
| [PROJECT_STATUS.md](PROJECT_STATUS.md) | 현재 구현 상태, 로컬 개발 및 Docker Compose 실행 절차, 테스트 현황 |
| [TASKS.md](TASKS.md) | T00~T13 및 후속 Task 목록·상태·산출물·검증 테스트 매핑 |
| [DECISIONS.md](DECISIONS.md) | 아키텍처 결정 기록(ADR-0001~0004) |
| [OPERATIONS.md](OPERATIONS.md) | 운영 지표·임계값, RPO/RTO, VM 완전 손실 복구 런북 |
| [TEST_PLAN.md](TEST_PLAN.md) | 14대 장애 주입 시나리오 매트릭스와 결과 |
| [SESSION_HANDOFF.md](SESSION_HANDOFF.md) | 최신 세션 인계서 |

Task 보고서: [`tasks/`](../tasks/) — T04~T12 (`T12_TASK.md`가 최신).

> 제13.1절의 `ARCHITECTURE.md`, `DATA_MODEL.md`, `COLLECTION_POLICY.md`, `RULE_ENGINE.md`, `ALERTING.md`, `ISSUES.md`, `CHANGELOG.md`는 아직 생성되지 않았습니다(필요 시 별도 승인 후 작성). 해당 내용은 현재 각 Task 보고서와 본 문서 요약에 분산되어 있습니다.

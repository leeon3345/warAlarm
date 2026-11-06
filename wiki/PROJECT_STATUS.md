# WAR-ALARM 프로젝트 현재 상태 (PROJECT_STATUS)

- 최종 갱신: 2026-11-06 (T12 완료 시점)
- 기준 커밋: `c4ed1da` (T11) + T12 작업 트리 변경(미커밋)

---

## 1. 구현 상태 요약 (T01~T12)

| Task | 영역 | 상태 | 비고 |
| :--- | :--- | :--- | :--- |
| T01 | 설정·도메인 모델·DB 스키마 | DONE | `config.py`, `db/models.py`, Alembic `0001` |
| T02 | Collector 인터페이스·RSS 어댑터 | DONE | `collector/` |
| T03 | 체크포인트·재시도·출처 상태 | DONE | Alembic `0002` |
| T04 | 영속 처리 큐·정규화 | DONE | Alembic `0003`, 라이브 PG 테스트는 skip 상태 |
| T05 | 사건 병합·규칙 엔진 | DONE | Alembic `0004` |
| T06 | 알림 아웃박스·전달 워커 | DONE | Alembic `0005` |
| T07 | API·대시보드 | DONE | `api/`, `web/` |
| T08 | 외부 heartbeat·장애 감시 | DONE | Alembic `0006`, `monitoring/` |
| T09 | 백업·복구 자동화 | DONE | `backup/`, 라이브 PG 복원 테스트는 skip 상태 |
| T10 | 스케줄러·오케스트레이터 | DONE | `orchestrator/` |
| T11 | 통합 장애 테스트·운영 문서·배포 명세 | DONE | `Dockerfile`, `deploy/docker-compose.yml` |
| T12 | 무인 마이그레이션·Terraform IaC·설정 동기화·Wiki 마감 | DONE | `migrate` 서비스, `deploy/terraform/` |

> [!IMPORTANT]
> `@pytest.mark.postgres` 테스트 30건은 `WAR_ALARM_TEST_DATABASE_URL`이 가리키는 실제 PostgreSQL이 없는 환경에서 **skip**됩니다. 이 환경에서는 라이브 DB 통합 검증, Docker 이미지 빌드, `terraform validate/plan/apply`를 실행하지 않았습니다(미검증).

## 2. 로컬 개발 실행 절차

```bash
# 1) 가상환경 및 의존성
python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev]"

# 2) 환경 변수 템플릿 복사 후 플레이스홀더(<...>) 교체 (.env는 git-ignore 대상)
cp .env.example .env

# 3) 로컬 PostgreSQL (root docker-compose.yml, 127.0.0.1:5432)
docker compose up -d postgres

# 4) 스키마 마이그레이션
.venv/bin/alembic upgrade head

# 5) 실행
.venv/bin/uvicorn war_alarm.api.app:create_app --factory --host 127.0.0.1 --port 8000
.venv/bin/python -m war_alarm.worker --once
.venv/bin/python -m war_alarm.orchestrator --daemon
```

- 복구 드릴은 운영 DB와 **다른 PostgreSQL 인스턴스**(로컬 `localhost:5433`, DB명에 `drill` 포함)가 필요합니다. `Settings` 검증기가 동일 서버 지정을 거부합니다.

## 3. Docker Compose 프로덕션 실행 절차 (단일 VM)

```bash
# 1) VM 준비: deploy/terraform (사용자 승인 후에만 apply) 또는 수동 프로비저닝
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
- 상세 운영·복구 절차: [OPERATIONS.md](OPERATIONS.md)

## 4. 테스트 현황

| 범위 | 명령 | 결과 (2026-11-06 실행) |
| :--- | :--- | :--- |
| T12 배포·거버넌스 | `pytest -v tests/test_deployment_and_governance.py` | 5 passed |
| 전체 회귀 | `pytest -q` | 205 passed, 30 skipped |

- skip 30건은 모두 라이브 PostgreSQL 필요 테스트입니다.
- 장애 주입 시나리오별 결과: [TEST_PLAN.md](TEST_PLAN.md)

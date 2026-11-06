# WAR-ALARM Task 목록 (TASKS)

- 최종 갱신: 2026-11-06 (T12)
- 상태 표준: `wiki/PROJECT_GUIDELINE.md` 제13.2절 (`PROPOSED` / `APPROVED` / `IN_PROGRESS` / `BLOCKED` / `REVIEW_REQUIRED` / `DONE` / `DEFERRED`)

> [!NOTE]
> 아래 `DONE`은 오프라인(단위·통합) 테스트 통과 기준입니다. `@pytest.mark.postgres` 30건은 라이브 PostgreSQL이 제공되지 않은 환경에서 skip되었으며, 해당 라이브 검증은 "미검증"으로 별도 표기합니다. T04/T09/T10 보고서의 원래 상태 표기(`IMPLEMENTED`)도 같은 이유입니다.

## 1. Task 상태 및 산출물·검증 테스트 매핑

| Task | 제목 | 상태 | 의존성 | 핵심 산출물 | 검증 테스트 | 라이브 PG |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| T00 | 저장소 및 현재 상태 조사 | DONE | — | 저장소 구조·스택 조사, `wiki/PROJECT_STATUS.md`(T12에서 최신화) | (코드 변경 없음) | — |
| T01 | 설정·도메인 모델·DB 스키마 | DONE | T00 | `src/war_alarm/config.py`, `domain/`, `db/models.py`, `migrations/versions/0001_initial_schema.py` | `tests/test_domain_and_config.py`, `tests/test_schema_and_constraints.py` | 미검증(skip) |
| T02 | Collector 인터페이스와 RSS 어댑터 | DONE | T01 | `collector/base.py`, `http_client.py`, `feed_parser.py`, `rss_adapter.py` | `tests/test_collector.py` | — |
| T03 | 체크포인트·재시도·출처 상태 | DONE | T02 | `collector/retry.py`, `scheduler.py`, `service.py`, `0002_t03_source_state_fields.py` | `tests/test_checkpoint_and_state.py` | — |
| T04 | 영속 처리 큐 및 정규화 | DONE | T03 | `pipeline/normalizer.py`, `pipeline/worker.py`, `0003_t04_record_normalization.py` | `tests/test_normalization_and_queue.py` | 미검증(skip) |
| T05 | 사건 병합 및 규칙 엔진 | DONE | T04 | `engine/linker.py`, `rules.py`, `evaluator.py`, `0004_t05_incident_linking_state.py` | `tests/test_engine_and_linking.py` | 미검증(skip) |
| T06 | 알림 아웃박스와 전달 워커 | DONE | T05 | `notifier/worker.py`, `telegram_adapter.py`, `webhook_adapter.py`, `0005_t06_...` | `tests/test_alert_outbox_and_notifier.py` | 미검증(skip) |
| T07 | API 및 대시보드 | DONE | T06 | `api/app.py`, `api/v1/`, `web/` | `tests/test_api_and_dashboard.py` | — |
| T08 | 외부 heartbeat와 장애 알림 | DONE | T07 | `monitoring/heartbeat.py`, `security.py`, `watchdog.py`, `0006_t08_pipeline_stage_heartbeats.py` | `tests/test_heartbeat_and_watchdog.py` | — |
| T09 | 백업·복구 자동화 | DONE | T08 | `backup/crypto.py`, `dumper.py`, `restorer.py`, `retention.py`, `sftp.py`, `service.py` | `tests/test_backup_and_recovery.py` | 미검증(skip) |
| T10 | 스케줄러 및 오케스트레이터 | DONE | T09 | `orchestrator/scheduler.py`, `job.py`, `cli.py` | `tests/test_scheduler_and_orchestrator.py` | — |
| T11 | 통합 장애 테스트·운영 문서·배포 명세 | DONE | T10 | `Dockerfile`, `deploy/docker-compose.yml`, `deploy/.env.example`, `wiki/OPERATIONS.md`, `wiki/TEST_PLAN.md` | `tests/test_integrated_fault_injection.py` | 미검증(skip) |
| T12 | 무인 마이그레이션·Terraform IaC·설정 동기화·Wiki 마감 | DONE | T11 | `migrate` 서비스, `deploy/terraform/*.tf`, 루트 `.env.example`, `wiki/HOME·PROJECT_STATUS·TASKS·DECISIONS·SESSION_HANDOFF.md`, `tasks/T12_TASK.md` | `tests/test_deployment_and_governance.py` | — (정적 검증) |

## 2. Task 보고서

- [T04](../tasks/T04_TASK.md) · [T05](../tasks/T05_TASK.md) · [T06](../tasks/T06_TASK.md) · [T07](../tasks/T07_TASK.md) · [T08](../tasks/T08_TASK.md) · [T09](../tasks/T09_TASK.md) · [T10](../tasks/T10_TASK.md) · [T11](../tasks/T11_TASK.md) · [T12](../tasks/T12_TASK.md)
- T00~T03은 개별 보고서 없이 커밋 `0826537`(T01~T04 통합)로 반영되었습니다.

## 3. 후속 후보 (PROPOSED — 사용자 승인 전)

| ID | 내용 | 상태 |
| :--- | :--- | :--- |
| F-01 | 라이브 PostgreSQL(운영 5432 / 드릴 5433) 환경에서 skip 30건 실행 및 결과 기록 | PROPOSED |
| F-02 | `terraform init/validate`(오프라인 불가: 프로바이더 다운로드 필요) 및 사용자 승인 후 `plan/apply` | PROPOSED |
| F-03 | 깨끗한 VM에서 `docker compose -f deploy/docker-compose.yml up -d` 실배포 리허설 | PROPOSED |
| F-04 | `deploy/.env.example`의 예시 마스터 키(순차 바이트 테스트 벡터) 플레이스홀더화 | PROPOSED |

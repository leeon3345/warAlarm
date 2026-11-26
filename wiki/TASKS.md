# WAR-ALARM Task 목록 (TASKS)

- 최종 갱신: 2026-11-20 (`T14-5` 오탐률 전/후 실측·`REPORT.md` 우선순위·트레이드오프·`ai-log.md`·`OPERATIONS.md` 마감 완료)
- 상태 표준: `wiki/PROJECT_GUIDELINE.md` 제13.2절 (`PROPOSED` / `APPROVED` / `IN_PROGRESS` / `BLOCKED` / `REVIEW_REQUIRED` / `DONE` / `DEFERRED`)

> [!NOTE]
> 아래 `DONE`은 오프라인(단위·통합) 테스트 통과 기준입니다. 기존 오프라인 실행 시 skip되던 `@pytest.mark.postgres` 30건은 2026-11-15 로컬 Docker PostgreSQL 16(`WAR_ALARM_TEST_DATABASE_URL`) 연동에서 전수 실행되어 **`469 passed, 0 skipped`**를 확인했습니다. 로컬 독립 2-PG16(`15432`/`15433`) 교차 백업·복구 드릴까지 검증 완료했으며, SFTP 오프사이트 전송 및 NCP 클라우드 실배포 검증은 별도 클라우드 환경에서 확인 필요합니다.

## 1. Task 상태 및 산출물·검증 테스트 매핑

| Task | 제목 | 상태 | 의존성 | 핵심 산출물 | 검증 테스트 | 라이브 PG |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| T00 | 저장소 및 현재 상태 조사 | DONE | — | 저장소 구조·스택 조사, `wiki/PROJECT_STATUS.md`(T12에서 최신화) | (코드 변경 없음) | — |
| T01 | 설정·도메인 모델·DB 스키마 | DONE | T00 | `src/war_alarm/config.py`, `domain/`, `db/models.py`, `migrations/versions/0001_initial_schema.py` | `tests/test_domain_and_config.py`, `tests/test_schema_and_constraints.py` | Docker PG16 통과(7건) |
| T02 | Collector 인터페이스와 RSS 어댑터 | DONE | T01 | `collector/base.py`, `http_client.py`, `feed_parser.py`, `rss_adapter.py` | `tests/test_collector.py` | — |
| T03 | 체크포인트·재시도·출처 상태 | DONE | T02 | `collector/retry.py`, `scheduler.py`, `service.py`, `0002_t03_source_state_fields.py` | `tests/test_checkpoint_and_state.py` | Docker PG16 통과(11건) |
| T04 | 영속 처리 큐 및 정규화 | DONE | T03 | `pipeline/normalizer.py`, `pipeline/worker.py`, `0003_t04_record_normalization.py` | `tests/test_normalization_and_queue.py` | Docker PG16 통과(3건) |
| T05 | 사건 병합 및 규칙 엔진 | DONE | T04 | `engine/linker.py`, `rules.py`, `evaluator.py`, `0004_t05_incident_linking_state.py` | `tests/test_engine_and_linking.py` | Docker PG16 통과(4건) |
| T06 | 알림 아웃박스와 전달 워커 | DONE | T05 | `notifier/worker.py`, `telegram_adapter.py`, `webhook_adapter.py`, `0005_t06_...` | `tests/test_alert_outbox_and_notifier.py` | Docker PG16 통과(3건) |
| T07 | API 및 대시보드 | DONE | T06 | `api/app.py`, `api/v1/`, `web/` | `tests/test_api_and_dashboard.py` | Docker PG16 통과(1건) + 컨테이너 실연동 |
| T08 | 외부 heartbeat와 장애 알림 | DONE | T07 | `monitoring/heartbeat.py`, `security.py`, `watchdog.py`, `0006_t08_pipeline_stage_heartbeats.py` | `tests/test_heartbeat_and_watchdog.py` | Docker PG16 통과(1건) |
| T09 | 백업·복구 자동화 | DONE | T08 | `backup/crypto.py`, `dumper.py`, `restorer.py`, `retention.py`, `sftp.py`, `service.py` | `tests/test_backup_and_recovery.py` | 29 passed + 로컬 2-PG16 교차 복구 드릴 완료 (SFTP 전송은 VM 환경 대기) |
| T10 | 스케줄러 및 오케스트레이터 | DONE | T09 | `orchestrator/scheduler.py`, `job.py`, `cli.py` | `tests/test_scheduler_and_orchestrator.py` | Docker `--daemon` 실행 확인 |
| T11 | 통합 장애 테스트·운영 문서·배포 명세 | DONE | T10 | `Dockerfile`, `deploy/docker-compose.yml`, `deploy/.env.example`, `wiki/OPERATIONS.md`, `wiki/TEST_PLAN.md` | `tests/test_integrated_fault_injection.py` | Docker 풀 스택 빌드·기동 확인 |
| T12 | 무인 마이그레이션·Terraform IaC·설정 동기화·Wiki 마감 | DONE | T11 | `migrate` 서비스, `deploy/terraform/*.tf`, 루트 `.env.example`, `wiki/HOME·PROJECT_STATUS·TASKS·DECISIONS·SESSION_HANDOFF.md`, `tasks/T12_TASK.md` | `tests/test_deployment_and_governance.py` | — (정적 검증) |
| T13 | 한반도 전구 필터·사건 클러스터링·지도/신선도 게이트 | DONE | T12 | `migrations/versions/0007`~`0009`, `src/war_alarm/cli.py`, `api/v1/incidents.py`, `collector/seed.py` | `tests/test_map_api_and_coordinates.py`, `tests/test_cross_source_clustering.py`, `tests/test_korea_theater_filter_and_discord.py`, `tests/test_sea_area_homonym_mapping.py`, `tests/test_seed_sources_and_usfk_vocabulary.py` | Docker Compose `migrate` 0009 적용 |
| NCP 확장(3단계) | Redis L2 캐시·Prometheus 지표·SFTP 복구·3-VM 구성 | DONE(로컬/Docker 검증) | T13 | `api/cache.py`, `api/metrics.py`, `backup/sftp.py`, `deploy/ncp/*`, `terraform/` | `tests/test_ncp_app_extensions.py`, `tests/test_ncp_infra_and_deploy.py` | 로컬 Docker Redis·Prometheus 실측 완료 / 실클라우드 미검증 |
| 로컬 정비 | 오프라인 E2E 실행·SQLite 마이그레이션·Compose/헬스체크 보완 | DONE | T13 | `scripts/run_local_mock.py`, `docker-compose.yml`, `api/cache.py`, `db/session.py`, `db/repositories.py`, `notifier/worker.py`, `orchestrator/cli.py`, `migrations/0001`~`0005` | `tests/test_local_runtime_completeness.py` | SQLite 왕복 + Docker 풀 스택 완료 |
| N1-a | NCP KVM `g3`+`CB1` At-Rest 비암호화 수용 결정 | DONE | NCP 확장 | `wiki/OPERATIONS.md` §6.2 (공개 스크랩 데이터 전제 대안 A 수용, RHV/LUKS 현 단계 미진행, 비공개·민감·개인정보 추가 또는 암호화 요구 시 보류·재검토) | `tests/test_deployment_and_governance.py` | — (정책 결정) |
| N1-b | NCP Object Storage 원격 상태 잠금(`.tflock`) 검증 | DONE | N1-a | `terraform/backend.hcl.example`(가이드 보강), `scripts/infra/verify_state_lock.sh` | 2026-11-26 검증 완료(6/6 PASS, 로그 `evidence/infra/state_lock_20261126_235806.log`, 절차 `wiki/OPERATIONS.md` §6.3) | `evidence/infra/state_lock_20261126_235806.log` |
| N2~N3 | `terraform plan/apply` 재현성 검증 및 3-VM 기동 | PROPOSED | N1-b | `terraform/`, `deploy/ncp/*` (`terraform apply` 미실행 상태 유지) | (N1-b 통과 후 세션 2 진행) | — |
| T14-0 | LLM 분류기 설정·시크릿 마스킹·프록시·거버넌스 기반 | DONE | T13 | `config.py`, `notifier/base.py`, `.env.example`, `deploy/.env.example`, `deploy/ncp/web02-data/.env.example`, `tinyproxy/allowlist.txt`, `THIRD_PARTY.md`, `wiki/DECISIONS.md` (`ADR-0006`) | `tests/test_llm_config_and_security.py`, `tests/test_deployment_and_governance.py`, `tests/test_ncp_infra_and_deploy.py` | — (정적·단위) |
| T14-1 | 규칙 기반 오탐 안전망 및 `location_role` 지도 게이트 활성화 | DONE | T14-0 | `pipeline/normalizer.py`, `pipeline/base.py`, `pipeline/clustering.py`, `engine/rules.py`, `db/repositories.py`, `web/router.py` | `tests/test_false_positive_safety_net.py`, 오프라인 전체 회귀 및 `run_local_mock.py --smoke` | — |
| T14-2 | `httpx` 직접 호출 Gemini 배치 분류기 및 워커 통합 | DONE | T14-1 | `pipeline/classifier/{base,cache,gemini,overlay,chain}.py`, `pipeline/worker.py`, `worker.py`, `api/metrics.py` | `tests/test_llm_classifier_pipeline.py`, 오프라인 전체 회귀 및 `run_local_mock.py --smoke` | — |
| T14-3 | 4대 분야·글로벌/한반도 판정 통합 및 대시보드/CLI 반영 | DONE | T14-2 | `engine/evaluator.py`, `db/repositories.py`, `api/schemas/incidents.py`, `web/router.py`, `web/templates/`, `cli.py` | `tests/test_t14_3_domain_evaluator_and_ui.py`, `scripts/verify_all.py` (5-gate PASS) | — |
| T14-4 | 글로벌 4대 분야(전쟁·질병·사이버·금융) 무료 피드 및 좌표 확장 | DONE | T14-3 | `collector/seed.py`, `domain/coordinates.py`, `tinyproxy/allowlist.txt`, `pipeline/normalizer.py`, `dashboard.html` | `tests/test_t14_4_global_feeds_and_coordinates.py`, `run_local_mock.py --smoke` | — |
| T14-5 | AI 활용·오탐 개선 측정 및 `REPORT.md` / `ai-log.md` 실증 마감 | DONE | T14-4 | `scripts/measure_t14_false_positive_reduction.py`, `docs/REPORT.md`, `ai-log.md`, `wiki/OPERATIONS.md` | `tests/test_t14_5_benchmark_and_governance_docs.py`, `scripts/verify_all.py` (5-gate PASS) | — |

## 2. Task 보고서

- [T04](../tasks/T04_TASK.md) · [T05](../tasks/T05_TASK.md) · [T06](../tasks/T06_TASK.md) · [T07](../tasks/T07_TASK.md) · [T08](../tasks/T08_TASK.md) · [T09](../tasks/T09_TASK.md) · [T10](../tasks/T10_TASK.md) · [T11](../tasks/T11_TASK.md) · [T12](../tasks/T12_TASK.md)
- T00~T03은 개별 보고서 없이 커밋 `0826537`(T01~T04 통합)로 반영되었습니다.

## 3. 후속 후보 (PROPOSED — 사용자 승인 전)

| ID | 내용 | 상태 |
| :--- | :--- | :--- |
| F-01 | 라이브 PostgreSQL 환경에서 `@pytest.mark.postgres` 30건 실행(`469 passed, 0 skipped`) 및 로컬 2-PG16 교차 복구 드릴 검증 기록 (SFTP 전송 제외) | DONE (로컬 Docker PG16) |
| F-02 | 선행 게이트(`N1-a` 완료 / `N1-b` 2026-11-26 `.tflock` 검증 완료) 완료 후 `terraform plan/apply` (`N2~N3`) | DEFERRED (N1-a DONE, N1-b DONE — 2026-11-26 6/6 PASS) |
| F-03 | 깨끗한 VM / NCP 3-VM 환경에서 실배포 리허설 및 k6 부하/페일오버 실측 (`N3~`) | PROPOSED |
| F-04 | `deploy/.env.example`의 예시 마스터 키(순차 바이트 테스트 벡터) 플레이스홀더화 | DONE ([deploy/.env.example](../deploy/.env.example#L107-L112)) |

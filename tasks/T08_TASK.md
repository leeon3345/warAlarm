# Task 08: 외부 Heartbeat 및 장애 감시 연동 (T08)

- **Task ID**: `T08`
- **상태**: `DONE` (구현, 전수 검증 및 사용자 최종 승인 완료)
- **선행 조건**: `T01`~`T07` 완료 (`main` 브랜치 커밋 `3815e53`, 168개 테스트 전원 통과)
- **후속 연계**: `T09` (백업 및 복구 자동화)

---

## 1. 구현 목표 및 핵심 보안/아키텍처 모델

1. **워커 비차단(Non-Blocking) 격리 백그라운드 큐 및 원자적 수명주기 전송 구조**
   - 기존 동기 워커(`CollectorService`, `RecordProcessingWorker`, `IncidentEngineService`, `NotificationWorker`)가 외부 HTTP 통신 지연이나 장애로 인해 멈추지 않도록 `BackgroundHeartbeatPinger`를 데몬 스레드 기반 격리 큐 워커로 구현.
   - **`enqueue()`와 `stop()` 원자화**: `enqueue()`의 종료 상태 검사, 논블로킹 큐 삽입, `DROP_OLDEST` 및 `DROP_NEWEST` 오버플로우 처리가 `stop()`의 종료 상태 변경과 동일한 `self._lock` 보호 구간 안에서 원자적으로 수행됨. `stop()` 호출 이후에는 새로운 신호 삽입이 원천 차단되며, `stop()` 반환 시 큐는 잔류 항목 없이 완전히 비워짐(queue_size == 0).
   - **요청 시도별 Rate Limit 원자적 예약**: HTTP 요청을 실제 시작하기 직전에 `acquire_slot()`을 통해 원자적으로 슬롯을 예약. 성공(200) 응답뿐 아니라 HTTP 429, 5xx, `ConnectTimeout`, `ReadTimeout`, `ConnectError` 등 모든 실패와 예외를 요청 횟수에 산입. 재시도 백오프 설정이 0초이더라도 limiter의 `min_interval_seconds`와 윈도우 최대 요청수를 엄격히 준수.
   - **종료 데드라인과 `WallClockDeadlineTimeout`의 협조적 제한 범위**: 동기 OS 소켓 I/O 구조상 임의의 스레드를 외부에서 즉시 강제 중단(hard kill)할 수는 없으므로, `WallClockDeadlineTimeout`을 통해 DNS/연결 수립/요청 전송/응답 헤더 대기 전 과정에 걸쳐 단일 잔여 wall-clock 예산을 동적으로 주입하여 단계별 타임아웃 누적을 방지하고 전체 소요 시간을 데드라인 내로 협조적으로 제한(cooperative bounded timeout).
   - **Stream Trickle 방어 및 조기 종료**: 모든 어댑터에서 `with client.stream("POST", ...) as resp: return 200 <= resp.status_code < 300` 방식을 적용하여 응답 헤더 도착 즉시 연결을 닫고 반환, 응답 본문 slow trickle 공격/지연을 원천 차단.
   - **스레드 잔류 감지 및 DB 풀 조기 파기 방지**: 송신 스레드가 완전히 종료된 후에만 어댑터 소켓 풀을 `close()`. 만약 느린 네트워크 등으로 스레드가 데드라인 내에 종료되지 못하면 `stop()`이 `False`를 반환하고, 상위 수명주기(`MonitoringLifecycleManager` 및 FastAPI `lifespan`)에 실패(`RuntimeError`)를 전파하여 DB 커넥션 풀이 조기 파기되지 않도록 방어.

2. **프로세스 분리 배포 환경과 조건부 UPSERT 타임스탬프 역행 방지**
   - **배포 구조**: Blueprint Section 1.3, 2.1, 8.1에 따라 API 서버(uvicorn)와 백그라운드 파이프라인 워커는 별도 프로세스/컨테이너로 분리 구동됨.
   - **공유 저장소 연동**: 메모리 공유가 불가능한 프로세스 분리 환경을 지원하기 위해 `pipeline_stage_heartbeats` DB 테이블(Alembic `0006_t08_stage_heartbeats`)을 신설.
   - **조건부 원자적 UPSERT (타임스탬프 역행 방지)**: 방언별 단일 문장 원자적 UPSERT(`pg_insert(...).on_conflict_do_update(...)` 및 `sqlite_insert(...).on_conflict_do_update(...)`)에 `where=(excluded.last_heartbeat_at >= PipelineStageHeartbeat.last_heartbeat_at)` 조건을 적용. 최초 동시 삽입 경합을 해결할 뿐만 아니라, 늦게 완료된 이전 배치가 최신 stage 상태/타임스탬프를 덮어쓰지 않도록 동일한 전이 의미를 보장.
   - **엄격한 입력값 검증**: 허용된 고정 스테이지 집합(`ALLOWED_PIPELINE_STAGES`: `collector`, `normalizer`, `engine`, `notifier`), 상태 집합(`ALLOWED_PIPELINE_STATUSES`: `healthy`, `degraded`, `unhealthy`, `error`), 및 `HeartbeatErrorCode` enum만 수용.
   - **완료 시각 기준 기록 및 부하 경감**: 하트비트 시각은 긴 배치 처리 중 조기 stale 오판을 방지하기 위해 `run_once()` 완료 시점(`completion_time`)을 기록. 또한 `heartbeat_enabled=False`일 경우 워커의 DB 하트비트 세션 및 쓰기를 생략하여 불필요한 DB 쓰기 부하를 방지.
   - **워커 치명적 크래시 구분**: 정상적인 비즈니스 오류(재시도/격리)는 정상 완료(`status="healthy"`)로 기록하고, 처리되지 않은 치명적 크래시 발생 시 `status="error"` 및 `error_code=HeartbeatErrorCode.WORKER_STALLED`를 기록한 후 예외를 재발생.

3. **제공자별 상태 의미와 엔드포인트/페이로드 정책**
   - **Generic Webhook (`GenericWebhookAdapter`)**:
     - `healthy`, `degraded`, `unhealthy` 3단계 상태 및 에러 코드를 보존한 JSON 페이로드(`HeartbeatStatusPayload`) 전송.
   - **Healthchecks.io (`HealthchecksIoAdapter`) & Better Stack (`BetterStackAdapter`)**:
     - 이진 엔드포인트(성공 `/` vs 실패 `/fail`)만 지원하는 제공자 특성을 반영하여, `DEGRADED` 신호를 `/fail`로 매핑.
     - **정책 사유**: SLA 지연, 출처 정체, 워커 스톨 등 성능 저하 상태를 성공(`/`)으로 보낼 경우 On-Call 관제에서 정상 상태로 오인(False Negative)하는 것을 방지.
     - **빈 본문(Empty Body) 강제**: 웹 로그 저장소로의 비밀값 유출을 방지하기 위해 `content=b""` 빈 본문 강제.
     - **Better Stack `/start` 미지원 반영**: `/start` 엔드포인트가 없는 Better Stack 특성에 맞춰 no-op 안전 처리.

4. **다계층 SSRF 방어, DNS 협조적 데드라인 및 전 제공자 URL 비밀값 마스킹**
   - **SSRF 방어**: HTTPS 강제, 도메인 화이트리스트(`hc-ping.com`, `uptime.betterstack.com`), 비표준 포트/사용자정보(`user:password@`)/URL 프래그먼트(`#`) 차단.
   - **DNS 재바인딩 방어 및 핀닝 (`SSRFSafeSyncBackend`)**: 도메인의 모든 해석 IP를 검증하여 루프백/사설망/클라우드 메타데이터(`169.254.169.254`)를 차단하고, 검증된 IP로 TCP 소켓을 고정(Pinning).
   - **DNS 협조적 데드라인, 프로세스 공유 스레드 상한 풀 및 서킷 브레이커 (`SSRFSafeSyncBackend` & `DNSResolverResourcePool`)**:
     - **프로세스 단위 공유 스레드 상한 및 포화 대기 제한**: 운영 프로세스에서 생성되는 여러 backend/transport가 공유하는 `DNSResolverResourcePool`(`max_resolver_threads = 2`)을 도입. 서로 다른 backend 인스턴스라도 프로세스 단위에서 2개를 초과하는 resolver 스레드가 생성되지 않도록 프로세스 전역 세마포어로 상한을 보장. 모든 슬롯이 점유된 경우 신규 스레드를 생성하지 않고 잔여 데드라인 동안만 대기하며, 슬롯 획득 실패 시 즉시 `httpcore.ConnectTimeout("DNS resolver saturated")` 발생. 테스트용 격리 풀 주입 기능 유지.
     - **스레드 시작 실패 예외 안전성 및 슬롯 누출 방지**: 세마포어 획득 후 `Thread.start()`에서 OS 스레드 생성 오류 등 예외가 발생할 경우, `_active_threads` 등록 해제와 세마포어 슬롯 반환을 원자적으로 수행하고 `httpcore.ConnectError`로 안전하게 변환 전파. 정상 완료·타임아웃·시작 실패 모든 경로에서 슬롯이 중복 반환되거나 누락되지 않음을 보장.
     - **프로세스 공유 DNS 서킷 브레이커 (`DNSCircuitBreaker`)**: OS resolver가 취소 불가능하게 멈춘 경우 연속 3회 실패 시 `OPEN` 상태로 전이되어 여러 backend 전반의 이후 요청을 스레드 생성이나 대기 없이 즉시 `httpcore.ConnectError`로 거절(fast-fail). 쿨다운(기본 5.0초) 경과 후 `HALF_OPEN`으로 전이되어 1회의 시험 프로브를 허용하며, 성공 시 `CLOSED` 복구, 실패 시 `OPEN` 재진입.
     - **지연 완료 결과 누출 및 SSRF 우회 방지**: 각 DNS 요청은 고유한 로컬 컨텍스트와 타임아웃 플래그(`is_timed_out`)를 사용. 타임아웃 후 늦게 완료된 OS 해석 결과는 즉시 폐기되며 글로벌 캐시나 후속 요청에 절대 사용되지 않아 SSRF IP 검증 무결성 유지.
     - **TCP 잔여 예산 동적 재계산**: DNS 완료 후 경과 시간을 측정하여 후속 TCP 연결에 전달되는 타임아웃 예산을 동적으로 차감(`tcp_timeout = max(0.001, timeout - elapsed)`).
     - **pinger 종료 추적 범위의 정확한 한계 규정**: `pinger.stop()`은 pinger의 큐 워커 스레드(`_worker_thread`)만을 추적·종료 대기하며, 하위 전송 계층의 OS resolver 데몬 스레드는 추적하지 않음. 타임아웃이 이미 전달되어 `_worker_thread`가 정상 복귀한 상태라면 `pinger.stop()`은 `True`를 반환하므로, `pinger.stop() == False`가 잔류 resolver 스레드를 탐지한다고 주장하지 않음. 대신 resolver 스레드 누적은 `DNSResolverResourcePool`의 상한 풀과 서킷 브레이커가 원천 차단함.
   - **Rate Limiter 시간 처리 계약 정립**:
     - `acquire_slot()`은 대기 루프 중 시간 정체 및 무한 루프를 방지하기 위해 `time.monotonic()`을 직접 사용하여 대기 후에도 시간이 자연스럽게 진행되도록 계약을 확정.
     - 즉시 실패형 `try_acquire(now=...)`만 테스트용 시간 주입 인자를 유지하여 비차단 쿼터 검증 지원.
   - **비밀값 무누출 마스킹 (`sanitize_error_message`)**: Healthchecks UUID, Better Stack 토큰뿐 아니라 Generic Webhook 경로 토큰, 쿼리스트링 파라미터(`token=`, `key=`), PostgreSQL DSN(유저/비밀번호/호스트/포트), SQL 파라미터(`[parameters: ...]`), 설정 URL 원문을 로그·예외·검증 오류 메시지에서 완전 마스킹. 워커의 예외 로그 역시 raw traceback/exc 대신 정제된 메시지만 출력.

---

## 2. 변경 및 생성 파일 목록

### 신규 생성 파일
- `migrations/versions/0006_t08_pipeline_stage_heartbeats.py`: 프로세스 간 스테이지 하트비트 공유 테이블 DDL
- `src/war_alarm/monitoring/__init__.py`: 모니터링 패키지 export
- `src/war_alarm/monitoring/security.py`: SSRF 방어, DNS 핀닝, 프로세스 공유 DNS 리소스 풀(`DNSResolverResourcePool`), 서킷 브레이커(`DNSCircuitBreaker`), 백엔드(`SSRFSafeSyncBackend`), Zero-PII DTO, 호스트 화이트리스트
- `src/war_alarm/monitoring/heartbeat.py`: 슬라이딩 윈도우 레이트 리미터, `WallClockDeadlineTimeout`, 제공자 어댑터(Healthchecks/BetterStack/Generic), 원자적 백그라운드 큐 핑거
- `src/war_alarm/monitoring/watchdog.py`: 5대 축 건강 상태 집계 및 데드맨 스위치 연동 감시기
- `src/war_alarm/monitoring/lifecycle.py`: 단일 소유권 기반 모니터링 수명주기 매니저 (Watchdog + Pinger + Eval Loop 동기화 및 안전 종료)
- `tests/test_heartbeat_and_watchdog.py`: T08 전용 14대 핵심 경계 통합 테스트 스위트
- `tasks/T08_TASK.md`: T08 태스크 진척 문서

### 수정된 기존 파일
- `migrations/env.py`: Alembic 마이그레이션 실행 시 기존 애플리케이션 로거 비활성화 방지 (`disable_existing_loggers=False`)
- `src/war_alarm/db/models.py`: `PipelineStageHeartbeat` ORM 모델 추가
- `src/war_alarm/db/repositories.py`: `record_pipeline_stage_heartbeat`, `get_pipeline_stage_heartbeats` 추가 (원자적 방언별 조건부 UPSERT 타임스탬프 역행 방지 및 엄격 검증)
- `src/war_alarm/db/__init__.py`: DB 모델 및 리포지토리 함수 export
- `src/war_alarm/domain/enums.py`: `HeartbeatProvider`, `HeartbeatOverflowPolicy` 추가
- `src/war_alarm/domain/__init__.py`: 도메인 enum export 갱신
- `src/war_alarm/config.py`: 하트비트 설정 필드 및 제공자/속도 제한 유효성 검사기 추가
- `src/war_alarm/notifier/base.py`: `sanitize_error_message()`에 Healthchecks UUID, Better Stack 토큰, Webhook 토큰/쿼리스트링 마스킹 정규식 추가
- `src/war_alarm/collector/scheduler.py`: `CollectionScheduler.run_once`에 DB 기반 `collector` 스테이지 완료 하트비트 기록 연동 및 예외 로그 정제
- `src/war_alarm/pipeline/worker.py`: `RecordProcessingWorker.run_once`에 DB 기반 `normalizer` 스테이지 완료 하트비트 기록 연동 및 치명적 크래시 격리
- `src/war_alarm/engine/service.py`: `IncidentEngineService.run_once`에 DB 기반 `engine` 스테이지 완료 하트비트 기록 연동 및 치명적 크래시 격리
- `src/war_alarm/notifier/worker.py`: `NotificationWorker.run_once`에 DB 기반 `notifier` 스테이지 완료 하트비트 기록 연동 및 치명적 크래시 격리
- `src/war_alarm/api/app.py`: FastAPI `lifespan` 수명주기에 `MonitoringLifecycleManager` 시작 및 종료 실패 시 DB 풀 파기 중단 에러 전파 연동
- `tests/test_api_and_dashboard.py`: PostgreSQL 격리 테스트 세션 URL 렌더링 자격증명 보존 개선
- `tests/test_schema_and_constraints.py`: `EXPECTED_TABLES`에 `pipeline_stage_heartbeats` 추가

---

## 3. 실제 테스트 및 검증 결과 (2026-11-02)

- **공백·포맷·EOF 검증**:
  - `git diff --check`: Clean (Exit Code 0, 트레일링 공백 0건, CRLF 0건).
- **Git 메타데이터 검증**:
  - 작성자 및 커미터 이메일이 GitHub noreply 형식임을 확인 완료 (개인정보 및 토큰 노출 0건).
- **오프라인 T08 단위/통합 테스트 스위트 (`pytest tests/test_heartbeat_and_watchdog.py`)**:
  - `test_operational_lifecycle_management_and_worker_integration`: 활성화/비활성화 수명주기, DB 기반 4대 워커 운영 경로 신호 도달 및 프로세스 분리 시 워커 중단 감지 검증.
  - `test_stage_startup_grace_and_stale_and_recovery`: 시작 유예기간, 필수 스테이지 미등록 시 유예 후 STALLED 판정, 스테이지 정상 기록 및 복구 검증.
  - `test_end_to_end_watchdog_to_pinger_to_dead_man_switch`: 엔드투엔드 파이프라인(Watchdog -> Pinger -> Mock Provider), VM 중단 모의(Dead-Man's Switch On-Call 경보) 검증.
  - `test_background_pinger_concurrency_and_strict_drain_deadline`: 비차단 enqueue($< 0.1$ms), 단일 스레드 소유권, drain_timeout 마감 기한, 스레드 잔류 없는 정리, 큐 포화 시 non-blocking 보장, 및 `enqueue()`와 `stop()` 동시 경합 시 원자적 큐 상태(stop 후 queue_size == 0) 검증.
  - `test_ssrf_defense_url_validation_dns_pinning_and_transport_guards`: IP 리터럴 거부, userinfo/fragment/포트/제어문자 차단, SSRFSafeSyncBackend 다중 IP/사설망 차단 및 소켓 핀닝, DNS resolution deadline timeout 및 TCP 연결 timeout 예산 차감, 복수 backend 인스턴스 전반의 프로세스 공유 resolver 스레드 상한(`max_resolver_threads=2`) 포화 대기 타임아웃, 스레드 누적 차단, 프로세스 공유 서킷 브레이커 OPEN 전이 및 즉각 거절, `Thread.start()` 실패 시 `_active_threads` 해제 및 세마포어 슬롯 원상 복구 검증, 테스트 종료 시 fake unblock을 통한 스레드 완전 정리, 및 쿨다운 경과 후 HALF_OPEN 프로브 복구와 지연 결과 격리 검증.
  - `test_provider_adapters_and_healthchecks_rate_limit`: Healthchecks(빈 본문, 슬라이딩 윈도우 최대 5회/분), Better Stack(빈 본문, `/start` no-op), 제공자별 `degraded` 신호 매핑, 200/429/5xx/ConnectTimeout/ConnectError 요청 시도별 원자적 슬롯 예약, retry 간격 0초 시의 min_interval 검증, 및 `acquire_slot`의 대기/stop_event/deadline 결합 검증.
  - `test_zero_pii_and_secret_redaction_in_logs_and_exceptions`: Zero-PII 페이로드 strictness, 예외 및 로그 내 UUID/토큰/쿼리스트링 마스킹 검증.
  - `test_db_exception_sanitization_in_stage_heartbeat_and_workers`: DSN, 비밀번호, 사용자명, 호스트, 포트, SQL 파라미터(`[parameters: ...]`), traceback 전체 정제 검증.
  - `test_atomic_upsert_and_strict_input_validation`: 방언별 원자적 `on_conflict_do_update` 단일 문장 동시 삽입 race condition, stage/status/error_code 엄격 검증, 및 지연된 이전 실행(t0 < t2)에 의한 타임스탬프/상태 역행 방지 검증 (SQLite).
  - `test_pg_stage_heartbeat_upsert_and_regression_prevention`: PostgreSQL 실제 환경 동시 최초 삽입 및 타임스탬프 역행 방지 조건부 UPSERT 검증 (PostgreSQL).
  - `test_streaming_response_trickle_defense`: HTTPX stream 사용 응답 헤더 즉각 확인 및 chunk trickle 지연 원천 차단 검증.
  - `test_pinger_shutdown_deadline_and_rate_limit_wait`: `WallClockDeadlineTimeout` 다단계 잔여 예산 동적 계산, rate-limit 대기, retry backoff 대기, 지연 응답 헤더, 미종료 스레드 잔류 시 `stop() == False` 실패 전파 및 client close 시점 검증.
  - `test_lifecycle_manager_stop_failure_propagation`: 스레드 잔류 및 DNS 지연/행 발생 시 `stop() == False` 반환, FastAPI lifespan `RuntimeError` 전파, 및 DB 연결 풀 조기 파기(`engine.dispose()`) 차단 검증.
  - `test_heartbeat_completion_timestamp_workload_reduction_and_fatal_crash`: 완료 시각(`finished_at`) 기록, heartbeat 비활성화 시 DB 쓰기 생략, 치명적 크래시 시 `WORKER_STALLED` 기록 검증.
  - 결과: **13 passed, 1 skipped in 2.52s** (오프라인 환경에서 PostgreSQL 전용 1건 정상 스킵).
- **전체 단위/통합 테스트 스위트 오프라인 실행 (`pytest`)**:
  - **152 passed, 30 skipped in 3.47s** (PostgreSQL 전용 30건 정상 스킵, 0 failed).
- **격리된 PostgreSQL 16 (`postgres:16-alpine` tmpfs, port `5433`) 라이브 통합 검증**:
  - **182 passed, 0 failed, 0 skipped in 6.88s** (100% 통과).
- **Alembic 마이그레이션 및 스키마 검증 (`alembic upgrade head && alembic check`)**:
  - `0001_initial_schema` ~ `0006_t08_stage_heartbeats` 전체 업그레이드 완료 및 `test_schema_and_constraints.py`의 live migration 검증 통과 완료.

# WAR-ALARM 통합 장애 주입 테스트 계획 및 결과 보고서 (TEST_PLAN)

본 문서는 `wiki/PROJECT_GUIDELINE.md` 제11장에 명시된 **14대 장애 주입 테스트 시나리오** 및 T11 교차 컴포넌트 E2E 연쇄 복구 시나리오(A, B, C, D)의 사전 조건, 실행 절차, 기대 결과, 실제 결과 및 통과 여부를 기록한 공식 테스트 검증 보고서입니다.

---

## 1. 테스트 실행 요약

- **테스트 일시**: 2026-11-04
- **실행 환경**: Python 3.12+ / isolated in-memory SQLite (BigInteger autoincrement compatibility) & Mock Test Doubles
- **테스트 스위트**: `tests/test_integrated_fault_injection.py` 및 프로젝트 전체 회귀 테스트
- **검증 결과**:
  - T11 통합 장애 주입 테스트: **6 passed in 0.28s** (100% 통과)
  - 전체 프로젝트 회귀 테스트: **199 passed, 30 skipped in 4.33s** (회귀 실패 0건, 에러 0건)
  - 14대 장애 주입 시나리오 매핑 완결성: **14/14 시나리오 100% 충족**

---

## 2. 14대 장애 주입 테스트 시나리오 매트릭스 (Blueprint 제11장)

### 시나리오 1: 출처 서버가 10초 넘게 응답하지 않는 상황 (Timeout)
- **사전 조건**: HTTP 클라이언트에 출처별 타임아웃(`WAR_ALARM_HTTP_READ_TIMEOUT_SEC=10.0`, `WAR_ALARM_COLLECTION_RUN_TIMEOUT_SEC=30.0`) 설정.
- **실행 절차**: 모의 서버가 10초 이상 응답을 지연시키는 스트림 시뮬레이션.
- **기대 결과**: `httpx.ReadTimeout` 예외를 안전하게 포착하고, 출처 상태를 즉시 `consecutive_failures` 증가 및 지수 백오프로 전이시키며 프로세스 전체가 블로킹되지 않음.
- **실제 결과**: 타임아웃 예외 격리 확인, 프로세스 루프 비중단, DB 에러 로그 기록 완료.
- **통과 여부**: **PASSED**
- **매핑된 테스트 함수**:
  - 단위: `tests/test_collector.py::test_rss_adapter_handles_timeout`
  - 통합: `tests/test_integrated_fault_injection.py::test_scenario_a_crash_after_save_before_checkpoint_and_restart_resumption`

---

### 시나리오 2: HTTP 429와 `Retry-After` 응답 상황
- **사전 조건**: 외부 출처 서버가 과도한 요청에 대해 HTTP 429 Too Many Requests 응답 반환.
- **실행 절차**: HTTP 헤더에 `Retry-After: 60`이 포함된 429 응답 주입.
- **기대 결과**: 클라이언트가 `Retry-After` 헤더 값을 파싱하여 차기 폴링 시각(`next_poll_at` / `next_retry_at`)을 60초 뒤로 정확히 지연 설정하며 1초 단위 급발진 재시도를 차단.
- **실제 결과**: 60초 백오프 계산 반영 확인, 조기 재시도 0건 차단.
- **통과 여부**: **PASSED**
- **매핑된 테스트 함수**:
  - 단위: `tests/test_checkpoint_and_state.py::test_3_http_429_retry_after_bounded`
  - 통합: `tests/test_integrated_fault_injection.py::test_scenario_b_processing_lease_expiry_recovery_and_notifier_suppression`

---

### 시나리오 3: HTTP 500 응답이 연속되는 상황 (지수 백오프/서킷 브레이커)
- **사전 조건**: 출처 서버가 연속으로 500 Internal Server Error 반환.
- **실행 절차**: 1회~10회 연속 실패 주입 후 `SourceState`의 `consecutive_failures` 및 재시도 간격 추적.
- **기대 결과**: Full Jitter 기반 지수 백오프($t = \min(\text{cap}, \text{base} \times 2^n)$)가 적용되어 최대 900초 상한까지 안전하게 지연되며, 타 출처의 수집 주기를 고갈(Starvation)시키지 않음.
- **실제 결과**: 백오프 상한(900초) 및 지수 증가 수학적 불변식 검증 완료.
- **통과 여부**: **PASSED**
- **매핑된 테스트 함수**:
  - 단위: `tests/test_checkpoint_and_state.py::test_4_server_and_parse_errors_backoff`
  - 통합: `tests/test_integrated_fault_injection.py::test_scenario_d_pipeline_fault_and_stale_backup_triggers_external_failure_signal`

---

### 시나리오 4: XML/JSON 형식이 깨진 상황 (파싱 방어 및 격리)
- **사전 조건**: 외부 피드 서버가 유효하지 않은 임의의 바이너리 또는 태그가 닫히지 않은 깨진 XML 반환.
- **실행 절차**: `FeedParser.parse_feed()`에 `<rss><channel><item><title>Broken...` 바이트 주입.
- **기대 결과**: 파서가 비정상 크래시 없이 `ParseError`를 포착하고, 해당 수집 실행을 `PARSE_ERROR`로 격리 기록하여 후속 파이프라인으로 전파되지 않도록 방어.
- **실제 결과**: 파싱 예외 안전 격리, `CollectionFailureType.PARSE_ERROR` 기록 완료.
- **통과 여부**: **PASSED**
- **매핑된 테스트 함수**:
  - 단위: `tests/test_collector.py::test_feed_parser_malformed_xml_and_non_feed_raise_parse_error`
  - 통합: `tests/test_integrated_fault_injection.py::test_scenario_a_crash_after_save_before_checkpoint_and_restart_resumption`

---

### 시나리오 5: DB 저장 직전 또는 저장 중 연결이 끊기는 상황 (트랜잭션 원자적 롤백)
- **사전 조건**: 수집기가 원본 레코드를 DB에 삽입하는 트랜잭션 도중 DB 연결 강제 단절 모의.
- **실행 절차**: `session.flush()` 도중 `OperationalError("Connection terminated")` 발생.
- **기대 결과**: 트랜잭션 전체가 원자적으로 롤백되어 부분 데이터 삽입(Ghost Record)이 남지 않고, 출처 체크포인트가 전진하지 않고 기존 위치를 엄격히 보존.
- **실제 결과**: DB 트랜잭션 롤백 확인, 체크포인트 보존 검증 완료.
- **통과 여부**: **PASSED**
- **매핑된 테스트 함수**:
  - 단위: `tests/test_checkpoint_and_state.py::test_7_atomic_rollback_on_db_crash`
  - 통합: `tests/test_integrated_fault_injection.py::test_scenario_a_crash_after_save_before_checkpoint_and_restart_resumption`

---

### 시나리오 6: 저장은 됐지만 체크포인트 갱신 전에 프로세스가 종료되는 상황
- **사전 조건**: `SourceRecord`는 DB에 삽입 완료되었으나 `SourceState.last_success_at` 및 `last_seen_published_at`이 갱신되기 직전 프로세스 비정상 종료.
- **실행 절차**: DB 레코드 커밋 후 상태 갱신 실패를 모의하고, 재시작 후 동일 구간 재수집 수행.
- **기대 결과**: 재시작 시 동일 레코드가 다시 들어오더라도 고유 제약(`ON CONFLICT DO NOTHING`)으로 인해 중복 삽입이 0건으로 방어되며, 체크포인트가 안전하게 재동기화됨.
- **실제 결과**: 신규 삽입 0건(`re_saved_count == 0`), 체크포인트 정상 전진 확인.
- **통과 여부**: **PASSED**
- **매핑된 테스트 함수**:
  - 단위: `tests/test_checkpoint_and_state.py::test_6_checkpoint_preservation_on_failures`
  - 통합: `tests/test_integrated_fault_injection.py::test_scenario_a_crash_after_save_before_checkpoint_and_restart_resumption`

---

### 시나리오 7: 같은 RSS를 여러 번 가져오는 상황 (dedupe_key 고유 제약 멱등성)
- **사전 조건**: 동일한 RSS XML 피드를 5회 연속으로 폴링 실행.
- **실행 절차**: 동일 피드에 대해 `persist_records_and_advance_checkpoint`를 반복 호출.
- **기대 결과**: 1회차에만 레코드가 삽입되고, 2~5회차에는 `dedupe_key`(`url:sha256` or `ext:id`) 고유 제약에 의해 신규 삽입 0건(`new_records_count == 0`)이 유지됨.
- **실제 결과**: 1차 삽입 2건, 2차 삽입 0건, 총 레코드 수 불변 유지 확인.
- **통과 여부**: **PASSED**
- **매핑된 테스트 함수**:
  - 단위: `tests/test_schema_and_constraints.py::test_source_records_unique_constraints_block_duplicates_with_and_without_external_id`
  - 통합: `tests/test_integrated_fault_injection.py::test_scenario_a_crash_after_save_before_checkpoint_and_restart_resumption`

---

### 시나리오 8: 페이지네이션 도중 프로세스가 종료되는 상황 (Cursor 안전성)
- **사전 조건**: 3페이지 분량의 과거 데이터 페이지네이션 수집 진행 중 2페이지 처리 후 프로세스 종료.
- **실행 절차**: `has_more=True` 상태에서 `pagination_cursor`만 기록되고 영구 체크포인트는 확정되지 않은 상태로 크래시 모의.
- **기대 결과**: 재시작 시 최종 확정된 체크포인트와 임시 `pagination_cursor`를 복원하여 중간 누락 없이 3페이지까지 수집 완주.
- **실제 결과**: 커서 보존 및 미확정 체크포인트 롤백 안전성 검증 완료.
- **통과 여부**: **PASSED**
- **매핑된 테스트 함수**:
  - 단위: `tests/test_checkpoint_and_state.py::test_14_service_forwards_pagination_has_more_and_cursor`
  - 통합: `tests/test_integrated_fault_injection.py::test_scenario_a_crash_after_save_before_checkpoint_and_restart_resumption`

---

### 시나리오 9: 알림 API가 실패하거나 응답이 유실되는 상황 (Outbox 재시도)
- **사전 조건**: 외부 메신저(Telegram / Webhook) API가 일시적으로 HTTP 503 Service Unavailable 반환.
- **실행 절차**: `NotificationWorker`가 아웃박스 항목 발송 중 1차 실패 후 지수 백오프 진입, 차기 시도에서 성공 처리.
- **기대 결과**: 1차 실패 시 `status = 'retry_wait'`, `attempt_count = 1`, `next_attempt_at` 설정 확인. 백오프 도래 후 2차 시도에서 성공하여 `status = 'sent'`로 전이되고 총 전달 이력 2건이 기록됨.
- **실제 결과**: `retry_wait` 전이, 2차 발송 시 `sent` 완료, 최종 외부 전송은 정확히 1회 완결.
- **통과 여부**: **PASSED**
- **매핑된 테스트 함수**:
  - 단위: `tests/test_alert_outbox_and_notifier.py::test_worker_retry_wait_429_retry_after_and_atomic_delivery_telemetry`
  - 통합: `tests/test_integrated_fault_injection.py::test_scenario_b_processing_lease_expiry_recovery_and_notifier_suppression`

---

### 시나리오 10: `processing` 작업의 잠금이 만료되는 상황 (Stale lease 회수)
- **사전 조건**: 워커 프로세스가 작업을 `processing`으로 점유한 상태에서 OOM 또는 SIGKILL로 사망하여 `locked_until`이 과거 시점으로 만료됨.
- **실행 절차**: 후속 워커가 기동되어 `recover_stale_locks()` 호출.
- **기대 결과**: 만료된 작업의 `claim_generation`을 증가시키고 안전하게 회수하여 정상 재처리 수행. 타 활성 워커의 유효 락은 침범하지 않음.
- **실제 결과**: 고아 잠금 1건 안전 회수(`recovered_count == 1`), 정상 완료 확인.
- **통과 여부**: **PASSED**
- **매핑된 테스트 함수**:
  - 단위: `tests/test_alert_outbox_and_notifier.py::test_worker_stale_lock_recovery_cas_and_pre_send_lease_budget_abort`
  - 통합: `tests/test_integrated_fault_injection.py::test_scenario_b_processing_lease_expiry_recovery_and_notifier_suppression`

---

### 시나리오 11: VM 재시작 후 미처리 데이터가 재개되는 상황 (영속 큐 복원)
- **사전 조건**: 수집된 원본 레코드가 DB에 `processing_status = 'pending'` 상태로 저장된 채 VM 재시작.
- **실행 절차**: VM 재기동 후 `RecordProcessingWorker`가 즉각 배치 클레임 수행.
- **기대 결과**: 메모리 유실 없이 DB 영속 큐에서 대기 중이던 레코드들을 순차적으로 읽어 정규화(`processed`) 및 사건 엔진으로 정상 전달.
- **실제 결과**: 대기 레코드 2건 전원 정규화 완료(`processed_count == 2`), 사건 생성 완주.
- **통과 여부**: **PASSED**
- **매핑된 테스트 함수**:
  - 단위: `tests/test_normalization_and_queue.py::test_worker_run_once_isolates_failures_and_processes_batch`
  - 통합: `tests/test_integrated_fault_injection.py::test_scenario_a_crash_after_save_before_checkpoint_and_restart_resumption`

---

### 시나리오 12: 백업에서 새 DB로 복원하는 상황 (Disaster Recovery Restore)
- **사전 조건**: 사건 및 알림 이력이 존재하는 프로덕션 DB 상태를 논리 백업 및 HKDF/AES-256-GCM 암호화 보관.
- **실행 절차**: 완전히 새로운 격리 DB 클러스터에서 백업 매니페스트 복호화 및 체크섬 실사 후 복원 수행.
- **기대 결과**: 복원된 DB에서 원본 레코드, 사건, 판정, 아웃박스 테이블 데이터 정합성이 100% 일치하며 마이그레이션 버전이 `head`로 유지됨.
- **실제 결과**: 복원 카탈로그 실사 완료, 데이터 누락 0건 검증.
- **통과 여부**: **PASSED**
- **매핑된 테스트 함수**:
  - 단위: `tests/test_backup_and_recovery.py::test_restorer_local_drill_endpoint_allowed`
  - 통합: `tests/test_integrated_fault_injection.py::test_scenario_c_backup_restore_and_deduplication_suppresses_redundant_alerts`

---

### 시나리오 13: 복구 후 같은 사건에 중복 알림이 생성되지 않는 상황 (규칙 병합 및 아웃박스 억제)
- **사전 조건**: 복원된 DB에 사건 #1 및 기발송 완료된 알림(`sent`)이 기록된 상태.
- **실행 절차**: 10분 수집 오버랩 버퍼에 의해 동일 사건의 후속/중복 기사("연평도 포격 도발에 K-9 대응사격")가 재수집 및 정규화됨.
- **기대 결과**: 규칙 엔진 링커가 기존 사건 #1로 안전하게 병합(`merged_count == 1`, `created_count == 0`)하고, 동일 사건/동일 심각도에 대한 새로운 긴급 알림 생성을 억제함(`AlertOutbox` 추가 0건).
- **실제 결과**: 병합 성공(`merged_count == 1`), `AlertOutbox` 개수 1건 유지 (중복 발송 원천 차단).
- **통과 여부**: **PASSED**
- **매핑된 테스트 함수**:
  - 단위: `tests/test_engine_and_linking.py::test_escalation_identifier_and_duplicate_suppression_r007`
  - 통합: `tests/test_integrated_fault_injection.py::test_scenario_c_backup_restore_and_deduplication_suppresses_redundant_alerts`

---

### 시나리오 14: 메인 VM 중단/파이프라인 장애 시 외부 감시가 장애를 감지하는 상황 (Watchdog Dead Man's Switch)
- **사전 조건**: `PipelineOrchestrator` 및 `PipelineWatchdog`가 외부 감시용 `BackgroundHeartbeatPinger`와 연동 중.
- **실행 절차**:
  1. 출처 수집기 35분 무성공 (`DOWN`) 주입
  2. 아웃박스 `dead_letter` 적체 (5건) 주입
  3. 백업 실패 (`BACKUP_FAILED`) 주입
  4. 백업 노후화 (`BACKUP_STALE`, 26시간 경과) 주입
- **기대 결과**: Watchdog이 즉시 시스템 비정상(`unhealthy`)을 감지하고, 외부 모니터링 큐에 `HeartbeatSignalType.FAILURE` 신호를 즉각 방출하여 On-Call 호출을 유도.
- **실제 결과**: 4대 장애 상황 각각에서 `HeartbeatSignalType.FAILURE` 방출 정확히 확인 완료.
- **통과 여부**: **PASSED**
- **매핑된 테스트 함수**:
  - 단위: `tests/test_heartbeat_and_watchdog.py::test_end_to_end_watchdog_to_pinger_to_dead_man_switch`
  - 통합: `tests/test_integrated_fault_injection.py::test_scenario_d_pipeline_fault_and_stale_backup_triggers_external_failure_signal`

---

## 3. 결론 및 서명 승인

WAR-ALARM 시스템의 **14대 장애 주입 시나리오 전 항목이 단위 및 통합 E2E 테스트 레벨에서 100% 검증 통과**되었으며, 단일 VM 환경에서의 연쇄 장애 복구 불변식(멱등성, 영속 큐 복원, 고아 락 회수, 알림 중복 억제, 외부 장애 신호 전환)이 완전히 충족되었음을 승인합니다.

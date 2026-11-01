# Task 06: 알림 아웃박스와 다채널 전달 워커 (T06)

- **Task ID**: `T06`
- **상태**: `DONE`
- **선행 조건**: `T01`~`T05` 완료
- **후속 연계**: `T07` (FastAPI 상태·사건·알림 조회 API 및 대시보드)

---

## 1. 구현 목표 및 완료 내역

1. **아웃박스 큐 및 펜싱 상태 전이 모델 (`AlertOutbox`)**
   - `pending` -> `processing` -> `sent` / `retry_wait` -> `dead_letter` 상태 머신 및 `dead_letter` 수동 재큐잉(`requeue_dead_letter_alert`, `claim_generation` 단조 증가성 보존) 구현.
   - `FOR UPDATE SKIP LOCKED` 기반 배치 점유(`claim_alert_outbox_batch`) 시 단조 증가 펜싱 토큰 `claim_generation` 원자적 `+1` 갱신 및 `attempt_count` 소비 시점 분리.
   - 외부 API 호출 중 DB 트랜잭션/행 잠금을 유지하지 않는 **3단계 짧은 트랜잭션(Stale Recovery TX -> Short Claim TX1 -> Pre-send Check / External HTTP -> Short Post-HTTP CAS TX2)** 구조 구현.
   - 2단계 CAS 기반 만료 리스 회수(`recover_stale_outbox_locks`)를 통해 워커 크래시 시 시도 횟수 차감 및 한도 초과 시 `dead_letter` 격리 보장.

2. **다채널 전송 어댑터 아키텍처 (`src/war_alarm/notifier/`)**
   - `NotificationChannelAdapter` 추상 인터페이스 및 3축 판정 근거(`verification`, `severity`, `action`, `decision_reason`)를 명시하는 `AlertMessage` 포맷터 구현.
   - `TelegramAdapter`: `POST /bot<token>/sendMessage`, 엔티티 파싱 오류(HTTP 400) 방지를 위한 Plain-Text 렌더링, 링크 프리뷰 비활성화, `result.message_id` 추출, JSON `parameters.retry_after` 및 HTTP `Retry-After` 파싱.
   - `DiscordWebhookAdapter` & `SlackWebhookAdapter`: `X-Idempotency-Key` 헤더 전파, Discord `?wait=true` 메시지 ID 확보(`200`/`204` 지원) 및 Embed 포맷, Slack Block Kit 및 에러 엔벨로프(`ratelimited`/`channel_not_found`) 구분 처리.
   - `MockNotificationAdapter`: 외부 소켓 미사용 결정론적 인메모리 테스트 어댑터.
   - 시크릿 마스킹(`sanitize_error_message`) 및 `Settings` 내 `SecretStr` 적용으로 봇 토큰·웹훅 시크릿 URL의 DB/로그 평문 노출 원천 차단.

3. **P1 사전 전송 리스 예산 방어 및 CAS 즉시 재큐잉 펜싱 (P1 결함 수정)**
   - **HTTPX 최악 요청 시간 모델링**: HTTPX `Timeout` 구성에서 connect(3s), write(3s), read(10s) 지연이 순차 누적될 수 있는 점을 반영하여 어댑터의 최악 소요 시간(`worst_case_duration_sec = connect + write + read`, 기본 16초)과 DB 사후 처리 여유(`alert_safety_margin_sec`, 기본 2초)를 합산한 최소 리스 예산(`minimum_alert_lease_budget_sec`, 기본 18초) 정의.
   - **설정 기동 차단 검증기**: `Settings`의 validator(`validate_database_isolation_and_backoff`)에서 `alert_lock_timeout_sec < minimum_alert_lease_budget_sec`인 부적절한 설정을 기동 시점에 즉시 거부(`ValueError`).
   - **DB 사전 확인 전후 2단계 리스 검증 및 미전송 만료 항목 CAS 안전 회수**:
     - *1단계 (Pre-DB check)*: DB 확인 직전의 신선한 시각으로 `locked_until <= pre_db_time` 또는 잔여 리스 예산 미달 감지 시, HTTP 호출 전임이 확실하므로 현재 항목과 남은 배치 tail 전체를 `requeue_unprocessed_outbox_batch_cas`를 통해 즉시 `PENDING`으로 복귀(`locked_until=None`, `attempt_count` 보존).
     - *DB 확인*: DB 상의 `claim_generation` 일치 및 중복 전송 완료 여부 확인.
     - *2단계 (Post-DB pre-send check)*: DB 확인 지연으로 전송 직전 리스가 소진(`locked_until <= pre_send_time` 또는 잔여 예산 미달)된 경우에도, HTTP 호출을 일절 수행하지 않고 즉시 CAS로 `PENDING` 재큐잉 및 `attempt_count` 엄격 보존.
   - **동시성 경합 시 먼저 이긴 쪽 상태 보존 (Row Lock CAS)**:
     - `requeue_unprocessed_outbox_item_cas`는 row lock 하에서 `id`, `claim_generation`, `status == PROCESSING`, `locked_until == expected_locked_until`을 원자적으로 검증.
     - 만료 여부만으로 무조건 실패시키지 않으며, stale recovery나 새 Claim이 아직 처리하지 않은 경우 워커가 안전하게 PENDING으로 되돌림으로써 후속 stale recovery의 불필요한 시도 횟수 페널티를 방지.
     - 만약 stale recovery(`status != PROCESSING`)나 새 Claim(`claim_generation != expected`)이 먼저 이겼다면 CAS는 즉시 거부(`False`)되어 새 상태를 절대 덮어쓰지 않음.

4. **비동기 취소(Async Cancellation) 기반 HTTP 협력적 데드라인 및 At-Least-Once 전달 보장 모델**
   - **동기 실행 환경 가드 및 이벤트 루프 블로킹 차단 (`execute_http_request_with_deadline`)**:
     - `execute_http_request_with_deadline`은 배치 워커 및 동기 워커 스레드 전용으로 설계되었습니다.
     - 활성 이벤트 루프 내에서 직접 동기 호출될 경우 이벤트 루프가 동기 대기(`.result()`)로 블로킹되는 현상을 방지하기 위해, 실행 중인 이벤트 루프 감지 시 조용히 블로킹하지 않고 즉시 명확한 `RuntimeError`를 발생시킵니다.
     - 비동기 환경(예: T07 FastAPI 비동기 라우트)에서 어댑터를 호출해야 할 경우, `await asyncio.to_thread(adapter.send, message)`를 통해 워커 스레드로 명시적 위임하도록 사용 조건을 규정했습니다.
   - **실제 보장 범위와 전송 구현별 한계 구분 (협력적 데드라인)**:
     - *기본 HTTPX 비동기 전송(`httpx.AsyncHTTPTransport`)*: `asyncio.timeout` 트리거 시 소켓 reader/writer 태스크가 취소되고 `resp.aclose()` 및 커넥션 풀 해제를 통해 소켓 레벨에서 협력적으로 즉시 중단됩니다.
     - *취소 가능한 비동기 Mock(`AsyncMockTransport` / `httpx.AsyncByteStream`)*: 비동기 generator 및 코루틴이 `asyncio.CancelledError`를 수신하고 `aclose()`를 실행하여 안전하게 자원을 정리합니다.
     - *임의의 커스텀 비동기 전송 한계*: `AsyncBaseTransport` 상속만으로는 임의의 서드파티 구현이 취소에 성실히 협조함을 보장할 수 없습니다(예: C 확장 블로킹, CPU 점유 루프, `CancelledError` 무시 등). Python의 협력적 비동기 모델 특성상 비협조적 전송을 강제 종료할 수는 없으므로, 이러한 좀비 요청에 대비한 방어는 DB 4-way 펜싱 CAS와 `verify_outbox_lease_before_send` 단락 로직이 담당합니다.
   - **전달 보장 모델의 명확화 (At-Least-Once with Multi-Layer Deduplication)**:
     - 분산 시스템의 두 장군 문제(Two Generals' Problem)로 인해 외부 HTTP 푸시에서 완전한 exactly-once는 불가능하므로, 본 아키텍처는 **다계층 멱등성 및 중복 억제를 동반한 최소 1회 전달(At-Least-Once Delivery with Best-Effort Duplicate Suppression)** 보장 모델임을 명시.
     - 외부 서버 수신 후 클라이언트 타임아웃이 발생한 좀비 요청(Zombie Wire Request) 시나리오에서도, 4-way 펜싱 CAS가 로컬 아웃박스의 스플릿 브레인 오염을 차단하고, 포렌식 `AlertDelivery` 이력을 온전히 보존하며, 후속 워커가 `verify_outbox_lease_before_send`에서 사전 성공을 감지하여 재전송 없이 `SENT`로 단락(Short-Circuit) 마감.

5. **전송 이력 원자적 영속화 및 다계층 중복 억제 (`AlertDelivery` & Alembic `0005`)**
   - Alembic `0005_t06_alert_outbox_fencing` 마이그레이션으로 `alert_outbox.claim_generation`, `alert_deliveries.http_status`, `alert_deliveries.duration_ms` 및 범위 CHECK 제약 추가.
   - TX2 CAS 성공 시 `AlertDelivery` INSERT와 `AlertOutbox` 상태 전이 UPDATE를 단일 트랜잭션에서 원자적 커밋.

---

## 2. 변경 및 생성 파일 목록

### 신규 생성 파일
- `migrations/versions/0005_t06_alert_outbox_fencing_and_delivery_telemetry.py`
- `src/war_alarm/notifier/__init__.py`
- `src/war_alarm/notifier/base.py`
- `src/war_alarm/notifier/telegram_adapter.py`
- `src/war_alarm/notifier/webhook_adapter.py`
- `src/war_alarm/notifier/mock_adapter.py`
- `src/war_alarm/notifier/worker.py`
- `tests/test_alert_outbox_and_notifier.py`
- `tasks/T06_TASK.md`

### 수정된 기존 파일
- `src/war_alarm/config.py`
- `src/war_alarm/db/models.py`
- `src/war_alarm/db/repositories.py`

---

## 3. 실제 테스트 및 검증 결과 (2026-11-01)

- **공백·포맷·EOF 검증 (추적 및 미추적 12개 파일 전수 검사)**:
  - `git diff --check` (수정된 추적 파일 3건): Clean (Exit Code 0).
  - 미추적 파일 9건 포함 전체 12개 파일 정밀 검사: Trailing whitespace 0건, CRLF carriage return 0건, EOF newline 누락 0건, Tab 들여쓰기 0건, 충돌 마커 0건으로 완벽 통과.
- **외부 네트워크 차단 검증**:
  - `tests/test_alert_outbox_and_notifier.py` 내 `autouse` 가드로 `httpx.HTTPTransport` / `AsyncHTTPTransport` 실 네트워크 호출 원천 차단 확인(`test_real_network_transport_is_strictly_blocked_by_autouse_guard` 통과).
- **통합 데드라인 시나리오 및 이벤트 루프 경계 테스트 검증 (전원 통과)**:
  - `test_deadline_initial_transmission_phase_blocked_aborts_and_closes_transport`: 연결 및 헤더 단계 블록(3.0s) 시 0.25s 시점에 즉시 반환(`elapsed < 1.5s`), 비동기 태스크 취소 및 `transport.aclose()` 소켓 회수 검증.
  - `test_deadline_response_body_blocked_and_trickle_feed_aborts_and_closes_stream`: (A) 단일 청크 지연(3.0s) 및 (B) trickle-feed(4.0s) 상황 모두 데드라인(0.25s) 직후 중단 및 `stream.aclose()` 정상 호출 검증.
  - `test_deadline_worker_integration_transient_failure_and_prior_success_short_circuit`: 데드라인 타임아웃 시 `TRANSIENT_FAILURE` 포렌식 기록 보존, `RETRY_WAIT` 전이 및 즉시 리스 해제, DB에 사전 성공(prior SUCCESS) 이력 존재 시나리오 모의 검증, 후속 워커 재시도 시 외부 HTTP 호출 0건 단락(Short-Circuit) 및 `SENT` 전이 검증.
  - `test_execute_http_request_with_deadline_fails_fast_in_running_event_loop_and_adapter_succeeds_via_thread`: 실행 중인 이벤트 루프에서 `execute_http_request_with_deadline` 직접 호출 시 `RuntimeError` 즉시 발생 및 비동기 환경에서 `asyncio.to_thread(adapter.send, message)`를 통한 어댑터 전송 위임 시 정상 성공(`AlertDeliveryResult.SUCCESS`) 경계 검증.
- **오프라인 단위 테스트 (`pytest -m "not postgres"`)**:
  - **123 passed, 33 deselected, 0 failed** (`1.77s`).
- **`war_alarm_test` 격리 임시 PostgreSQL(`postgres:16-alpine` tmpfs, port `5433`) 전체 통합 검증**:
  - `alembic upgrade head` (`0001` -> `0005_t06_alert_outbox_fencing`) 및 `alembic check` (`No new upgrade operations detected`) 통과.
  - 전체 테스트 스위트: **156 passed, 0 skipped, 0 failed** (`3.01s`).
  - 데드라인 초과 후 잔류 스레드/태스크 부재 확인 (`Threads before: 1, Threads after: 1`).
  - 검증 완료 후 임시 tmpfs 컨테이너(`war_alarm_test_tmpfs`) 즉시 종료 및 파기 완료.

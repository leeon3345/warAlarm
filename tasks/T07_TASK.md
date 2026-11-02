# Task 07: FastAPI 상태·사건·알림 조회 API 및 대시보드 (T07)

- **Task ID**: `T07`
- **상태**: `DONE` (구현, 전수 검증 및 사용자 최종 승인 완료)
- **선행 조건**: `T01`~`T06` 완료 (156개 테스트 전원 통과, Alembic `0005` 완료)
- **후속 연계**: `T08` (외부 heartbeat 및 장애 감시 연동)

---

## 1. 구현 목표 및 핵심 보안/아키텍처 모델

1. **엄격한 조회 전용(Read-Only) 아키텍처 및 세션 방어 체계**
   - 사용자 권고 및 설계 합의에 따라, 인증·CSRF·RBAC 인프라가 수립되기 전까지 상태를 변경할 수 있는 수동 재큐잉 쓰기 API/UI(`POST /requeue`)를 철저히 배제하고 **100% 읽기 전용(Read-Only) 조회 API 및 상황실 모니터링 대시보드**로 범위를 엄격히 한정.
   - **PostgreSQL 엔진 레벨 `SET TRANSACTION READ ONLY` 강제 (`get_readonly_db_session`)**:
     - 커넥션 획득 즉시 `SET TRANSACTION READ ONLY`를 실행하여 PostgreSQL 엔진 레벨에서 `INSERT`/`UPDATE`/`DELETE` 쿼리를 원천 차단.
     - 종료 시 `session.commit()`이 아닌 `session.rollback()`을 명시적으로 호출하여 불필요한 트랜잭션 로그 기록 및 테이블 락 잔류 방지.
   - **인메모리 다이얼렉트 독립 보조 가드 (`before_flush` + `do_orm_execute`)**:
     - PostgreSQL의 DB 레벨 트랜잭션 읽기 전용이 진정한 주 방어선이며, SQLite 등 테스트 환경에서의 인메모리 가드는 애플리케이션 레벨의 보조 방어선(defense-in-depth)임.
     - `before_flush`: ORM dirty 객체 flush 시도시 `RuntimeError` 발생.
     - `do_orm_execute`: SQLAlchemy Core DML (`insert`, `update`, `delete`)뿐만 아니라, 주석(`/* ... */`, `-- ...`) 및 문자열 리터럴을 제거한 SQL 텍스트 분석을 통해 주석 접두 DML 및 CTE(`WITH ... INSERT/UPDATE/DELETE`) DML 실행을 감지하여 즉시 `RuntimeError`로 차단. (단, 적법한 `WITH ... SELECT`는 정상 허용).
   - **운영 전제 및 접근 경계 (Access Boundary)**:
     - 인증이 없는 조회 API와 대시보드가 알림 페이로드 및 전송 이력을 반환하므로, **공용 인터넷 직접 노출을 금지**하고 신뢰된 내부 네트워크(Localhost 바인딩, 사설 VPN, 또는 mTLS/인증 리버스 프록시 뒤)에서만 접근 가능하도록 운영 전제를 명시.

2. **DB 타임아웃 3계층 모델 및 Lifespan 협조적 대기 제한의 실제 범위**
   - **타임아웃 3계층 모델의 명확한 역할 분리**:
     1. **DB 연결 타임아웃 (`db_connect_timeout_sec`, 기본값 3초)**:
        - **제한 대상**: PostgreSQL 서버와의 TCP 연결 수립 및 인증 핸드셰이크 단계.
        - **설정 방식**: `create_db_engine()`의 `connect_args["connect_timeout"]`으로 주입. 기존 `http_connect_timeout_sec`와 명확히 분리된 전용 설정.
        - **효과**: 네트워크 단절, 방화벽 블랙홀, DB 서버 다운 시 무한 대기를 방지하고 3초 내에 `OperationalError` 발생. (단, 연결 수립 이후의 쿼리 실행 지연은 제한하지 못함).
     2. **DB 쿼리/문장 타임아웃 (`db_statement_timeout_sec`, 기본값 5초)**:
        - **제한 대상**: 연결 수립 후 개별 SQL 문장(`SELECT`, DML 등)의 PostgreSQL 서버 내 실행 시간.
        - **설정 방식**: `create_db_engine()`의 `connect_args["options"]`에 `-c statement_timeout={ms}`로 주입.
        - **효과**: 풀에서 획득하는 모든 커넥션(lifespan ping뿐만 아니라 `/readyz`, `/api/v1/status`, `/api/v1/incidents` 및 대시보드 쿼리 등 모든 일반 요청 세션)에 적용되어, 슬로우 쿼리나 락 대기로 인한 연결 고갈을 PostgreSQL 엔진 레벨에서 5초 시점에 강제 취소(`canceling statement due to statement timeout`).
     3. **Lifespan 협조적 대기 제한 (`asyncio.timeout(5.0)`)**:
        - **제한 대상**: FastAPI 애플리케이션 시작/종료 시 이벤트 루프 코루틴의 최대 대기 시간.
        - **스레드 취소의 한계**: `asyncio.timeout()`은 asyncio 코루틴에 대한 데드라인일 뿐이며, `asyncio.to_thread()`로 위임된 OS/C-레벨 워커 스레드를 강제로 종료(preemptive kill)하지 못함. 코루틴 취소 후에도 해당 워커 스레드는 C-레벨 소켓/드라이버 호출이 완료될 때까지 백그라운드에서 계속 실행됨.
        - **타임아웃 취소 후 커넥션 수명과 종료 동작**: 코루틴 취소 시 `engine.dispose()`를 호출하여 커넥션 풀을 교체함. 백그라운드에서 뒤늦게 복귀하는 지연 스레드의 커넥션은 폐기된 이전 풀로 반환되어 재사용되지 않고 즉시 닫힘. 실증되지 않은 "스레드 즉각 강제 소멸" 등은 주장하지 않으며, worker thread가 백그라운드에서 완료된 뒤 풀이 교체·정리되는 동작만을 보장 범위로 규정.

3. **오류 로그 비밀정보 보호 및 무누출 원칙**
   - **전방위 마스킹 패턴 (`sanitize_error_message`)**:
     - PostgreSQL DSN 인증 정보 및 호스트/포트: `postgresql://***REDACTED_AUTH***@***REDACTED_HOST***/db`
     - DB 연결 실패 메시지: `connection to server at "***REDACTED_HOST***", port *** failed`
     - 호스트 거부 메시지: `on host "***REDACTED_HOST***" and accepting TCP/IP connections on port ***`
     - 사용자명/역할 노출: `for user "***REDACTED_USER***"`, `role '***REDACTED_USER***'`
     - SQL 실행 파라미터: `[parameters: ***REDACTED_SQL_PARAMS***]` (`re.DOTALL` 적용)
     - 텔레그램/디스코드/슬랙 토큰 및 웹훅: `/bot***REDACTED***`, 웹훅 URL 마스킹, `Authorization: ***REDACTED***`
   - **`RequestValidationError` 원시 입력값 노출 차단**:
     - 422 에러 응답에서 `str(exc)`를 그대로 반환하지 않고, `exc.errors()`에서 원시 `input` 값을 제거한 채 `{loc}: {msg} ({type})` 형태로만 요약 생성하고 `sanitize_error_message`를 적용. 잘못된 쿼리 값에 포함된 토큰이나 DSN이 422 응답 본문에 일절 노출되지 않음.
   - **로그 및 응답 격리**:
     - `readiness`, `status`, `lifespan`, 일반 예외 처리(`@app.exception_handler`) 등 모든 경로에서 원본 예외와 traceback을 마스킹.
     - `raise ... from None`을 적용하여 프레임워크가 원본 DSN/인증정보가 담긴 예외 체인을 stderr나 로그에 그대로 덤프하는 현상 원천 방지.

4. **N+1 쿼리 방지 로딩 전략 및 텔레메트리**
   - 사건 목록: 결정론적 Keyset 커서(`(last_observed_at, id)`) 페이지네이션 및 다차원 필터링 (`severity`, `verification`, `action`, `region`, `status`, `since`, `until`).
   - 사건 상세: `selectinload(Incident.assessments)`와 `joinedload(Incident.source_links).joinedload(IncidentSource.source_record).joinedload(SourceRecord.source)`로 단 2회의 쿼리로 Provenance 및 3축 평가 이력 인출.
   - 3단계 헬스 판정: Fresh($\le 2\times$), Stale($2\times \sim 5\times$ 또는 실패 3~9회), Down($> 5\times$ 또는 실패 $\ge 10$회), 아웃박스/데드레터 정량 임계치 기반 Healthy/Degraded/Unhealthy 판정.

5. **상황실 운영자 대시보드 UI (Jinja2 SSR No-Build)**
   - 1 OCPU / 6GB RAM 저사양 환경에 맞춘 No-Build 서버 사이드 렌더링.
   - `dashboard.html`: 상단 헤더 헬스 게이지, 실시간 위기 사건 카드/테이블, 3축 평가 뱃지 시각화, 출처별 신선도 모니터, 알림 아웃박스 파이프라인 통계.
   - `incident_detail.html`: 원본 증거(Provenance) 타임라인 및 3축 평가 결정 근거 상세 뷰.
   - `dashboard.css`: 10KB 미만의 모던 고대비 다크 테마 시맨틱 CSS (외부 CDN 무종속).
   - `dashboard.js`: 15초 주기 가벼운 Fetch Polling 및 뱃지 상태 실시간 업데이트.

---

## 2. 변경 및 생성 파일 목록

### 신규 생성 파일
- `src/war_alarm/api/__init__.py`
- `src/war_alarm/api/app.py`
- `src/war_alarm/api/deps.py`
- `src/war_alarm/api/errors.py`
- `src/war_alarm/api/schemas/__init__.py`
- `src/war_alarm/api/schemas/status.py`
- `src/war_alarm/api/schemas/incidents.py`
- `src/war_alarm/api/schemas/sources.py`
- `src/war_alarm/api/schemas/alerts.py`
- `src/war_alarm/api/v1/__init__.py`
- `src/war_alarm/api/v1/router.py`
- `src/war_alarm/api/v1/status.py`
- `src/war_alarm/api/v1/incidents.py`
- `src/war_alarm/api/v1/sources.py`
- `src/war_alarm/api/v1/alerts.py`
- `src/war_alarm/web/__init__.py`
- `src/war_alarm/web/router.py`
- `src/war_alarm/web/templates/base.html`
- `src/war_alarm/web/templates/dashboard.html`
- `src/war_alarm/web/templates/incident_detail.html`
- `src/war_alarm/web/static/css/dashboard.css`
- `src/war_alarm/web/static/js/dashboard.js`
- `tests/test_api_and_dashboard.py`
- `tasks/T07_TASK.md`

### 수정된 기존 파일
- `pyproject.toml` (`fastapi>=0.111.0,<1.0.0`, `jinja2>=3.1.4,<4.0.0` 의존성 추가)
- `src/war_alarm/config.py` (`db_connect_timeout_sec`, `db_statement_timeout_sec` 전용 DB 타임아웃 필드 분리 추가)
- `src/war_alarm/db/session.py` (`create_db_engine()`에 `statement_timeout` 및 `db_connect_timeout_sec` 주입)
- `src/war_alarm/notifier/base.py` (`sanitize_error_message`에 사용자명, 호스트, 포트, DSN, SQL 파라미터 정규식 마스킹 추가)
- `src/war_alarm/db/repositories.py` (T07 읽기 전용 최적화 조회 함수 8종 추가 및 `record_assessment_and_enqueue_alerts` timestamp 파라미터 연계)
- `src/war_alarm/engine/service.py` (`record_assessment_and_enqueue_alerts`에 평가 시각 `now=eval_time` 전달)
- `tests/conftest.py` (`pg_engine` fixture에서 `create_db_engine()` 사용)
- `tests/test_alert_outbox_and_notifier.py` (시뮬레이션 시간 테스트 정렬)

---

## 3. 실제 테스트 및 검증 결과 (2026-11-02)

- **공백·포맷·EOF 검증 (신규 및 수정 전체 파일 전수 검사)**:
  - `git diff --check`: Clean (Exit Code 0).
  - 전체 파일 정밀 검사: Trailing whitespace 0건, CRLF carriage return 0건, EOF newline 누락 0건으로 통과.
- **오프라인 무소켓 ASGI 통합 테스트 스위트 (`pytest tests/test_api_and_dashboard.py`)**:
  - `test_healthz_and_readyz_probes`: Liveness 200 및 Readiness 200 검증.
  - `test_readyz_database_unavailable_returns_503`: DB 다운 시 503 RFC 7807 에러 응답 검증.
  - `test_system_status_three_tier_evaluation`: 정상(healthy) 및 지연/데드레터(degraded) 상태 판정 검증.
  - `test_incident_list_filtering_and_keyset_cursor_pagination`: 25건 시드 데이터 대상 Keyset 커서 순회 및 중복/누락 없는 페이지네이션 일관성 검증.
  - `test_incident_detail_provenance_and_explainability`: N+1 쿼리 없는 단 2회 쿼리로 Provenance 및 3축 평가 이력(판정 근거) 매핑 검증.
  - `test_sources_and_alerts_endpoints`: 출처 신선도 계산 및 알림 아웃박스/전송이력 텔레메트리 검증.
  - `test_readonly_session_enforcement`: ORM flush, Core DML (`insert`, `update`, `delete`), Raw SQL DML (`INSERT`, `UPDATE`, `DELETE`), 주석 접두 DML (`/*...*/`, `--...`), CTE DML (`WITH... INSERT/UPDATE/DELETE`) 차단 및 적법한 CTE `SELECT` 허용 검증.
  - `test_secret_redaction_and_db_exception_protection`: DSN 비밀번호, 사용자명, 호스트, SQL 파라미터, 텔레그램 토큰, 웹훅 URL이 모든 엔드포인트 응답 및 서버 로그에서 마스킹되며, 422 `RequestValidationError` 응답 본문에도 쿼리 파라미터 원시값이 노출되지 않음을 검증.
  - `test_dashboard_ssr_rendering`: 대시보드 및 사건 상세 HTML 렌더링 검증.
  - `test_lifespan_startup_and_shutdown_in_threadpool`: Lifespan startup ping, shutdown dispose, timeout cancellation 후 detached worker thread 비동기 완료 및 `engine.dispose()` 호출 검증.
  - `test_bad_request_enum_filters_return_rfc7807`: 잘못된 파라미터 시 400 Bad Request RFC 7807 검증.
  - **11 passed, 1 skipped in 0.65s**.
- **오프라인 전체 단위/통합 테스트 스위트 (`pytest`)**:
  - **139 passed, 29 skipped in 2.03s** (PostgreSQL 전용 29건 정상 스킵).
- **격리된 PostgreSQL 16 (`postgres:16-alpine` tmpfs, port `5433`) 라이브 통합 검증**:
  - `alembic upgrade head`: 마이그레이션 0001 -> 0005 적용 성공.
  - `alembic check`: 모델 메타데이터와 DB 스키마 간 차이 없음 (`No new upgrade operations detected`).
  - `test_pg_readonly_session_set_transaction_read_only_blocks_dml`:
    - 일반 요청 세션에서 `SHOW statement_timeout`이 `5s` 또는 `5000ms`로 활성화됨을 검증.
    - `db_statement_timeout_sec=1`로 구성된 엔진에서 `SELECT pg_sleep(1.5)` 쿼리 실행 시 PostgreSQL 엔진 레벨에서 `canceling statement due to statement timeout`으로 강제 취소됨을 검증.
    - `SET TRANSACTION READ ONLY`가 `INSERT` 및 `UPDATE`를 모두 거부(`read-only transaction`)함을 검증.
  - 전체 테스트 스위트 (`pytest`): **168 passed, 0 failed, 0 skipped in 4.34s** (100% 통과).

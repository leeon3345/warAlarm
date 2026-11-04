# Task 10: 스케줄러 및 주기적 파이프라인 오케스트레이션 (T10)

- **Task ID**: `T10`
- **상태**: `IMPLEMENTED` (코어 스케줄러 오케스트레이터 구현, 동시성·비차단·파일락 경합·next_run_at 스킵폭주 방지 4대 핵심 경계 보완 완료, 13개 T10 단위/통합 테스트 전원 통과, 전체 회귀 테스트 194 passed / 30 skipped)
- **선행 조건**: `T01`~`T09` 완료
- **후속 연계**: 프로덕션 배포 및 Docker Compose / Systemd Timer / OS Cron 컨테이너 인프라 등록

---

## 1. 구현 목표 및 핵심 보안/아키텍처 설계 원칙

### 1.1 T09 단일 실행 파이프라인과의 결합 및 아키텍처 역할 분담
1. **단일 서비스 파사드 결합**:
   - T09에서 구현된 `BackupService`(`PgDumper` + HKDF/AES-256-GCM 암호화 + 원자적 매니페스트 + `RetentionManager` 보존 정리 + `SFTPOffsiteUploader` 원격 동기화), `DisasterRecoveryRestorer`(격리 클러스터 식별자 검증 + `war_alarm_drill_*` 임시 DB 수명주기 + 카탈로그 실사 + 소유권 토큰 기반 안전 삭제), 그리고 `PipelineWatchdog` 시스템 상태 점검을 주기적으로 스케줄링하는 마스터 오케스트레이터 `PipelineOrchestrator`를 신설.
2. **기존 컴포넌트와의 명확한 역할 분담**:
   - `CollectionScheduler`: 외부 OSINT 출처 수집 전용 동기 폴링 스케줄러 (DB 행 락 `FOR UPDATE SKIP LOCKED`).
   - `RecordProcessingWorker` / `NotificationWorker`: 파이프라인 데이터 정규화 및 알림 발송 큐 워커.
   - `MonitoringLifecycleManager`: FastAPI 프로세스 수명주기(`lifespan`) 전용 워치독 관리자.
   - `PipelineOrchestrator`: 시스템 차원의 장주기 백업, 재해 복구 드릴, 워치독 종합 감시를 전담하는 백그라운드 오케스트레이터.
3. **기본 스케줄 잡(Job) 자동 등록**:
   - `backup`: 기본 주기 6시간(`backup_schedule_interval_sec = 21600`), 기동 시 즉시 실행 안 함(`run_on_startup = False`).
   - `restore_drill`: 기본 주기 30일(`restore_drill_schedule_interval_sec = 2592000`), 기동 시 즉시 실행 안 함(`run_on_startup = False`).
   - `watchdog`: 기본 주기 60초(`watchdog_schedule_interval_sec = 60`), 기동 시 즉시 1회 점검 수행(`run_on_startup = True`).

### 1.2 비차단(Non-blocking) 워커 디스패치 및 `next_run_at` 스킵 폭주 방어
1. **비차단 백그라운드 워커 스레드 디스패치 (`tick(wait=False)`)**:
   - 백그라운드 데몬 루프(`_run_loop`)는 `tick(wait=False)`를 호출하여 장시간 소요되는 `backup` 또는 `restore_drill` 작업을 독립 워커 스레드로 디스패치하고 즉시 반환.
   - 백업 작업이 수십 분 동안 실행 중이더라도 메인 틱 루프가 블로킹되지 않으므로, 60초 주기의 `watchdog` 잡이 지연이나 기아 없이 제시간에 실행됨.
2. **`next_run_at` 선행 갱신 및 1Hz 스킵 폭주 방어**:
   - **정상 실행 중 오탐 방지**: 워커 스레드 시작(`worker_thread.start()`) **전**에 메인 스레드에서 `job.advance_schedule(eval_time)`을 호출하여 `next_run_at`을 차기 주기로 선행 전진. 잡이 백그라운드에서 실행되는 동안 후속 1초 틱들에서 `job.is_due()`가 `False`로 유지되므로 정상 실행 중 가짜 `concurrency_guard_active` 스킵이 원천 방지됨 (`skipped_count == 0` 유지).
   - **주기 중첩 시 단 1회 스킵 보장**: 차기 주기가 실제로 도래하여 `job.lock.locked()`로 스킵될 때에도 즉시 `job.advance_schedule(eval_time)`을 호출하여 다음 주기로 전진시킴으로써, 1초마다 스킵 경보가 폭주하는 현상(1Hz Metric/Log Storm)을 원천 차단하고 해당 주기에 대해 **정확히 1회만** 스킵이 기록되도록 보장.
3. **DB 세션 스레드 안전성 (Thread-Safe DB Sessions)**:
   - `session_scope(self.session_factory)`를 통해 각 작업(하트비트 기록, 워치독 상태 조회 등)이 스레드별로 독립된 `Session` 인스턴스를 생성·커밋·정리하므로 스레드 간 세션 경합 및 커넥션 누수가 원천 차단됨.

### 1.3 중복 실행 원천 차단 및 프로세스 간 파일 락 경합 방어
1. **인-프로세스 상호 배제 뮤텍스 (`self.lock`)**:
   - 이전 주기의 작업이 아직 진행 중일 때 다음 스케줄 주기가 도래하면, 논블로킹 락 획득 시도(`self.lock.acquire(blocking=False)`)가 실패하여 즉각 **SKIPPED** 처리 (`status = JobStatus.SKIPPED`, `skip_reason = "concurrency_guard_active"`).
2. **프로세스 간 파일 락 경합(Lock Busy)과 실제 백업 실패의 엄격한 분리**:
   - 수동 CLI 실행 등 타 프로세스가 이미 백업 파일 락(`.backup.lock`)을 점유 중이어서 발생한 동시성 경합(`RetentionLockError`, `LockWaitTimeoutError`, `BlockingIOError`)을 `is_lock_contention_error()`로 자동 식별.
   - 락 경합 시 치명적 백업 실패(`HeartbeatErrorCode.BACKUP_FAILED`)로 오기록하지 않고, `status = JobStatus.SKIPPED`, `skip_reason = "inter_process_lock_busy"`로 안전하게 스킵 처리하여 On-Call 오경보(False Alarm)를 원천 방어.

### 1.4 안전한 종료 (Graceful Shutdown & Signal Handling)
1. **협조적 중단 플래그 (`_stop_event`)**:
   - `SIGINT`, `SIGTERM` 신호 수신 또는 `stop()` 호출 시 즉각 `_stop_event.set()`이 설정되어 신규 잡 스케줄링(`tick()`)이 즉시 0건 반환으로 중단됨.
2. **진행 중 잡 드레인(Drain) 및 임시 리소스 보존**:
   - `stop(timeout_sec=...)` 호출 시 설정된 타임아웃 예산(`scheduler_shutdown_timeout_sec`, 기본 30초) 내에서 현재 실행 중인 백업/복구 작업 스레드가 완료되기를 대기.
   - T09에서 구현된 `try ... finally` 블록에 의해 임시 암호화 파일(`.enc.tmp`), 임시 `PGPASSFILE`(0700 디렉터리 내), 및 임시 드릴 데이터베이스(`war_alarm_drill_*`)가 안전하게 정리되거나 커밋됨.

### 1.5 설정 유효성 검증 및 결정론적 시간 제어
1. **`Settings` 스케줄 설정 엄격 검증**:
   - 모든 스케줄 주기/타임아웃 설정값(`backup_schedule_interval_sec`, `restore_drill_schedule_interval_sec`, `watchdog_schedule_interval_sec`, `scheduler_tick_interval_sec`, `scheduler_shutdown_timeout_sec`)에 양수 검증(`gt=0`) 강제.
   - `backup_schedule_interval_sec`가 워치독의 `BACKUP_STALE` 판정 임계값(24시간 = 86400초)을 초과하지 못하도록 상한 검증(`le=86400`) 강제.
2. **결정론적 시간 공급자 주입 (`clock` / `now_fn`)**:
   - `FakeClock`을 주입하여 `sleep` 대기 없이 6시간, 12시간, 30일 간격을 밀리초 단위로 전진시켜 100% 결정론적으로 검증.

---

## 2. 테스트 및 검증 결과

1. **T10 전용 테스트 스위트 (`tests/test_scheduler_and_orchestrator.py`)**:
   - `test_job_concurrency_guard_skips_overlapping_run`: 선행 작업 진행 중 차기 틱 호출 시 `status == SKIPPED`, `skip_reason == "concurrency_guard_active"` 판정 통과.
   - `test_orchestrator_concurrency_guard_telemetry`: 오케스트레이터의 스킵 텔레메트리(`skipped_count`, `is_locked`) 정상 반영 통과.
   - `test_orchestrator_fault_isolation_and_secret_masking`: 백업 오류 발생 시 루프 비중단, 잡 격리, 마스터 키/DB 비밀번호 `***REDACTED***` 마스킹 통과.
   - `test_graceful_shutdown_ceases_scheduling_and_drains`: 셧다운 신호 시 신규 잡 스케줄 차단 및 진행 중 작업 완료 대기 통과.
   - `test_graceful_shutdown_timeout_warning`: 작업 지연으로 데드라인 초과 시 `stop() == False` 및 크리티컬 로그 방출 통과.
   - `test_signal_handler_installation_main_thread`: 메인 스레드 SIGINT/SIGTERM 핸들러 설치 예외 안전성 통과.
   - `test_deterministic_schedule_intervals`: 6시간 주기 백업, 30일 주기 드릴, 기동 시 워치독 1회 즉시 실행의 결정론적 클럭 전진 통과.
   - `test_backup_success_records_healthy_heartbeat`: 백업 성공 시 DB `backup` 스테이지 `healthy` 기록 및 워치독 연동 통과.
   - `test_backup_failure_records_failed_heartbeat_and_triggers_watchdog`: 백업 실패 시 DB `backup` 스테이지 `error` + `BACKUP_FAILED` 기록 및 워치독 에러 판정 통과.
   - `test_watchdog_job_enqueues_heartbeat_signals`: 워치독 잡 실행 시 BackgroundHeartbeatPinger 큐 신호 적재 통과.
   - `test_daemon_non_blocking_worker_dispatch_prevents_watchdog_starvation`: 슬로우 백업 정상 실행 중 `+1s`, `+2s`, `+60s` 틱에서 `skipped_count == 0` 유지 확인 및 6시간 주기 중첩 시 단 1회 스킵 후 `+1s`에서 스킵 폭주 없음(`skipped_count == 1` 불변) 통과.
   - `test_inter_process_lock_contention_skips_without_fatal_heartbeat`: 프로세스 간 백업 파일 락 경합 시 `BACKUP_FAILED` 오기록 없이 `inter_process_lock_busy` 안전 스킵 처리 통과.
   - `test_config_schedule_intervals_validation`: 86400초 초과 거부 및 음수/0 거부 등 경계 유효성 검증 통과.
   - **결과**: **`13 passed in 0.68s`**

2. **프로젝트 전체 단위/통합 테스트 회귀 검증 (`pytest`)**:
   - 총 224개 테스트 수집.
   - **194 passed, 30 skipped in 4.34s (회귀 실패 0건, 에러 0건)**.
   - PostgreSQL 데몬 연동 테스트 30건은 격리 원칙에 따라 안전하게 스킵(Skipped)으로 엄격히 분리 보고.

3. **코드 스타일 및 포맷 검증 (`git diff --check`)**:
   - 트레일링 공백 및 CRLF 0건 (Clean).

---

## 3. T10 완료 판정 및 후속 인계 사항

1. **T10 완료 승인 (Sign-off Ready)**:
   - 비차단 워커 스레드 디스패치, `next_run_at` 선행 전진 및 1Hz 스킵 폭주 방지, 프로세스 간 파일 락 경합 구분, 설정 유효성 검증, DB 세션 격리까지 완료.
   - T10 핵심 단위/통합 테스트 13건 및 전체 224개 테스트 중 비-라이브 테스트 194건 전원 통과 확인.
   - 따라서 **T10 스케줄러 및 주기적 파이프라인 오케스트레이션 태스크를 최종 완료**로 판정합니다.

2. **후속 인계 연계 항목**:
   - 프로덕션 컨테이너 환경(Docker Compose) 배포 시 `python -m war_alarm.orchestrator --daemon` 컨테이너 서비스 등록.
   - OS 레벨 시스템 타이머(Systemd Timer) 또는 OS Cron을 활용할 경우 `python -m war_alarm.orchestrator --once` 단일 실행 트리거 연동.

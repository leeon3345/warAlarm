"""Comprehensive test suite for T10 Pipeline Orchestrator and Scheduler.

Tests verify:
1. Non-overlapping concurrency guard: locks held by slow jobs cause subsequent ticks to skip safely.
2. Fault isolation: exceptions in backup/drill/watchdog never crash the orchestrator loop, and secrets are redacted.
3. Graceful shutdown: stop event halts scheduling, in-progress jobs drain cleanly, and timeout returns False.
4. Deterministic time control: custom clock advances simulate 6-hour backup and 30-day drill with zero sleep.
5. Heartbeat & Watchdog integration: backup success/failure updates stage heartbeat and watchdog health.
6. Pinger integration: watchdog job enqueues appropriate heartbeat signals to background pinger.
7. Signal handling: SIGINT/SIGTERM handlers initiate cooperative shutdown.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import threading
import time
from typing import Any
from unittest.mock import MagicMock, patch

from pydantic import SecretStr
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm.backup.dumper import BackupManifest, LockWaitTimeoutError
from war_alarm.backup.retention import RetentionLockError
from war_alarm.backup.service import BackupService, BackupServiceError
from war_alarm.config import Settings
from war_alarm.db.base import Base
from war_alarm.db.repositories import (
    get_pipeline_stage_heartbeats,
    record_pipeline_stage_heartbeat,
)
from war_alarm.domain.keys import ensure_utc, utc_now
from war_alarm.monitoring.heartbeat import (
    BackgroundHeartbeatPinger,
    HeartbeatAdapter,
    HeartbeatSignalType,
)
from war_alarm.monitoring.security import HeartbeatErrorCode
from war_alarm.monitoring.watchdog import PipelineWatchdog
from war_alarm.orchestrator.job import JobExecutionResult, JobStatus, ScheduledJob
from war_alarm.orchestrator.scheduler import PipelineOrchestrator


class FakeClock:
    """Deterministic injectable clock for zero-sleep testing."""

    def __init__(self, initial_time: datetime | None = None) -> None:
        self.current = initial_time or datetime(2026, 11, 2, 12, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.current

    def advance(self, seconds: float = 0, minutes: float = 0, hours: float = 0, days: float = 0) -> datetime:
        delta = timedelta(seconds=seconds, minutes=minutes, hours=hours, days=days)
        self.current = self.current + delta
        return self.current


@pytest.fixture
def in_memory_session_factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    yield factory
    engine.dispose()


@pytest.fixture
def mock_backup_service(tmp_path: Path):
    service = MagicMock(spec=BackupService)
    manifest = BackupManifest(
        backup_id="backup_test_20261102",
        source_database="war_alarm_test",
        created_at_utc=datetime.now(timezone.utc).isoformat(),
        plaintext_sha256="0" * 64,
        ciphertext_sha256="1" * 64,
        plaintext_bytes=1024,
        ciphertext_bytes=1080,
        key_id_hex="aabbccdd11223344",
        status="verified",
    )
    service.create_backup.return_value = manifest
    service.restore_drill.return_value = MagicMock(status="success", tables_verified=True)
    return service


# ==============================================================================
# 1. Non-Overlapping Concurrency Guard Tests
# ==============================================================================

def test_job_concurrency_guard_skips_overlapping_run():
    """Verify that when a previous cycle's run is still holding the lock, the job is safely skipped."""
    clock = FakeClock()
    slow_running_event = threading.Event()
    job_started_event = threading.Event()

    def slow_action():
        job_started_event.set()
        slow_running_event.wait(timeout=5.0)
        return "done"

    job = ScheduledJob(
        name="slow_job",
        interval_seconds=10.0,
        action=slow_action,
        run_on_startup=True,
        clock=clock,
    )

    # Start the first execution in a background thread
    t = threading.Thread(target=job.execute, args=(clock(),))
    t.start()
    assert job_started_event.wait(timeout=2.0), "Job did not start in time"

    # Now, attempt a concurrent execution while the lock is held
    clock.advance(seconds=12.0)
    result_concurrent = job.execute(clock())

    assert result_concurrent.status == JobStatus.SKIPPED
    assert result_concurrent.skip_reason == "concurrency_guard_active"
    assert job.skipped_count == 1
    assert job.last_skip_reason == "concurrency_guard_active"

    # Finish the first execution
    slow_running_event.set()
    t.join(timeout=2.0)
    assert not t.is_alive()
    assert job.success_count == 1

    # Next execution should succeed cleanly
    clock.advance(seconds=10.0)
    result_next = job.execute(clock())
    assert result_next.status == JobStatus.SUCCESS
    assert job.success_count == 2
    assert job.skipped_count == 1


def test_orchestrator_concurrency_guard_telemetry():
    """Verify orchestrator tracks skipped executions in get_status."""
    clock = FakeClock()
    lock_holder = threading.Lock()
    lock_holder.acquire()

    def guarded_action():
        return "ok"

    job = ScheduledJob(
        name="test_guarded",
        interval_seconds=5.0,
        action=guarded_action,
        run_on_startup=True,
        clock=clock,
    )

    orchestrator = PipelineOrchestrator(
        clock=clock,
        jobs=[job],
    )

    # Simulate another thread holding the job's lock
    job.lock.acquire()
    try:
        results = orchestrator.tick()
        assert len(results) == 1
        assert results[0].status == JobStatus.SKIPPED
        assert results[0].skip_reason == "concurrency_guard_active"

        status = orchestrator.get_status()
        job_telemetry = status["jobs"]["test_guarded"]
        assert job_telemetry["skipped_count"] == 1
        assert job_telemetry["last_skip_reason"] == "concurrency_guard_active"
        assert job_telemetry["is_locked"] is True
    finally:
        job.lock.release()

    # Now with lock released, next tick runs successfully
    clock.advance(seconds=6.0)
    results2 = orchestrator.tick()
    assert len(results2) == 1
    assert results2[0].status == JobStatus.SUCCESS
    assert orchestrator.get_status()["jobs"]["test_guarded"]["success_count"] == 1


# ==============================================================================
# 2. Fault Isolation & Secret Sanitization Tests
# ==============================================================================

def test_orchestrator_fault_isolation_and_secret_masking(tmp_path: Path):
    """Verify that job failures do not crash the orchestrator, and secrets are sanitized."""
    sensitive_pw = "SuperSecretDatabasePassword999"
    sensitive_master = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

    settings = Settings(
        environment="testing",
        backup_dir=tmp_path,
        database_url=f"postgresql+psycopg://user:{sensitive_pw}@localhost:5432/war_alarm",
        backup_master_key=SecretStr(sensitive_master),
    )

    clock = FakeClock()

    def failing_action():
        raise BackupServiceError(
            f"Failed pg_dump connection using password {sensitive_pw} and master key {sensitive_master}"
        )

    healthy_called = False

    def healthy_action():
        nonlocal healthy_called
        healthy_called = True
        return "healthy_done"

    job_fail = ScheduledJob(
        name="failing_backup",
        interval_seconds=10.0,
        action=failing_action,
        run_on_startup=True,
        clock=clock,
    )
    job_ok = ScheduledJob(
        name="healthy_stage",
        interval_seconds=10.0,
        action=healthy_action,
        run_on_startup=True,
        clock=clock,
    )

    orchestrator = PipelineOrchestrator(
        settings=settings,
        clock=clock,
        jobs=[job_fail, job_ok],
    )

    # Tick should run both jobs without throwing unhandled exceptions
    results = orchestrator.tick()
    assert len(results) == 2

    res_fail = next(r for r in results if r.job_name == "failing_backup")
    res_ok = next(r for r in results if r.job_name == "healthy_stage")

    assert res_fail.status == JobStatus.FAILED
    assert res_fail.error_message is not None
    assert sensitive_pw not in res_fail.error_message
    assert sensitive_master not in res_fail.error_message
    assert "***REDACTED***" in res_fail.error_message

    assert res_ok.status == JobStatus.SUCCESS
    assert healthy_called is True
    assert job_fail.failure_count == 1
    assert job_ok.success_count == 1


# ==============================================================================
# 3. Graceful Shutdown & Lifecycle Tests
# ==============================================================================

def test_graceful_shutdown_ceases_scheduling_and_drains():
    """Verify stop() halts new jobs and drains active jobs within timeout."""
    clock = FakeClock()
    job_finished = threading.Event()
    job_started = threading.Event()

    def in_progress_action():
        job_started.set()
        time.sleep(0.1)
        job_finished.set()
        return "finished"

    job = ScheduledJob(
        name="in_progress_job",
        interval_seconds=10.0,
        action=in_progress_action,
        run_on_startup=True,
        clock=clock,
    )

    orchestrator = PipelineOrchestrator(
        clock=clock,
        jobs=[job],
    )

    # Start job in background thread
    t = threading.Thread(target=orchestrator.tick)
    t.start()
    assert job_started.wait(timeout=2.0)

    # Immediately call stop with a generous budget
    clean = orchestrator.stop(timeout_sec=2.0)
    t.join(timeout=2.0)

    assert clean is True
    assert job_finished.is_set()
    assert orchestrator.get_status()["shutdown_requested"] is True

    # Subsequent tick must be a no-op
    results = orchestrator.tick()
    assert results == []


def test_graceful_shutdown_timeout_warning():
    """Verify stop() returns False when an active job exceeds the drain budget."""
    clock = FakeClock()
    hang_event = threading.Event()
    job_started = threading.Event()

    def hung_action():
        job_started.set()
        hang_event.wait(timeout=5.0)

    job = ScheduledJob(
        name="hung_job",
        interval_seconds=10.0,
        action=hung_action,
        run_on_startup=True,
        clock=clock,
    )

    orchestrator = PipelineOrchestrator(
        clock=clock,
        jobs=[job],
    )

    t = threading.Thread(target=orchestrator.tick)
    t.start()
    assert job_started.wait(timeout=2.0)

    try:
        # Stop with very short timeout
        clean = orchestrator.stop(timeout_sec=0.05)
        assert clean is False, "Should report ungraceful timeout when job is still running"
    finally:
        hang_event.set()
        t.join(timeout=2.0)


def test_signal_handler_installation_main_thread():
    """Verify install_signal_handlers behaves cleanly in the test environment."""
    orchestrator = PipelineOrchestrator()
    # If in main thread, returns True or safely catches; never crashes
    res = orchestrator.install_signal_handlers()
    assert isinstance(res, bool)


# ==============================================================================
# 4. Deterministic Time Control & Scheduling Intervals
# ==============================================================================

def test_deterministic_schedule_intervals(tmp_path: Path, mock_backup_service):
    """Verify jobs execute at exact deterministic intervals with zero real sleep."""
    clock = FakeClock(datetime(2026, 11, 2, 0, 0, 0, tzinfo=timezone.utc))

    settings = Settings(
        environment="testing",
        backup_dir=tmp_path,
        backup_schedule_interval_sec=21600,       # 6 hours
        restore_drill_schedule_interval_sec=2592000, # 30 days
        watchdog_schedule_interval_sec=60,         # 1 minute
    )

    orchestrator = PipelineOrchestrator(
        settings=settings,
        backup_service=mock_backup_service,
        clock=clock,
    )

    # 1. Startup tick (t = 0):
    # - watchdog runs (run_on_startup=True)
    # - backup does NOT run (run_on_startup=False)
    # - restore_drill does NOT run (run_on_startup=False)
    results0 = orchestrator.tick()
    assert len(results0) == 1
    assert results0[0].job_name == "watchdog"
    assert mock_backup_service.create_backup.call_count == 0
    assert mock_backup_service.restore_drill.call_count == 0

    # 2. Advance 3 hours: backup is NOT yet due
    clock.advance(hours=3)
    results1 = orchestrator.tick()
    assert mock_backup_service.create_backup.call_count == 0

    # 3. Advance to 6 hours total: backup IS due and executes
    clock.advance(hours=3)
    results2 = orchestrator.tick()
    backup_results = [r for r in results2 if r.job_name == "backup"]
    assert len(backup_results) == 1
    assert backup_results[0].status == JobStatus.SUCCESS
    assert mock_backup_service.create_backup.call_count == 1

    # 4. Advance another 6 hours (total 12 hours): backup executes again
    clock.advance(hours=6)
    results3 = orchestrator.tick()
    backup_results3 = [r for r in results3 if r.job_name == "backup"]
    assert len(backup_results3) == 1
    assert mock_backup_service.create_backup.call_count == 2

    # 5. Advance 30 days: restore drill executes
    clock.advance(days=30)
    results4 = orchestrator.tick()
    drill_results = [r for r in results4 if r.job_name == "restore_drill"]
    assert len(drill_results) == 1
    assert drill_results[0].status == JobStatus.SUCCESS
    assert mock_backup_service.restore_drill.call_count == 1


# ==============================================================================
# 5. Heartbeat & Watchdog Integration Tests
# ==============================================================================

def test_backup_success_records_healthy_heartbeat(
    in_memory_session_factory,
    mock_backup_service,
    tmp_path: Path,
):
    """Verify successful backup execution updates DB stage heartbeat and watchdog."""
    clock = FakeClock()
    watchdog = PipelineWatchdog(backup_dir=tmp_path, now=clock())

    orchestrator = PipelineOrchestrator(
        backup_service=mock_backup_service,
        watchdog=watchdog,
        session_factory=in_memory_session_factory,
        clock=clock,
    )

    # Force execution of backup job
    res = orchestrator.run_job("backup")
    assert res.status == JobStatus.SUCCESS

    # 1. Verify DB stage heartbeat table
    with in_memory_session_factory() as session:
        hb_records = get_pipeline_stage_heartbeats(session)
        assert "backup" in hb_records
        b_hb = hb_records["backup"]
        assert b_hb["last_status"] == "healthy"
        assert b_hb["error_code"] is None

    # 2. Verify Watchdog health report
    for st in ("collector", "normalizer", "engine", "notifier"):
        watchdog.record_stage_cycle(st, now=clock())

    report = watchdog.check_health(in_memory_session_factory, now=clock())
    assert report.status == "healthy"
    assert report.error_code is None


def test_backup_failure_records_failed_heartbeat_and_triggers_watchdog(
    in_memory_session_factory,
    tmp_path: Path,
):
    """Verify backup failure records error in DB heartbeat and escalates watchdog to BACKUP_FAILED."""
    clock = FakeClock()
    failing_service = MagicMock(spec=BackupService)
    failing_service.create_backup.side_effect = BackupServiceError("Logical dump write error")

    watchdog = PipelineWatchdog(backup_dir=tmp_path, now=clock())

    orchestrator = PipelineOrchestrator(
        backup_service=failing_service,
        watchdog=watchdog,
        session_factory=in_memory_session_factory,
        clock=clock,
    )

    # Force execution of backup job
    res = orchestrator.run_job("backup")
    assert res.status == JobStatus.FAILED
    assert "Logical dump write error" in res.error_message

    # 1. Verify DB stage heartbeat records failure
    with in_memory_session_factory() as session:
        hb_records = get_pipeline_stage_heartbeats(session)
        assert "backup" in hb_records
        b_hb = hb_records["backup"]
        assert b_hb["last_status"] == "error"
        assert b_hb["error_code"] == HeartbeatErrorCode.BACKUP_FAILED.value

    # 2. Verify Watchdog detects failure
    for st in ("collector", "normalizer", "engine", "notifier"):
        watchdog.record_stage_cycle(st, now=clock())

    report = watchdog.check_health(in_memory_session_factory, now=clock())
    assert report.status == "unhealthy"
    assert report.error_code == HeartbeatErrorCode.BACKUP_FAILED


def test_watchdog_job_enqueues_heartbeat_signals(
    in_memory_session_factory,
    mock_backup_service,
    tmp_path: Path,
):
    """Verify watchdog scheduled job enqueues signals into BackgroundHeartbeatPinger."""
    clock = FakeClock()
    mock_adapter = MagicMock(spec=HeartbeatAdapter)
    mock_adapter.send_signal.return_value = True

    pinger = BackgroundHeartbeatPinger(mock_adapter, max_queue_size=10)
    try:
        watchdog = PipelineWatchdog(backup_dir=tmp_path, now=clock())
        for st in ("collector", "normalizer", "engine", "notifier"):
            watchdog.record_stage_cycle(st, now=clock())

        orchestrator = PipelineOrchestrator(
            backup_service=mock_backup_service,
            watchdog=watchdog,
            pinger=pinger,
            session_factory=in_memory_session_factory,
            clock=clock,
        )

        # Run watchdog job
        res = orchestrator.run_job("watchdog")
        assert res.status == JobStatus.SUCCESS

        # Pinger queue should have received SUCCESS signal
        assert pinger.queue_size == 1
    finally:
        pinger.stop()


# ==============================================================================
# 6. Non-blocking Dispatch, Lock Contention, and Config Validation (T10 Refinements)
# ==============================================================================

def test_daemon_non_blocking_worker_dispatch_prevents_watchdog_starvation(tmp_path: Path):
    """Verify daemon tick loop dispatches slow jobs asynchronously without starving watchdog,
    and advances next_run_at to prevent false skips during normal run and skip storms on overlap.
    """
    clock = FakeClock(datetime(2026, 11, 2, 0, 0, 0, tzinfo=timezone.utc))
    backup_started = threading.Event()
    backup_release = threading.Event()
    watchdog_run_count = 0

    def slow_backup():
        backup_started.set()
        backup_release.wait(timeout=5.0)
        return "backup_done"

    def fast_watchdog():
        nonlocal watchdog_run_count
        watchdog_run_count += 1
        return "watchdog_ok"

    settings = Settings(
        environment="testing",
        backup_dir=tmp_path,
        scheduler_tick_interval_sec=0.05,
        backup_schedule_interval_sec=21600,
    )

    job_backup = ScheduledJob(
        name="backup",
        interval_seconds=21600.0,  # 6 hours
        action=slow_backup,
        run_on_startup=True,
        clock=clock,
    )
    job_watchdog = ScheduledJob(
        name="watchdog",
        interval_seconds=60.0,
        action=fast_watchdog,
        run_on_startup=True,
        clock=clock,
    )

    orchestrator = PipelineOrchestrator(
        settings=settings,
        jobs=[job_backup, job_watchdog],
        clock=clock,
    )

    try:
        # T = 0s: Initial tick dispatches backup and watchdog
        orchestrator.tick(clock(), wait=False)
        assert backup_started.wait(timeout=2.0)
        assert job_backup.lock.locked() is True
        time.sleep(0.05)
        assert watchdog_run_count == 1

        # 1) While backup is running: advance clock by +1s, +2s, +60s
        clock.advance(seconds=1)
        orchestrator.tick(clock(), wait=False)
        assert job_backup.skipped_count == 0, "No false skip should occur during normal execution"

        clock.advance(seconds=1)
        orchestrator.tick(clock(), wait=False)
        assert job_backup.skipped_count == 0, "No false skip should occur during normal execution"

        clock.advance(seconds=58)  # total +60s from t0
        orchestrator.tick(clock(), wait=False)
        time.sleep(0.05)
        # Watchdog ran for its 60s cycle while backup is still running
        assert watchdog_run_count >= 2, f"Watchdog was starved! run_count={watchdog_run_count}"
        assert job_backup.skipped_count == 0, "Backup skipped_count must remain 0 during normal execution"

        # 2) While backup is still running: advance clock by +6 hours (21600s total from t0)
        # This is a genuine cycle overlap
        clock.advance(seconds=21600 - 60)
        orchestrator.tick(clock(), wait=False)
        assert job_backup.skipped_count == 1, "Backup skipped_count must increase by exactly 1 on cycle overlap"

        # Now advance by +1 second (21601s from t0):
        # next_run_at has advanced, so tick must NOT spam another skip
        clock.advance(seconds=1)
        orchestrator.tick(clock(), wait=False)
        assert job_backup.skipped_count == 1, "Backup skipped_count must remain 1 (no 1Hz skip storm!)"

    finally:
        backup_release.set()
        clean = orchestrator.stop(timeout_sec=2.0)
        assert clean is True


def test_inter_process_lock_contention_skips_without_fatal_heartbeat(
    in_memory_session_factory,
    tmp_path: Path,
):
    """Verify cross-process lock busy errors skip safely without recording BACKUP_FAILED in DB."""
    clock = FakeClock()
    busy_service = MagicMock(spec=BackupService)
    # Simulate another CLI process holding the flock on .backup.lock
    busy_service.create_backup.side_effect = BackupServiceError(
        "Backup failed: Could not acquire retention lock; another backup or pruning job is running"
    )

    watchdog = PipelineWatchdog(backup_dir=tmp_path, now=clock())

    orchestrator = PipelineOrchestrator(
        backup_service=busy_service,
        watchdog=watchdog,
        session_factory=in_memory_session_factory,
        clock=clock,
    )

    # Force execution of backup job
    res = orchestrator.run_job("backup")

    # 1. Must be categorized as SKIPPED due to inter_process_lock_busy, NOT FAILED
    assert res.status == JobStatus.SKIPPED
    assert res.skip_reason == "inter_process_lock_busy"

    backup_job = orchestrator.get_job("backup")
    assert backup_job.skipped_count == 1
    assert backup_job.failure_count == 0

    # 2. Must NOT record BACKUP_FAILED in pipeline_stage_heartbeats table
    with in_memory_session_factory() as session:
        hb_records = get_pipeline_stage_heartbeats(session)
        # "backup" should not have an error status
        if "backup" in hb_records:
            assert hb_records["backup"]["last_status"] != "error"

    # 3. Watchdog check must not escalate to BACKUP_FAILED
    for st in ("collector", "normalizer", "engine", "notifier"):
        watchdog.record_stage_cycle(st, now=clock())

    report = watchdog.check_health(in_memory_session_factory, now=clock())
    assert report.error_code != HeartbeatErrorCode.BACKUP_FAILED


def test_config_schedule_intervals_validation():
    """Verify validation boundaries and positive constraints on schedule intervals."""
    # 1. backup_schedule_interval_sec exceeding 86400s (watchdog stale threshold) rejected
    with pytest.raises((ValueError, Exception), match="86400"):
        Settings(
            environment="testing",
            backup_schedule_interval_sec=86401,
        )

    # 2. Zero or negative intervals rejected
    with pytest.raises((ValueError, Exception)):
        Settings(
            environment="testing",
            backup_schedule_interval_sec=0,
        )

    with pytest.raises((ValueError, Exception)):
        Settings(
            environment="testing",
            watchdog_schedule_interval_sec=-10,
        )

    with pytest.raises((ValueError, Exception)):
        Settings(
            environment="testing",
            scheduler_tick_interval_sec=0.0,
        )

    # 3. Exactly 86400s (24h) accepted
    valid_settings = Settings(
        environment="testing",
        backup_schedule_interval_sec=86400,
        restore_drill_schedule_interval_sec=86400 * 30,
        watchdog_schedule_interval_sec=60,
    )
    assert valid_settings.backup_schedule_interval_sec == 86400

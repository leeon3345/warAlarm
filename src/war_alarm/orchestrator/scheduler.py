"""Pipeline Orchestrator and Scheduler coordinating periodic backup, DR drill, and watchdog (T10).

Implements Blueprint Section 9, 10.T10:
- Non-overlapping execution guard preventing concurrent overlapping cycles
- Graceful shutdown with signal handling (SIGINT, SIGTERM)
- Fault isolation: individual job errors never abort the orchestrator loop
- Cross-process heartbeat and watchdog integration for backup status
- Deterministic clock injection for zero-sleep testing
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime, timezone
import logging
from pathlib import Path
import signal
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy.orm import Session, sessionmaker

from war_alarm.backup.service import BackupService, BackupServiceError
from war_alarm.config import Settings, get_settings
from war_alarm.db.repositories import consolidate_duplicate_incidents, record_pipeline_stage_heartbeat
from war_alarm.db.session import session_scope
from war_alarm.domain.keys import ensure_utc, utc_now
from war_alarm.monitoring.heartbeat import BackgroundHeartbeatPinger
from war_alarm.monitoring.security import HeartbeatErrorCode
from war_alarm.monitoring.watchdog import PipelineHealthReport, PipelineWatchdog
from war_alarm.notifier.base import sanitize_error_message
from war_alarm.orchestrator.job import (
    JobExecutionResult,
    JobStatus,
    ScheduledJob,
    is_lock_contention_error,
)

logger = logging.getLogger(__name__)


class PipelineOrchestrator:
    """Master orchestrator for periodic pipelines, backups, drills, and health evaluation."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        backup_service: BackupService | None = None,
        watchdog: PipelineWatchdog | None = None,
        pinger: BackgroundHeartbeatPinger | None = None,
        session_factory: sessionmaker[Session] | None = None,
        clock: Callable[[], datetime] | None = None,
        now_fn: Callable[[], datetime] | None = None,
        jobs: Sequence[ScheduledJob] | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._clock: Callable[[], datetime] = clock or now_fn or utc_now
        self.session_factory = session_factory

        # Initialize or adopt BackupService
        self.backup_service = backup_service or BackupService(settings=self.settings)

        # Initialize or adopt PipelineWatchdog
        self.watchdog = watchdog or PipelineWatchdog(
            backup_dir=self.settings.backup_dir,
            backup_max_stale_seconds=86400.0,
            now=self.get_now(),
        )

        self.pinger = pinger

        # Extract sensitive values to mask
        self._secrets_to_mask: list[str] = []
        if self.settings.backup_master_key:
            self._secrets_to_mask.append(self.settings.backup_master_key.get_secret_value())
        if self.settings.backup_sftp_password:
            self._secrets_to_mask.append(self.settings.backup_sftp_password.get_secret_value())
        if self.settings.heartbeat_url:
            self._secrets_to_mask.append(self.settings.heartbeat_url.get_secret_value())
        try:
            parsed_db = urlsplit(self.settings.database_url)
            if parsed_db.password:
                self._secrets_to_mask.append(parsed_db.password)
        except Exception:
            pass

        # Lifecycle management
        self._stop_event = threading.Event()
        self._idle_event = threading.Event()
        self._idle_event.set()
        self._active_jobs: set[str] = set()
        self._state_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._worker_threads: list[threading.Thread] = []
        self._is_running = False
        self._signal_installed = False

        # Register jobs
        self._jobs: dict[str, ScheduledJob] = {}
        if jobs is not None:
            for j in jobs:
                self.add_job(j)
        else:
            self._register_default_jobs()

    def get_now(self) -> datetime:
        """Return the current timestamp from the configured clock."""
        raw = self._clock()
        res = ensure_utc(raw)
        assert res is not None
        return res

    @property
    def jobs(self) -> list[ScheduledJob]:
        """Return a snapshot list of registered scheduled jobs."""
        with self._state_lock:
            return list(self._jobs.values())

    @property
    def is_running(self) -> bool:
        with self._state_lock:
            return self._is_running

    def add_job(self, job: ScheduledJob) -> None:
        """Register a scheduled job into the orchestrator."""
        with self._state_lock:
            self._jobs[job.name] = job
            logger.debug("Registered job %r (interval=%.1fs)", job.name, job.interval_seconds)

    def get_job(self, name: str) -> ScheduledJob | None:
        """Retrieve a registered job by name."""
        with self._state_lock:
            return self._jobs.get(name)

    def _register_default_jobs(self) -> None:
        """Register default scheduled jobs: backup, restore drill, and watchdog."""
        # 1. Periodic Backup Job (default: 6 hours)
        self.add_job(
            ScheduledJob(
                name="backup",
                interval_seconds=float(self.settings.backup_schedule_interval_sec),
                action=self._run_backup_action,
                run_on_startup=False,
                on_success=self._on_backup_success,
                on_failure=self._on_backup_failure,
                clock=self._clock,
            )
        )

        # 2. Periodic Disaster Recovery Drill Job (default: 30 days)
        self.add_job(
            ScheduledJob(
                name="restore_drill",
                interval_seconds=float(self.settings.restore_drill_schedule_interval_sec),
                action=self._run_restore_drill_action,
                run_on_startup=False,
                on_success=self._on_drill_success,
                on_failure=self._on_drill_failure,
                clock=self._clock,
            )
        )

        # 3. Periodic Watchdog Health Check Job (default: 60s)
        self.add_job(
            ScheduledJob(
                name="watchdog",
                interval_seconds=float(self.settings.watchdog_schedule_interval_sec),
                action=self._run_watchdog_action,
                run_on_startup=True,
                clock=self._clock,
            )
        )

        # 4. Duplicate-incident consolidation (T19; default 600s, 0 disables). One transaction per pass: a failure
        #    rolls everything back and the next pass retries. Needs a database session factory.
        if self.session_factory is not None and self.settings.incident_consolidation_interval_sec > 0:
            self.add_job(
                ScheduledJob(
                    name="consolidate_incidents",
                    interval_seconds=float(self.settings.incident_consolidation_interval_sec),
                    action=self._run_consolidate_incidents_action,
                    run_on_startup=False,
                    on_failure=self._on_consolidate_failure,
                    clock=self._clock,
                )
            )

    # -------------------------------------------------------------------------
    # Job Action Implementations
    # -------------------------------------------------------------------------

    def _run_consolidate_incidents_action(self) -> Any:
        """Merge fragmented duplicate incidents. APPLY mode: the transaction commits (CLI default is dry-run)."""
        assert self.session_factory is not None
        with session_scope(self.session_factory) as session:
            result = consolidate_duplicate_incidents(
                session,
                since_hours=self.settings.incident_consolidation_since_hours,
                max_incidents=self.settings.incident_consolidation_max_incidents,
                now=self.get_now(),
            )
        summary = {k: v for k, v in result.items() if k != "plan"}
        if result["merged_incidents"] or result["skipped_processing"]:
            logger.info("Incident consolidation pass: %s", summary)
        return summary

    def _on_consolidate_failure(self, finished_at: datetime, exc: Exception) -> None:
        clean_err = sanitize_error_message(f"{exc.__class__.__name__}: {exc}", extra_secrets=self._secrets_to_mask)
        logger.warning("Incident consolidation pass failed and was rolled back; retrying next interval: %s", clean_err)

    def _run_backup_action(self) -> Any:
        """Execute automated database backup and retention pruning."""
        logger.info("Executing scheduled backup pipeline...")
        return self.backup_service.create_backup(run_sftp=self.settings.backup_sftp_enabled)

    def _on_backup_success(self, finished_at: datetime, result: Any) -> None:
        """Record successful backup heartbeat and notify watchdog."""
        if self.session_factory is not None:
            try:
                with session_scope(self.session_factory) as session:
                    record_pipeline_stage_heartbeat(
                        session,
                        "backup",
                        status="healthy",
                        error_code=None,
                        now=finished_at,
                    )
            except Exception as exc:
                clean_err = sanitize_error_message(str(exc), extra_secrets=self._secrets_to_mask)
                logger.warning("Failed to record backup stage success heartbeat: %s", clean_err)

        if self.watchdog is not None:
            self.watchdog.record_stage_cycle("backup", now=finished_at)

    def _on_backup_failure(self, finished_at: datetime, exc: Exception) -> None:
        """Record failed backup heartbeat and update telemetry."""
        if is_lock_contention_error(exc):
            logger.warning(
                "Skipping backup failure heartbeat recording: cross-process lock contention detected (%s)",
                sanitize_error_message(str(exc), extra_secrets=self._secrets_to_mask),
            )
            return

        if self.session_factory is not None:
            try:
                with session_scope(self.session_factory) as session:
                    record_pipeline_stage_heartbeat(
                        session,
                        "backup",
                        status="error",
                        error_code=HeartbeatErrorCode.BACKUP_FAILED,
                        now=finished_at,
                    )
            except Exception as hb_exc:
                clean_err = sanitize_error_message(str(hb_exc), extra_secrets=self._secrets_to_mask)
                logger.warning("Failed to record backup stage failure heartbeat: %s", clean_err)

        if self.watchdog is not None:
            self.watchdog.record_stage_cycle("backup", now=finished_at)

    def _run_restore_drill_action(self) -> Any:
        """Execute disaster recovery verification drill in isolated instance."""
        logger.info("Executing scheduled disaster recovery drill...")
        return self.backup_service.restore_drill(allow_destructive_restore=True)

    def _on_drill_success(self, finished_at: datetime, report: Any) -> None:
        logger.info("Scheduled disaster recovery drill completed successfully (tables=%s)", getattr(report, "tables_verified", None))

    def _on_drill_failure(self, finished_at: datetime, exc: Exception) -> None:
        clean_err = sanitize_error_message(str(exc), extra_secrets=self._secrets_to_mask)
        logger.error("Scheduled disaster recovery drill failed: %s", clean_err)

    def _run_watchdog_action(self) -> PipelineHealthReport | None:
        """Execute periodic system health assessment and heartbeat signal emission."""
        if self.session_factory is None:
            logger.debug("Skipping watchdog job: session_factory not configured.")
            return None

        now = self.get_now()
        if self.pinger is not None:
            return self.watchdog.evaluate_and_enqueue(
                self.session_factory,
                self.pinger,
                now=now,
            )
        else:
            return self.watchdog.check_health(self.session_factory, now=now)

    # -------------------------------------------------------------------------
    # Core Execution & Deterministic Scheduling
    # -------------------------------------------------------------------------

    def tick(self, now: datetime | None = None, *, wait: bool = True) -> list[JobExecutionResult]:
        """Evaluate all jobs and execute those that are due.

        If wait=True (default for synchronous caller / tests / CLI --once), waits for dispatched
        worker threads to complete and returns their execution results.
        If wait=False (used by background daemon loop), dispatches due jobs asynchronously to
        worker threads without blocking the scheduler tick loop.
        """
        if self._stop_event.is_set():
            logger.debug("Orchestrator tick skipped: shutdown requested.")
            return []

        eval_time = ensure_utc(now) or self.get_now()
        results: list[JobExecutionResult] = []

        jobs_to_run: list[ScheduledJob] = []
        with self._state_lock:
            for job in self._jobs.values():
                if job.is_enabled and job.is_due(eval_time):
                    jobs_to_run.append(job)

        dispatched_threads: list[tuple[ScheduledJob, threading.Thread, dict[str, Any]]] = []

        for job in jobs_to_run:
            if self._stop_event.is_set():
                break

            # 1. Non-overlapping concurrency check before thread dispatch
            if job.lock.locked():
                # Advance next_run_at immediately so subsequent ticks do not repeat the skip every second
                job.advance_schedule(eval_time)
                res = JobExecutionResult(
                    job_name=job.name,
                    status=JobStatus.SKIPPED,
                    started_at=eval_time,
                    finished_at=eval_time,
                    duration_seconds=0.0,
                    skip_reason="concurrency_guard_active",
                )
                job.skipped_count += 1
                job.last_skip_reason = "concurrency_guard_active"
                logger.warning(
                    "Job %r skipped in tick: previous execution is still running in worker thread (concurrency guard active)",
                    job.name,
                )
                results.append(res)
                continue

            # 2. Advance next_run_at BEFORE starting worker thread so subsequent 1s ticks do not consider the job due while running
            job.advance_schedule(eval_time)
            job.last_run_at = eval_time

            # 3. Worker Thread Dispatch
            holder: dict[str, Any] = {}

            def _worker_wrapper(target_job: ScheduledJob, t_now: datetime, res_holder: dict[str, Any]) -> None:
                res_holder["result"] = self._execute_job_guarded(target_job, t_now)

            worker_thread = threading.Thread(
                target=_worker_wrapper,
                args=(job, eval_time, holder),
                name=f"war_alarm_worker_{job.name}",
                daemon=True,
            )

            with self._state_lock:
                self._worker_threads.append(worker_thread)

            worker_thread.start()
            dispatched_threads.append((job, worker_thread, holder))

        if wait:
            for _, w_thread, holder in dispatched_threads:
                w_thread.join()
                res = holder.get("result")
                if res is not None:
                    results.append(res)

        with self._state_lock:
            self._worker_threads = [t for t in self._worker_threads if t.is_alive()]

        return results

    def run_pending(self, now: datetime | None = None, *, wait: bool = True) -> list[JobExecutionResult]:
        """Alias for tick(now), executing all currently pending jobs."""
        return self.tick(now, wait=wait)

    def run_job(self, job_name: str, now: datetime | None = None, *, wait: bool = True) -> JobExecutionResult:
        """Force execution of a specific job by name, respecting concurrency guards."""
        job = self.get_job(job_name)
        if job is None:
            raise KeyError(f"Job {job_name!r} is not registered in orchestrator")

        eval_time = ensure_utc(now) or self.get_now()
        if job.lock.locked():
            job.advance_schedule(eval_time)
            job.skipped_count += 1
            job.last_skip_reason = "concurrency_guard_active"
            logger.warning(
                "Job %r skipped in run_job: previous execution is still running (concurrency guard active)",
                job.name,
            )
            return JobExecutionResult(
                job_name=job.name,
                status=JobStatus.SKIPPED,
                started_at=eval_time,
                finished_at=eval_time,
                duration_seconds=0.0,
                skip_reason="concurrency_guard_active",
            )

        job.advance_schedule(eval_time)
        job.last_run_at = eval_time

        if not wait:
            holder: dict[str, Any] = {}
            worker_thread = threading.Thread(
                target=lambda: holder.setdefault("result", self._execute_job_guarded(job, eval_time)),
                name=f"war_alarm_worker_{job.name}",
                daemon=True,
            )
            with self._state_lock:
                self._worker_threads.append(worker_thread)
            worker_thread.start()
            return JobExecutionResult(
                job_name=job.name,
                status=JobStatus.RUNNING,
                started_at=eval_time,
                finished_at=eval_time,
                duration_seconds=0.0,
            )

        return self._execute_job_guarded(job, eval_time)

    def _execute_job_guarded(self, job: ScheduledJob, now: datetime) -> JobExecutionResult:
        """Run job while tracking active job membership and idle event."""
        with self._state_lock:
            self._active_jobs.add(job.name)
            self._idle_event.clear()

        try:
            return job.execute(now, extra_secrets=self._secrets_to_mask)
        finally:
            with self._state_lock:
                self._active_jobs.discard(job.name)
                if not self._active_jobs:
                    self._idle_event.set()

    # -------------------------------------------------------------------------
    # Lifecycle & Graceful Shutdown
    # -------------------------------------------------------------------------

    def start(self) -> None:
        """Start the background daemon scheduling loop."""
        with self._state_lock:
            if self._is_running:
                return
            self._is_running = True
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="war_alarm_pipeline_orchestrator",
                daemon=True,
            )
            self._thread.start()
            logger.info("Pipeline orchestrator background thread started.")

    def _run_loop(self) -> None:
        """Main loop executed by the background thread."""
        tick_interval = max(0.1, float(self.settings.scheduler_tick_interval_sec))
        while not self._stop_event.is_set():
            try:
                self.tick(wait=False)
            except Exception as exc:
                clean_err = sanitize_error_message(str(exc), extra_secrets=self._secrets_to_mask)
                logger.critical("Unexpected error in orchestrator main loop: %s", clean_err)

            if self._stop_event.wait(timeout=tick_interval):
                break

    def stop(self, timeout_sec: float | None = None) -> bool:
        """Gracefully stop scheduling and drain in-progress jobs.

        Returns True if all active jobs and threads finished cleanly within timeout; False otherwise.
        """
        drain_budget = float(
            timeout_sec
            if timeout_sec is not None
            else self.settings.scheduler_shutdown_timeout_sec
        )
        deadline = time.monotonic() + drain_budget

        with self._state_lock:
            self._is_running = False
            self._stop_event.set()

        # Join the loop thread first
        if self._thread and self._thread.is_alive():
            join_budget = max(0.01, deadline - time.monotonic())
            self._thread.join(timeout=join_budget)

        # Wait for all active in-progress jobs to finish
        rem_budget = max(0.01, deadline - time.monotonic())
        clean_idle = self._idle_event.wait(timeout=rem_budget)

        # Join any remaining worker threads
        with self._state_lock:
            workers = list(self._worker_threads)

        for w in workers:
            if w.is_alive():
                w_budget = max(0.01, deadline - time.monotonic())
                w.join(timeout=w_budget)

        with self._state_lock:
            self._worker_threads = [t for t in self._worker_threads if t.is_alive()]
            active_count = len(self._active_jobs)
            thread_alive = bool(self._thread and self._thread.is_alive()) or bool(self._worker_threads)

        if clean_idle and not thread_alive:
            logger.info("Pipeline orchestrator shutdown cleanly (0 active jobs).")
            return True
        else:
            logger.critical(
                "Pipeline orchestrator shutdown timed out (%d active jobs, thread_alive=%s)",
                active_count,
                thread_alive,
            )
            return False

    def install_signal_handlers(self) -> bool:
        """Register SIGINT and SIGTERM handlers to initiate graceful shutdown."""
        if threading.current_thread() is not threading.main_thread():
            logger.debug("Signal handler installation skipped: not on main thread.")
            return False

        def _handle_signal(signum: int, frame: Any) -> None:
            sig_name = signal.Signals(signum).name
            logger.info("Termination signal received (%s). Ceasing job scheduling...", sig_name)
            self._stop_event.set()

        try:
            signal.signal(signal.SIGINT, _handle_signal)
            signal.signal(signal.SIGTERM, _handle_signal)
            self._signal_installed = True
            logger.info("Installed SIGINT and SIGTERM graceful shutdown handlers.")
            return True
        except (ValueError, AttributeError) as exc:
            logger.debug("Failed to install signal handlers: %s", exc)
            return False

    def get_status(self) -> dict[str, Any]:
        """Return consolidated status and telemetry of the orchestrator and all jobs."""
        with self._state_lock:
            active_list = list(self._active_jobs)
            is_running = self._is_running
            stop_set = self._stop_event.is_set()

        jobs_telemetry = {job.name: job.get_telemetry() for job in self.jobs}

        return {
            "is_running": is_running,
            "shutdown_requested": stop_set,
            "active_jobs": active_list,
            "total_jobs": len(jobs_telemetry),
            "jobs": jobs_telemetry,
        }

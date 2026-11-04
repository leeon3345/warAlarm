"""Job definition, concurrency lock guards, and execution telemetry for T10.

Implements Blueprint Section 9, 10.T10:
- Non-overlapping execution guard (per-job mutex / non-blocking lock)
- Fault-isolated execution (exceptions caught, sanitized, and tracked)
- Deterministic timestamp handling with injected clock
- Safe hook lifecycles (on_success / on_failure)
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
import logging
import threading
from typing import Any

from war_alarm.domain.keys import ensure_utc, utc_now
from war_alarm.notifier.base import sanitize_error_message

logger = logging.getLogger(__name__)


class JobStatus(str, Enum):
    """Execution status for a scheduled pipeline job."""

    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    SKIPPED = "skipped"


class JobSkipError(Exception):
    """Raised when a job action requests an explicit, graceful skip."""

    def __init__(self, reason: str, message: str = "") -> None:
        super().__init__(message or reason)
        self.reason = reason


def is_lock_contention_error(exc: Exception) -> bool:
    """Detect whether an exception was caused by cross-process lock contention (busy lock)."""
    current: BaseException | None = exc
    visited = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        cls_name = current.__class__.__name__
        if cls_name in (
            "RetentionLockError",
            "LockWaitTimeoutError",
            "BlockingIOError",
            "InterruptedError",
        ):
            return True
        if isinstance(current, BlockingIOError):
            return True
        current = current.__cause__ or current.__context__

    msg = str(exc).lower()
    indicators = (
        "could not acquire retention lock",
        "another backup or pruning job is running",
        "lock wait timeout",
        "pg_dump aborted due to lock wait timeout",
        "resource temporarily unavailable",
        "operation would block",
    )
    return any(ind in msg for ind in indicators)


@dataclass(frozen=True)
class JobExecutionResult:
    """Outcome report for a single job execution sweep."""

    job_name: str
    status: JobStatus
    started_at: datetime
    finished_at: datetime
    duration_seconds: float
    error_message: str | None = None
    skip_reason: str | None = None


class ScheduledJob:
    """Represents a scheduled pipeline job with concurrency guard and fault isolation."""

    def __init__(
        self,
        name: str,
        interval_seconds: float,
        action: Callable[..., Any],
        *,
        run_on_startup: bool = False,
        is_enabled: bool = True,
        on_success: Callable[[datetime, Any], None] | None = None,
        on_failure: Callable[[datetime, Exception], None] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.name = name
        self.interval_seconds = max(0.1, float(interval_seconds))
        self.action = action
        self.run_on_startup = run_on_startup
        self.is_enabled = is_enabled
        self.on_success = on_success
        self.on_failure = on_failure
        self._clock = clock or utc_now
        self.lock = threading.Lock()

        # Lifecycle timestamps
        now = self._get_now()
        self.created_at: datetime = now
        self.last_run_at: datetime | None = None
        self.last_success_at: datetime | None = None
        self.last_failure_at: datetime | None = None
        self.last_status: JobStatus = JobStatus.PENDING
        self.last_error: str | None = None
        self.last_duration_sec: float | None = None
        self.last_skip_reason: str | None = None

        if self.run_on_startup:
            self.next_run_at: datetime = now
        else:
            self.next_run_at: datetime = now + timedelta(seconds=self.interval_seconds)

        # Telemetry counters
        self.run_count: int = 0
        self.success_count: int = 0
        self.failure_count: int = 0
        self.skipped_count: int = 0

    def _get_now(self) -> datetime:
        raw = self._clock()
        res = ensure_utc(raw)
        assert res is not None
        return res

    def advance_schedule(self, current_time: datetime | None = None) -> datetime:
        """Advance next_run_at to the next scheduled interval from current_time."""
        eval_time = ensure_utc(current_time) or self._get_now()
        self.next_run_at = eval_time + timedelta(seconds=self.interval_seconds)
        return self.next_run_at

    def is_due(self, now: datetime) -> bool:
        """Determine whether the job is scheduled to execute at the given timestamp."""
        if not self.is_enabled:
            return False

        eval_time = ensure_utc(now) or self._get_now()
        return eval_time >= self.next_run_at

    def execute(
        self,
        now: datetime,
        *,
        extra_secrets: Sequence[str] | None = None,
    ) -> JobExecutionResult:
        """Execute the job with strict non-overlapping guard and fault isolation."""
        started_at = ensure_utc(now) or self._get_now()

        # 1. Concurrency Guard: Non-blocking acquisition
        acquired = self.lock.acquire(blocking=False)
        if not acquired:
            if self.next_run_at <= started_at:
                self.advance_schedule(started_at)
            self.skipped_count += 1
            self.last_skip_reason = "concurrency_guard_active"
            logger.warning(
                "Job %r skipped: previous execution is still running (concurrency guard active)",
                self.name,
            )
            return JobExecutionResult(
                job_name=self.name,
                status=JobStatus.SKIPPED,
                started_at=started_at,
                finished_at=started_at,
                duration_seconds=0.0,
                skip_reason="concurrency_guard_active",
            )

        self.run_count += 1
        self.last_run_at = started_at
        if self.next_run_at <= started_at:
            self.advance_schedule(started_at)
        self.last_status = JobStatus.RUNNING
        self.last_skip_reason = None

        try:
            result = self.action()
            finished_at = self._get_now()
            duration = max(0.0, (finished_at - started_at).total_seconds())

            self.last_success_at = finished_at
            self.last_status = JobStatus.SUCCESS
            self.last_error = None
            self.last_duration_sec = duration
            self.success_count += 1

            logger.info(
                "Job %r completed successfully in %.3fs (total successes: %d)",
                self.name,
                duration,
                self.success_count,
            )

            if self.on_success is not None:
                try:
                    self.on_success(finished_at, result)
                except Exception as hook_exc:
                    clean_hook_err = sanitize_error_message(str(hook_exc), extra_secrets=extra_secrets)
                    logger.warning("Job %r on_success hook error: %s", self.name, clean_hook_err)

            return JobExecutionResult(
                job_name=self.name,
                status=JobStatus.SUCCESS,
                started_at=started_at,
                finished_at=finished_at,
                duration_seconds=duration,
            )

        except JobSkipError as skip_exc:
            finished_at = self._get_now()
            duration = max(0.0, (finished_at - started_at).total_seconds())
            self.skipped_count += 1
            self.last_skip_reason = skip_exc.reason
            logger.warning(
                "Job %r skipped due to explicit skip condition: %s (reason: %s)",
                self.name,
                str(skip_exc),
                skip_exc.reason,
            )
            return JobExecutionResult(
                job_name=self.name,
                status=JobStatus.SKIPPED,
                started_at=started_at,
                finished_at=finished_at,
                duration_seconds=duration,
                skip_reason=skip_exc.reason,
            )

        except Exception as exc:
            finished_at = self._get_now()
            duration = max(0.0, (finished_at - started_at).total_seconds())

            # Cross-process lock contention check: record skip rather than fatal failure
            if is_lock_contention_error(exc):
                clean_err = sanitize_error_message(str(exc), extra_secrets=extra_secrets)
                self.skipped_count += 1
                self.last_skip_reason = "inter_process_lock_busy"
                logger.warning(
                    "Job %r skipped due to cross-process lock contention: %s",
                    self.name,
                    clean_err,
                )
                return JobExecutionResult(
                    job_name=self.name,
                    status=JobStatus.SKIPPED,
                    started_at=started_at,
                    finished_at=finished_at,
                    duration_seconds=duration,
                    skip_reason="inter_process_lock_busy",
                )

            clean_err = sanitize_error_message(str(exc), extra_secrets=extra_secrets)
            self.last_failure_at = finished_at
            self.last_status = JobStatus.FAILED
            self.last_error = clean_err
            self.last_duration_sec = duration
            self.failure_count += 1

            logger.error(
                "Job %r failed after %.3fs: %s (total failures: %d)",
                self.name,
                duration,
                clean_err,
                self.failure_count,
            )

            if self.on_failure is not None:
                try:
                    self.on_failure(finished_at, exc)
                except Exception as hook_exc:
                    clean_hook_err = sanitize_error_message(str(hook_exc), extra_secrets=extra_secrets)
                    logger.warning("Job %r on_failure hook error: %s", self.name, clean_hook_err)

            return JobExecutionResult(
                job_name=self.name,
                status=JobStatus.FAILED,
                started_at=started_at,
                finished_at=finished_at,
                duration_seconds=duration,
                error_message=clean_err,
            )

        finally:
            self.lock.release()

    def get_telemetry(self) -> dict[str, Any]:
        """Return structured telemetry for this scheduled job."""
        return {
            "name": self.name,
            "interval_seconds": self.interval_seconds,
            "is_enabled": self.is_enabled,
            "is_locked": self.lock.locked(),
            "last_status": self.last_status.value,
            "next_run_at": self.next_run_at.isoformat(),
            "last_run_at": self.last_run_at.isoformat() if self.last_run_at else None,
            "last_success_at": self.last_success_at.isoformat() if self.last_success_at else None,
            "last_failure_at": self.last_failure_at.isoformat() if self.last_failure_at else None,
            "last_duration_sec": self.last_duration_sec,
            "last_error": self.last_error,
            "last_skip_reason": self.last_skip_reason,
            "run_count": self.run_count,
            "success_count": self.success_count,
            "failure_count": self.failure_count,
            "skipped_count": self.skipped_count,
        }

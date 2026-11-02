"""Pipeline health aggregation, worker heartbeat tracking, and watchdog evaluation for T08.

Implements Blueprint Section 8.3 & 10.T08:
- Aggregates 5 core pillars: Database, Collector, Normalizer, Engine, Notifier
- Tracks per-worker cycle timestamps with concurrency-safe locking
- Translates system health into actionable HeartbeatSignalType and abstract HeartbeatErrorCode
- Guarantees database failures or worker hangs never throw unhandled exceptions into caller loops
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import logging
import threading
from typing import Literal

from sqlalchemy.orm import Session, sessionmaker

from war_alarm.db.repositories import (
    get_pipeline_stage_heartbeats,
    get_system_status_telemetry,
)
from war_alarm.db.session import session_scope
from war_alarm.domain.keys import ensure_utc, utc_now
from war_alarm.monitoring.heartbeat import (
    BackgroundHeartbeatPinger,
    HeartbeatSignalType,
)
from war_alarm.monitoring.security import HeartbeatErrorCode
from war_alarm.notifier.base import sanitize_error_message

logger = logging.getLogger(__name__)


REQUIRED_PIPELINE_STAGES: tuple[str, ...] = (
    "collector",
    "normalizer",
    "engine",
    "notifier",
)


@dataclass(frozen=True)
class PipelineHealthReport:
    """Consolidated system and pipeline health status."""

    status: Literal["healthy", "degraded", "unhealthy"]
    error_code: HeartbeatErrorCode | None = None
    db_connected: bool = True
    stale_sources_count: int = 0
    down_sources_count: int = 0
    dead_letter_count: int = 0
    stale_lock_count: int = 0
    stalled_stages: tuple[str, ...] = ()
    evaluated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class PipelineWatchdog:
    """Monitors worker heartbeats and system health to drive external Dead Man's Switch signals."""

    def __init__(
        self,
        *,
        stage_max_stale_seconds: float = 600.0,  # 10 minutes max without worker cycle
        startup_grace_seconds: float = 300.0,   # 5 minutes startup grace period
        required_stages: tuple[str, ...] = REQUIRED_PIPELINE_STAGES,
        now: datetime | None = None,
    ) -> None:
        self.stage_max_stale_seconds = stage_max_stale_seconds
        self.startup_grace_seconds = startup_grace_seconds
        self.required_stages = required_stages
        self._started_at: datetime = ensure_utc(now) or utc_now()
        self._stage_timestamps: dict[str, datetime] = {}
        self._lock = threading.Lock()

    def record_stage_cycle(self, stage: str, now: datetime | None = None) -> None:
        """Record successful completion of a worker cycle for a given pipeline stage."""
        ts = ensure_utc(now) or utc_now()
        with self._lock:
            self._stage_timestamps[stage] = ts

    def get_stalled_stages(
        self,
        *,
        now: datetime | None = None,
        db_stages: dict[str, dict[str, Any]] | None = None,
    ) -> list[str]:
        """Return list of pipeline stages that have not reported within stage_max_stale_seconds."""
        ts = ensure_utc(now) or utc_now()
        stalled: list[str] = []
        is_past_startup_grace = (ts - self._started_at).total_seconds() > self.startup_grace_seconds
        threshold = timedelta(seconds=self.stage_max_stale_seconds)

        with self._lock:
            # 1. Check all required pipeline stages
            for stage in self.required_stages:
                # A. Check DB store first (cross-process visibility)
                db_info = db_stages.get(stage) if db_stages else None
                if db_info is not None:
                    last_seen = db_info["last_heartbeat_at"]
                    last_status = db_info.get("last_status", "healthy")
                    if last_status == "error":
                        stalled.append(stage)
                    elif (ts - last_seen) > threshold:
                        stalled.append(stage)
                    continue

                # B. Fall back to in-memory tracking (single process / unit tests)
                if stage not in self._stage_timestamps:
                    if is_past_startup_grace:
                        stalled.append(stage)
                else:
                    last_seen = self._stage_timestamps[stage]
                    if (ts - last_seen) > threshold:
                        stalled.append(stage)

            # 2. Check any additional registered stages
            for stage, last_seen in self._stage_timestamps.items():
                if stage not in self.required_stages:
                    if (ts - last_seen) > threshold:
                        stalled.append(stage)

        return stalled

    def check_health(
        self,
        session_factory: sessionmaker[Session],
        *,
        now: datetime | None = None,
    ) -> PipelineHealthReport:
        """Inspect database and pipeline metrics to generate a consolidated health report."""
        eval_time = ensure_utc(now) or utc_now()
        db_stages: dict[str, dict[str, Any]] = {}

        try:
            with session_scope(session_factory) as session:
                telemetry = get_system_status_telemetry(session, now=eval_time)
                db_stages = get_pipeline_stage_heartbeats(session)
        except Exception as exc:
            clean_err = sanitize_error_message(f"{exc.__class__.__name__}: {exc}")
            logger.error("Watchdog database health evaluation failed: %s", clean_err)
            stalled_fallback = tuple(self.get_stalled_stages(now=eval_time))
            return PipelineHealthReport(
                status="unhealthy",
                error_code=HeartbeatErrorCode.DB_UNAVAILABLE,
                db_connected=False,
                stalled_stages=stalled_fallback,
                evaluated_at=eval_time,
            )

        stalled_stages = tuple(self.get_stalled_stages(now=eval_time, db_stages=db_stages))
        db_connected = telemetry["database"]["status"] == "connected"
        stale_sources_count = telemetry["collectors"]["degraded_sources"]
        down_sources_count = telemetry["collectors"]["down_sources"]
        dead_letter_count = telemetry["alert_pipeline"]["dead_letter_count"]
        stale_lock_count = telemetry["alert_pipeline"]["stale_locks_count"]
        sys_status = telemetry["status"]

        # Evaluate against health thresholds
        is_unhealthy = False
        error_code: HeartbeatErrorCode | None = None

        if not db_connected:
            is_unhealthy = True
            error_code = HeartbeatErrorCode.DB_UNAVAILABLE
        elif dead_letter_count >= 5:
            is_unhealthy = True
            error_code = HeartbeatErrorCode.DEAD_LETTER_LIMIT
        elif stale_lock_count >= 3:
            is_unhealthy = True
            error_code = HeartbeatErrorCode.STALE_LOCK_LIMIT
        elif stalled_stages:
            is_unhealthy = True
            error_code = HeartbeatErrorCode.WORKER_STALLED

        if is_unhealthy:
            status = "unhealthy"
        elif sys_status in ("degraded", "unhealthy"):
            status = sys_status
            error_code = HeartbeatErrorCode.SLA_BREACH
        else:
            status = "healthy"

        return PipelineHealthReport(
            status=status,
            error_code=error_code,
            db_connected=db_connected,
            stale_sources_count=stale_sources_count,
            down_sources_count=down_sources_count,
            dead_letter_count=dead_letter_count,
            stale_lock_count=stale_lock_count,
            stalled_stages=stalled_stages,
            evaluated_at=eval_time,
        )

    def evaluate_and_enqueue(
        self,
        session_factory: sessionmaker[Session],
        pinger: BackgroundHeartbeatPinger,
        *,
        now: datetime | None = None,
    ) -> PipelineHealthReport:
        """Evaluate system health and enqueue corresponding heartbeat signals into background pinger."""
        report = self.check_health(session_factory, now=now)
        if report.status == "healthy":
            pinger.enqueue(
                HeartbeatSignalType.SUCCESS,
                status="healthy",
            )
        elif report.status == "degraded":
            pinger.enqueue(
                HeartbeatSignalType.DEGRADED,
                status="degraded",
                error_code=report.error_code,
            )
        else:
            # Unhealthy
            pinger.enqueue(
                HeartbeatSignalType.FAILURE,
                status="unhealthy",
                error_code=report.error_code,
            )

        return report

        return report

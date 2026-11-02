"""Single-process synchronous polling scheduler with concurrency locks (T03).

Implements Blueprint Section 2.2, 3.2, 5.2, and Section 14 constraints:
- Polling driven strictly by DB sources and `source_state` (no hardcoded URLs)
- Prevents concurrent overlapping runs for the same source via `FOR UPDATE SKIP LOCKED` lease locks
- Isolates per-source failures so one failing source never aborts the scheduler loop
- Automatic startup recovery of expired locks and pending sources after process restarts
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
import logging
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session, sessionmaker

from war_alarm.collector.retry import classify_retry_decision
from war_alarm.collector.service import SourceCollectionService
from war_alarm.config import Settings, get_settings
from war_alarm.db.models import CollectionRun, Source, SourceState
from war_alarm.db.repositories import (
    record_collection_failure,
    record_pipeline_stage_heartbeat,
)
from war_alarm.db.session import session_scope
from war_alarm.domain.enums import CollectionFailureType
from war_alarm.domain.keys import ensure_utc, utc_now
from war_alarm.monitoring.security import HeartbeatErrorCode
from war_alarm.notifier.base import sanitize_error_message

logger = logging.getLogger(__name__)


class CollectionScheduler:
    """Synchronous polling scheduler managing source lease locks and execution cycles."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        service: SourceCollectionService | None = None,
        *,
        watchdog: Any = None,
        settings: Settings | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._service = service or SourceCollectionService()
        self._watchdog = watchdog
        self._settings = settings or get_settings()

    def claim_next_due_source(
        self,
        session: Session,
        now: datetime,
        lock_timeout_sec: int = 120,
        *,
        exclude_source_ids: set[str] | Sequence[str] | None = None,
    ) -> str | None:
        """Atomically claim the next eligible source using `FOR UPDATE SKIP LOCKED`.

        Criteria:
        1. Source is enabled (`is_enabled == True`)
        2. Scheduled time has arrived (`next_poll_at IS NULL` or `next_poll_at <= now`)
        3. No active lease lock held (`locked_until IS NULL` or `locked_until <= now`)
        4. Not already attempted in the current polling sweep (`id NOT IN exclude_source_ids`)
        """
        current_time = ensure_utc(now, field_name="now")
        assert current_time is not None
        lease_expiry = current_time + timedelta(seconds=lock_timeout_sec)

        where_clauses = [
            Source.is_enabled.is_(True),
            or_(
                SourceState.next_poll_at.is_(None),
                SourceState.next_poll_at <= current_time,
            ),
            or_(
                SourceState.locked_until.is_(None),
                SourceState.locked_until <= current_time,
            ),
        ]
        if exclude_source_ids:
            where_clauses.append(Source.id.not_in(tuple(exclude_source_ids)))

        stmt = (
            select(Source.id, SourceState)
            .join(SourceState, Source.id == SourceState.source_id)
            .where(*where_clauses)
            .order_by(
                SourceState.next_poll_at.asc().nulls_first(),
                Source.id.asc(),
            )
            .limit(1)
            .with_for_update(skip_locked=True)
        )

        row = session.execute(stmt).first()
        if row is None:
            return None

        source_id, state = row[0], row[1]
        state.locked_until = lease_expiry
        session.flush()
        return source_id

    def run_once(
        self,
        now: datetime | None = None,
        *,
        lock_timeout_sec: int = 120,
        max_sources: int = 50,
        rng: Callable[[float, float], float] | None = None,
    ) -> int:
        """Run one polling sweep claiming and collecting all currently due sources.

        Guarantees:
        - Each source is attempted at most once per sweep (prevents repeated claims in the same sweep on failure).
        - Failures and unhandled exceptions record backoff retries immediately so other due sources are not starved.
        - Each source is processed inside its own isolated transaction: one failure never aborts the scheduler loop.
        """
        current_time = ensure_utc(now, field_name="now") if now else utc_now()
        assert current_time is not None
        processed_count = 0
        claimed_in_sweep: set[str] = set()

        try:
            while processed_count < max_sources:
                # Step 1: Claim one source in a short lock transaction excluding already seen sources in this sweep
                claimed_id: str | None = None
                with session_scope(self._session_factory) as claim_session:
                    claimed_id = self.claim_next_due_source(
                        claim_session,
                        now=current_time,
                        lock_timeout_sec=lock_timeout_sec,
                        exclude_source_ids=claimed_in_sweep,
                    )

                if claimed_id is None:
                    break

                claimed_in_sweep.add(claimed_id)

                # Step 2: Execute collection in a dedicated transactional scope
                try:
                    with session_scope(self._session_factory) as exec_session:
                        self._service.execute_collection(
                            exec_session,
                            claimed_id,
                            now=current_time,
                            rng=rng,
                        )
                except Exception as exc:
                    sanitized_err = sanitize_error_message(f"{exc.__class__.__name__}: {exc}")
                    logger.error(
                        "Unexpected error executing collection for source %s: %s",
                        claimed_id,
                        sanitized_err,
                    )
                    # Consistently record failure and schedule backoff retry so other due sources are not starved
                    try:
                        with session_scope(self._session_factory) as release_session:
                            st = release_session.get(SourceState, claimed_id)
                            current_failures = st.consecutive_failures if st else 0
                            decision = classify_retry_decision(
                                CollectionFailureType.UNKNOWN,
                                consecutive_failures=current_failures,
                                now=current_time,
                                rng=rng,
                            )
                            record_collection_failure(
                                release_session,
                                source_id=claimed_id,
                                error_message=f"Scheduler error: {sanitized_err}",
                                next_retry_at=decision.next_retry_at,
                                health_status=decision.health_status,
                                attempted_at=current_time,
                            )
                            run_record = CollectionRun(
                                source_id=claimed_id,
                                started_at=current_time,
                                finished_at=current_time,
                                fetched_count=0,
                                new_records_count=0,
                                failure_type=CollectionFailureType.UNKNOWN,
                                error_detail=f"Scheduler error: {sanitized_err}",
                                duration_ms=0,
                            )
                            release_session.add(run_record)
                    except Exception as release_exc:
                        sanitized_rel = sanitize_error_message(
                            f"{release_exc.__class__.__name__}: {release_exc}"
                        )
                        logger.error(
                            "Failed to record failure for source %s: %s",
                            claimed_id,
                            sanitized_rel,
                        )

                processed_count += 1

            completion_time = ensure_utc(now, field_name="now") if now else utc_now()
            assert completion_time is not None

            # Persist completion heartbeat only when heartbeat monitoring is enabled
            if self._settings.heartbeat_enabled:
                try:
                    with session_scope(self._session_factory) as hb_session:
                        record_pipeline_stage_heartbeat(
                            hb_session,
                            "collector",
                            status="healthy",
                            error_code=None,
                            now=completion_time,
                        )
                except Exception as exc:
                    logger.warning(
                        "Failed to persist collector stage heartbeat: %s",
                        sanitize_error_message(f"{exc.__class__.__name__}: {exc}"),
                    )

            if self._watchdog is not None:
                self._watchdog.record_stage_cycle("collector", now=completion_time)

            return processed_count

        except Exception as unhandled_exc:
            completion_time = ensure_utc(now, field_name="now") if now else utc_now()
            if self._settings.heartbeat_enabled:
                try:
                    with session_scope(self._session_factory) as hb_session:
                        record_pipeline_stage_heartbeat(
                            hb_session,
                            "collector",
                            status="error",
                            error_code=HeartbeatErrorCode.WORKER_STALLED,
                            now=completion_time,
                        )
                except Exception as hb_exc:
                    logger.warning(
                        "Failed to persist collector failure heartbeat: %s",
                        sanitize_error_message(f"{hb_exc.__class__.__name__}: {hb_exc}"),
                    )
            sanitized_fatal = sanitize_error_message(
                f"{unhandled_exc.__class__.__name__}: {unhandled_exc}"
            )
            logger.error("Collector scheduler crashed unhandled: %s", sanitized_fatal)
            raise

    def recover_stale_locks(self, now: datetime | None = None) -> int:
        """Release expired lease locks left behind by crashed worker processes."""
        current_time = ensure_utc(now, field_name="now") if now else utc_now()
        assert current_time is not None

        with session_scope(self._session_factory) as session:
            stmt = select(SourceState).where(
                SourceState.locked_until.is_not(None),
                SourceState.locked_until <= current_time,
            )
            stale_states = list(session.scalars(stmt).all())
            for state in stale_states:
                state.locked_until = None
            session.flush()
            return len(stale_states)

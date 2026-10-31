"""Database-backed persistent queue worker for record normalization (T04).

Implements Blueprint Section 4.4, 5.1, 5.2, and Section 14:
- Atomically claims pending or lock-expired `source_records` via `FOR UPDATE SKIP LOCKED`
- Isolates per-record transactions so failures never corrupt or abort the whole batch
- Enforces state transitions:
  - Success: `normalization_status = 'normalized'`, `processing_status = 'processed'`, `locked_until = NULL`
  - Permanent failure: `normalization_status = 'failed'`, `processing_status = 'failed'` (quarantine)
  - Transient failure: `processing_status = 'pending'`, exponential backoff with Full Jitter
- Automatic recovery of stale lease locks left behind by crashed processes
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
import logging
import time

from sqlalchemy.orm import Session, sessionmaker

from war_alarm.collector.retry import calculate_backoff_delay
from war_alarm.config import Settings, get_settings
from war_alarm.db.models import Source, SourceRecord
from war_alarm.db.repositories import (
    claim_source_records_for_processing,
    complete_source_record_processing,
    fail_source_record_processing,
    recover_stale_record_locks,
    retry_source_record_processing,
)
from war_alarm.db.session import session_scope
from war_alarm.domain.keys import ensure_utc, utc_now
from war_alarm.pipeline.base import (
    BaseNormalizer,
    NormalizedIncidentCandidate,
    PermanentRecordError,
    WorkerBatchResult,
)
from war_alarm.pipeline.normalizer import RecordNormalizer

logger = logging.getLogger(__name__)


class RecordProcessingWorker:
    """Persistent queue worker that claims, normalizes, and updates source records."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        normalizer: BaseNormalizer | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._normalizer = normalizer or RecordNormalizer()
        self._settings = settings or get_settings()

    def claim_batch(
        self,
        session: Session,
        *,
        batch_size: int = 50,
        lock_timeout_sec: int = 120,
        now: datetime | None = None,
    ) -> list[SourceRecord]:
        """Claim a batch of eligible records in the current session."""
        return claim_source_records_for_processing(
            session,
            batch_size=batch_size,
            lock_duration_seconds=lock_timeout_sec,
            now=now,
        )

    def process_single_record(
        self,
        session: Session,
        record_id: int,
        *,
        now: datetime | None = None,
    ) -> NormalizedIncidentCandidate:
        """Process and persist a single record within an existing session."""
        current_time = ensure_utc(now, field_name="now") if now else utc_now()
        assert current_time is not None

        record = session.get(SourceRecord, record_id)
        if record is None:
            raise ValueError(f"SourceRecord {record_id} not found")

        source = session.get(Source, record.source_id) if record.source_id else None
        candidate = self._normalizer.normalize(record, source=source, now=current_time)
        complete_source_record_processing(
            session,
            record_id=record.id,
            candidate=candidate,
            now=current_time,
        )
        return candidate

    def run_once(
        self,
        *,
        batch_size: int = 50,
        lock_timeout_sec: int = 120,
        now: datetime | None = None,
        rng: Callable[[float, float], float] | None = None,
    ) -> WorkerBatchResult:
        """Execute one processing cycle across eligible records in the queue.

        Guarantees:
        - Claims records in an initial short lease-lock transaction.
        - Processes each record in an isolated transaction to prevent batch corruption.
        - Categorizes errors into permanent quarantine vs. transient exponential backoff retry.
        """
        current_time = ensure_utc(now, field_name="now") if now else utc_now()
        assert current_time is not None
        t_start = time.perf_counter()

        claimed_ids: list[int] = []
        with session_scope(self._session_factory) as claim_session:
            claimed = self.claim_batch(
                claim_session,
                batch_size=batch_size,
                lock_timeout_sec=lock_timeout_sec,
                now=current_time,
            )
            claimed_ids = [r.id for r in claimed]

        if not claimed_ids:
            return WorkerBatchResult(
                claimed_count=0,
                processed_count=0,
                failed_count=0,
                retry_count=0,
                duration_ms=0,
            )

        processed_count = 0
        failed_count = 0
        retry_count = 0

        for record_id in claimed_ids:
            try:
                with session_scope(self._session_factory) as exec_session:
                    self.process_single_record(
                        exec_session,
                        record_id,
                        now=current_time,
                    )
                    processed_count += 1
            except PermanentRecordError as exc:
                logger.warning(
                    "Permanent error normalizing record %s; quarantining as failed: %s",
                    record_id,
                    exc,
                )
                try:
                    with session_scope(self._session_factory) as fail_session:
                        fail_source_record_processing(
                            fail_session,
                            record_id=record_id,
                            error_message=str(exc),
                            now=current_time,
                        )
                except Exception as fail_exc:
                    logger.error("Failed to quarantine record %s: %s", record_id, fail_exc)
                failed_count += 1
            except Exception as exc:
                logger.error(
                    "Transient error processing record %s; scheduling backoff retry: %s",
                    record_id,
                    exc,
                )
                try:
                    with session_scope(self._session_factory) as retry_session:
                        rec = retry_session.get(SourceRecord, record_id)
                        current_attempts = getattr(rec, "attempt_count", 0) if rec else 0
                        attempt_number = (current_attempts or 0) + 1
                        delay = calculate_backoff_delay(
                            attempt=attempt_number,
                            base_delay=self._settings.backoff_base_delay_sec,
                            max_delay=self._settings.backoff_max_delay_sec,
                            rng=rng,
                        )
                        next_retry = current_time + timedelta(seconds=delay)
                        retry_source_record_processing(
                            retry_session,
                            record_id=record_id,
                            error_message=str(exc),
                            next_retry_at=next_retry,
                            now=current_time,
                        )
                except Exception as retry_exc:
                    logger.error("Failed to record retry for record %s: %s", record_id, retry_exc)
                retry_count += 1

        duration_ms = max(0, int((time.perf_counter() - t_start) * 1000))
        return WorkerBatchResult(
            claimed_count=len(claimed_ids),
            processed_count=processed_count,
            failed_count=failed_count,
            retry_count=retry_count,
            duration_ms=duration_ms,
        )

    def recover_stale_locks(self, *, now: datetime | None = None) -> int:
        """Release expired lease locks left behind by crashed worker processes."""
        with session_scope(self._session_factory) as session:
            return recover_stale_record_locks(session, now=now)

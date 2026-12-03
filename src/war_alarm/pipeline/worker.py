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
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from war_alarm.collector.retry import calculate_backoff_delay
from war_alarm.config import Settings, get_settings
from war_alarm.db.models import Source, SourceRecord
from war_alarm.db.repositories import (
    claim_source_records_for_processing,
    complete_source_record_processing,
    fail_source_record_processing,
    recover_stale_record_locks,
    record_pipeline_stage_heartbeat,
    retry_source_record_processing,
)
from war_alarm.db.session import session_scope
from war_alarm.domain.keys import ensure_utc, utc_now
from war_alarm.monitoring.security import HeartbeatErrorCode
from war_alarm.notifier.base import sanitize_error_message
from war_alarm.pipeline.base import (
    BaseNormalizer,
    NormalizedIncidentCandidate,
    PermanentRecordError,
    WorkerBatchResult,
)
from war_alarm.pipeline.classifier import (
    ArticleClassificationInput,
    ArticleClassificationResult,
    FallbackClassifierChain,
    apply_ai_classification,
    build_classifier_chain_from_settings,
    classify_candidate_priority,
    mark_unverified_ai_fallback,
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
        *,
        watchdog: Any = None,
        classifier_chain: FallbackClassifierChain | None = None,
        metrics: Any = None,
    ) -> None:
        self._session_factory = session_factory
        self._normalizer = normalizer or RecordNormalizer()
        self._settings = settings or get_settings()
        self._watchdog = watchdog
        self._metrics = metrics
        if classifier_chain is not None:
            self._classifier_chain: FallbackClassifierChain | None = classifier_chain
        elif self._settings.llm_enabled:
            from war_alarm.monitoring.ops_log import make_ai_status_recorder

            self._classifier_chain = build_classifier_chain_from_settings(
                self._settings,
                metrics=metrics,
                status_recorder=make_ai_status_recorder(self._settings),
            )
        else:
            self._classifier_chain = None

    def _quarantine_failed_record(
        self,
        record_id: int,
        exc: Exception,
        current_time: datetime,
    ) -> None:
        sanitized_perm = sanitize_error_message(f"{exc.__class__.__name__}: {exc}") or "PermanentRecordError"
        logger.warning(
            "Permanent error normalizing record %s; quarantining as failed: %s",
            record_id,
            sanitized_perm,
        )
        try:
            with session_scope(self._session_factory) as fail_session:
                fail_source_record_processing(
                    fail_session,
                    record_id=record_id,
                    error_message=sanitized_perm,
                    now=current_time,
                )
        except Exception as fail_exc:
            clean_fail = sanitize_error_message(f"{fail_exc.__class__.__name__}: {fail_exc}")
            logger.error("Failed to quarantine record %s: %s", record_id, clean_fail)

    def _schedule_retry_record(
        self,
        record_id: int,
        exc: Exception,
        current_time: datetime,
        rng: Callable[[float, float], float] | None,
    ) -> None:
        sanitized_trans = sanitize_error_message(f"{exc.__class__.__name__}: {exc}") or "TransientError"
        logger.error(
            "Transient error processing record %s; scheduling backoff retry: %s",
            record_id,
            sanitized_trans,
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
                    error_message=sanitized_trans,
                    next_retry_at=next_retry,
                    now=current_time,
                )
        except Exception as retry_exc:
            clean_retry = sanitize_error_message(f"{retry_exc.__class__.__name__}: {retry_exc}")
            logger.error("Failed to record retry for record %s: %s", record_id, clean_retry)

    def _record_heartbeat(
        self,
        now: datetime,
        *,
        status: str = "healthy",
        error_code: HeartbeatErrorCode | None = None,
    ) -> None:
        if self._settings.heartbeat_enabled:
            try:
                with session_scope(self._session_factory) as hb_session:
                    record_pipeline_stage_heartbeat(
                        hb_session,
                        "normalizer",
                        status=status,
                        error_code=error_code,
                        now=now,
                    )
            except Exception as exc:
                clean_err = sanitize_error_message(f"{exc.__class__.__name__}: {exc}")
                logger.warning("Failed to persist normalizer stage heartbeat: %s", clean_err)

        if self._watchdog is not None:
            self._watchdog.record_stage_cycle("normalizer", now=now)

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

        try:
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
                completion_time = ensure_utc(now, field_name="now") if now else utc_now()
                assert completion_time is not None
                self._record_heartbeat(completion_time, status="healthy", error_code=None)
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

            if self._classifier_chain is None:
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
                        self._quarantine_failed_record(record_id, exc, current_time)
                        failed_count += 1
                    except Exception as exc:
                        self._schedule_retry_record(record_id, exc, current_time, rng)
                        retry_count += 1
            else:
                # Pass 1: Short per-record read TX -> deterministic normalization
                candidates_by_id: dict[int, NormalizedIncidentCandidate] = {}
                for record_id in claimed_ids:
                    try:
                        with session_scope(self._session_factory) as read_session:
                            rec = read_session.get(SourceRecord, record_id)
                            if rec is None:
                                raise ValueError(f"SourceRecord {record_id} not found")
                            src = read_session.get(Source, rec.source_id) if rec.source_id else None
                            candidates_by_id[record_id] = self._normalizer.normalize(
                                rec,
                                source=src,
                                now=current_time,
                            )
                    except PermanentRecordError as exc:
                        self._quarantine_failed_record(record_id, exc, current_time)
                        failed_count += 1
                    except Exception as exc:
                        self._schedule_retry_record(record_id, exc, current_time, rng)
                        retry_count += 1

                # Pass 2: External LLM HTTP classification OUTSIDE any DB transaction (Priority-1 Dual-Check first, Priority-2 Residual second)
                p1_inputs: list[ArticleClassificationInput] = []
                p2_inputs: list[ArticleClassificationInput] = []
                for rec_id, cand in candidates_by_id.items():
                    prio = classify_candidate_priority(cand)
                    if prio <= 0:
                        continue
                    lead_text = (
                        cand.summary
                        if cand.summary
                        else (cand.content_text if cand.content_text != cand.title else "")
                    )
                    pub_iso = cand.published_at.isoformat() if cand.published_at else None
                    item_input = ArticleClassificationInput(
                        id=rec_id,
                        source_id=cand.source_id,
                        published_at=pub_iso,
                        title=cand.title,
                        lead=(lead_text or "")[:220],
                    )
                    if prio == 1:
                        p1_inputs.append(item_input)
                    else:
                        p2_inputs.append(item_input)

                ai_results: dict[int, ArticleClassificationResult] = {}
                if p1_inputs:
                    try:
                        ai_results.update(
                            self._classifier_chain.classify_batch(
                                p1_inputs,
                                now=current_time,
                                priority=1,
                            )
                        )
                    except Exception as exc:
                        clean_llm_err = sanitize_error_message(
                            f"{exc.__class__.__name__}: {exc}"
                        )
                        logger.warning(
                            "LLM Priority-1 batch classification failed open; using deterministic rules: %s",
                            clean_llm_err,
                        )
                if p2_inputs:
                    try:
                        ai_results.update(
                            self._classifier_chain.classify_batch(
                                p2_inputs,
                                now=current_time,
                                priority=2,
                            )
                        )
                    except Exception as exc:
                        clean_llm_err = sanitize_error_message(
                            f"{exc.__class__.__name__}: {exc}"
                        )
                        logger.warning(
                            "LLM Priority-2 batch classification failed open; using deterministic rules: %s",
                            clean_llm_err,
                        )

                # Pass 3: Apply AI overlay (or mark unverified Priority-1 fallback) and commit each record in its own isolated TX
                for rec_id, cand in candidates_by_id.items():
                    final_cand = cand
                    ai_res = ai_results.get(rec_id)
                    if ai_res is not None:
                        final_cand = apply_ai_classification(
                            cand,
                            ai_res,
                            max_article_age_hours=self._settings.max_article_age_hours,
                        )
                    else:
                        final_cand = mark_unverified_ai_fallback(cand)
                    try:
                        with session_scope(self._session_factory) as exec_session:
                            complete_source_record_processing(
                                exec_session,
                                record_id=rec_id,
                                candidate=final_cand,
                                now=current_time,
                            )
                            processed_count += 1
                    except Exception as exc:
                        self._schedule_retry_record(rec_id, exc, current_time, rng)
                        retry_count += 1

            duration_ms = max(0, int((time.perf_counter() - t_start) * 1000))
            completion_time = ensure_utc(now, field_name="now") if now else utc_now()
            assert completion_time is not None
            self._record_heartbeat(completion_time, status="healthy", error_code=None)

            return WorkerBatchResult(
                claimed_count=len(claimed_ids),
                processed_count=processed_count,
                failed_count=failed_count,
                retry_count=retry_count,
                duration_ms=duration_ms,
            )

        except Exception as unhandled_exc:
            completion_time = ensure_utc(now, field_name="now") if now else utc_now()
            assert completion_time is not None
            self._record_heartbeat(
                completion_time,
                status="error",
                error_code=HeartbeatErrorCode.WORKER_STALLED,
            )
            clean_unhandled = sanitize_error_message(
                f"{unhandled_exc.__class__.__name__}: {unhandled_exc}"
            )
            logger.error("Normalizer worker crashed unhandled: %s", clean_unhandled)
            raise

    def recover_stale_locks(self, *, now: datetime | None = None) -> int:
        """Release expired lease locks left behind by crashed worker processes."""
        with session_scope(self._session_factory) as session:
            return recover_stale_record_locks(session, now=now)

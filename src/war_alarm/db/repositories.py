"""Core transactional database operations shared across T02-T06 (T01).

Implements the data integrity and concurrency primitives required by the blueprint:
- Atomic raw record persistence + checkpoint advancement (Section 3.3, 4.4, 5.2)
- Persistent queue claiming with `FOR UPDATE SKIP LOCKED` and `locked_until` expiry recovery (Section 5.2)
- Same-transaction event assessment + idempotent alert outbox enqueueing (Section 5.2, 6.3)
- Short-transaction alert outbox claiming & delivery outcome recording (Section 5.2, 7.1)
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
import base64
import logging
import time
from typing import Any

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, joinedload, selectinload

logger = logging.getLogger(__name__)

from war_alarm.db.models import (
    AlertDelivery,
    AlertOutbox,
    CollectionRun,
    EventAssessment,
    Incident,
    IncidentSource,
    PipelineStageHeartbeat,
    Source,
    SourceRecord,
    SourceState,
)
from war_alarm.domain.enums import (
    AlertDeliveryResult,
    AlertOutboxStatus,
    AssessmentAction,
    IncidentStatus,
    LinkStatus,
    NormalizationStatus,
    RecordProcessingStatus,
    SeverityLevel,
    SourceHealthStatus,
    VerificationStatus,
)
from war_alarm.domain.keys import ensure_utc, utc_now
from war_alarm.domain.models import (
    AlertOutboxItemInput,
    AssessmentDecision,
    RawRecordCandidate,
)
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from war_alarm.pipeline.base import NormalizedIncidentCandidate
    from war_alarm.notifier.base import ClaimedOutboxContext


def _parse_iso_datetime(value: str | None) -> datetime | None:
    """Parse ISO 8601 string into a timezone-aware UTC datetime.

    Returns None if value is None, empty, or not a parseable ISO datetime string.
    """
    if not value or not value.strip():
        return None
    raw = value.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def should_advance_checkpoint(
    current_checkpoint: str | None,
    candidate_checkpoint: str | None,
) -> bool:
    """Determine whether candidate_checkpoint should replace current_checkpoint.

    Semantics and Contract:
    1. Empty candidate:
       - If candidate_checkpoint is None or whitespace, returns False. A missing candidate
         never advances an existing checkpoint.

    2. Initial setup:
       - If current_checkpoint is None or whitespace, returns True for any non-empty candidate.

    3. Time-based ISO 8601 checkpoints (both current and candidate are parseable ISO datetimes):
       - Chronological evaluation: returns True ONLY if candidate_dt > current_dt.
       - Strictly guarantees monotonic increase over time, preventing backward regression
         when processing late-arriving older items, duplicate feeds, or out-of-order batches.

    4. Type mismatch protection:
       - If current_checkpoint is a valid ISO datetime, but candidate_checkpoint is NOT:
         Returns False. An established time-based high-water mark cannot be degraded or
         overwritten by an unparseable opaque token.
       - If current_checkpoint is an opaque token, but candidate_checkpoint is an ISO datetime:
         Returns True (allows upgrading from an opaque token to a strict ISO timestamp).

    5. Opaque non-datetime tokens (neither current nor candidate is an ISO datetime):
       - NOTE: Opaque tokens (e.g. sequence numbers, hashes, or proprietary cursor IDs) lack
         intrinsic chronological semantics in this function. We do NOT claim monotonic increase
         for opaque tokens, and arbitrary string lexical comparisons (< or >) are strictly avoided.
       - Returns True if candidate_checkpoint.strip() != current_checkpoint.strip(),
         accepting the distinct token update without ordering guarantees.
    """
    if not candidate_checkpoint or not candidate_checkpoint.strip():
        return False
    if not current_checkpoint or not current_checkpoint.strip():
        return True

    clean_current = current_checkpoint.strip()
    clean_candidate = candidate_checkpoint.strip()

    current_dt = _parse_iso_datetime(clean_current)
    candidate_dt = _parse_iso_datetime(clean_candidate)

    # Both are ISO datetimes: strict chronological monotonic advancement
    if current_dt is not None and candidate_dt is not None:
        return candidate_dt > current_dt

    # Current is time-based, candidate is opaque: refuse downgrade to preserve time tracking
    if current_dt is not None and candidate_dt is None:
        return False

    # Current is opaque, candidate is time-based: accept transition to ISO time
    if current_dt is None and candidate_dt is not None:
        return True

    # Both are opaque: accept distinct token update without claiming monotonic ordering
    return clean_candidate != clean_current


def ensure_source_state(session: Session, source_id: str) -> SourceState:
    """Return existing `SourceState` for `source_id`, creating an initial row if absent."""
    state = session.get(SourceState, source_id)
    if state is None:
        now = utc_now()
        state = SourceState(
            source_id=source_id,
            consecutive_failures=0,
            consecutive_empty_count=0,
            health_status=SourceHealthStatus.HEALTHY,
            next_poll_at=now,
            updated_at=now,
        )
        session.add(state)
        session.flush()
    return state


def persist_records_and_advance_checkpoint(
    session: Session,
    *,
    source_id: str,
    records: Sequence[RawRecordCandidate],
    next_checkpoint: str | None = None,
    pagination_cursor: str | None = None,
    has_more: bool = False,
    etag: str | None = None,
    last_modified: str | None = None,
    attempted_at: datetime | None = None,
) -> int:
    """Persist a batch of raw records idempotently and update source checkpoint in one transaction.

    Blueprint rules enforced:
    1. Duplicate records (matching `(source_id, dedupe_key)` or `(source_id, external_id)`)
       are safely ignored via `ON CONFLICT DO NOTHING` without aborting the batch.
    2. Checkpoint is updated ONLY after raw records are flushed in the same transaction.
       If any database error occurs, the caller's transaction rolls back both the
       records and the checkpoint.
    3. When `has_more=True` (pagination in progress), `checkpoint` is NOT finalized;
       only `pagination_cursor` is updated (Blueprint Section 3.3).
    """
    now = ensure_utc(attempted_at, field_name="attempted_at") if attempted_at else utc_now()
    assert now is not None

    state = ensure_source_state(session, source_id)
    inserted_count = 0
    latest_published: datetime | None = state.last_seen_published_at

    if records:
        rows_to_insert: list[dict[str, object]] = []
        seen_keys_in_batch: set[str] = set()
        seen_ext_in_batch: set[str] = set()

        for candidate in records:
            if candidate.source_id != source_id:
                raise ValueError(
                    f"Record source_id ({candidate.source_id!r}) does not match batch source_id ({source_id!r})"
                )
            dedupe_key = candidate.resolved_dedupe_key()
            if dedupe_key in seen_keys_in_batch:
                continue
            if candidate.external_id and candidate.external_id in seen_ext_in_batch:
                continue

            seen_keys_in_batch.add(dedupe_key)
            if candidate.external_id:
                seen_ext_in_batch.add(candidate.external_id)

            if candidate.published_at is not None:
                if latest_published is None or candidate.published_at > latest_published:
                    latest_published = candidate.published_at

            rows_to_insert.append(
                {
                    "source_id": source_id,
                    "external_id": candidate.external_id,
                    "url": candidate.url,
                    "normalized_url": candidate.normalized_url,
                    "title": candidate.title,
                    "body_or_summary": candidate.body_or_summary,
                    "published_at": candidate.published_at,
                    "observed_at": candidate.observed_at,
                    "event_time": candidate.event_time,
                    "normalization_status": NormalizationStatus.PENDING,
                    "processing_status": RecordProcessingStatus.PENDING,
                    "dedupe_key": dedupe_key,
                    "raw_payload": candidate.raw_payload,
                }
            )

        if rows_to_insert:
            stmt = (
                pg_insert(SourceRecord)
                .values(rows_to_insert)
                .on_conflict_do_nothing()
                .returning(SourceRecord.id)
            )
            result = session.execute(stmt)
            inserted_count = len(result.scalars().all())

    state.last_attempt_at = now
    state.last_success_at = now
    state.consecutive_failures = 0
    state.last_error = None
    state.next_retry_at = None
    state.health_status = SourceHealthStatus.HEALTHY
    state.updated_at = now
    state.locked_until = None

    if records:
        state.consecutive_empty_count = 0
        state.last_non_empty_at = now
    else:
        state.consecutive_empty_count += 1

    if latest_published is not None:
        if state.last_seen_published_at is None or latest_published > state.last_seen_published_at:
            state.last_seen_published_at = latest_published

    if has_more:
        # Pagination incomplete: preserve finalized checkpoint, advance cursor only.
        state.pagination_cursor = pagination_cursor
    else:
        state.pagination_cursor = None
        if next_checkpoint is not None and should_advance_checkpoint(state.checkpoint, next_checkpoint):
            # Monotonic checkpoint advancement: strictly prevent backward regression
            state.checkpoint = next_checkpoint
        if etag is not None:
            state.etag = etag
        if last_modified is not None:
            state.last_modified = last_modified

    session.flush()
    return inserted_count


def record_collection_failure(
    session: Session,
    *,
    source_id: str,
    error_message: str,
    next_retry_at: datetime,
    health_status: SourceHealthStatus = SourceHealthStatus.DEGRADED,
    attempted_at: datetime | None = None,
) -> SourceState:
    """Record a failed collection attempt without advancing `checkpoint` (Blueprint Section 3.3 & 4.2)."""
    now = ensure_utc(attempted_at, field_name="attempted_at") if attempted_at else utc_now()
    retry_utc = ensure_utc(next_retry_at, field_name="next_retry_at")
    assert now is not None and retry_utc is not None

    state = ensure_source_state(session, source_id)
    state.last_attempt_at = now
    state.consecutive_failures += 1
    state.last_error = error_message
    state.next_retry_at = retry_utc
    state.next_poll_at = retry_utc
    state.locked_until = None
    state.health_status = health_status
    state.updated_at = now
    session.flush()
    return state


def claim_source_records_for_processing(
    session: Session,
    *,
    batch_size: int = 50,
    lock_duration_seconds: int = 120,
    now: datetime | None = None,
) -> list[SourceRecord]:
    """Claim pending or lock-expired `SourceRecord` items using `FOR UPDATE SKIP LOCKED` (Section 4.4 & 5.2).

    Pending records are eligible only if next_retry_at is NULL or next_retry_at <= current_time,
    preventing premature reclaiming of records in exponential backoff.
    """
    current_time = ensure_utc(now, field_name="now") if now else utc_now()
    assert current_time is not None
    lock_expiry = current_time + timedelta(seconds=lock_duration_seconds)

    pending_clause = and_(
        SourceRecord.processing_status == RecordProcessingStatus.PENDING,
        or_(
            SourceRecord.next_retry_at.is_(None),
            SourceRecord.next_retry_at <= current_time,
        ),
    )

    stmt = (
        select(SourceRecord)
        .where(
            or_(
                pending_clause,
                and_(
                    SourceRecord.processing_status == RecordProcessingStatus.PROCESSING,
                    SourceRecord.locked_until.is_not(None),
                    SourceRecord.locked_until <= current_time,
                ),
            )
        )
        .order_by(SourceRecord.observed_at.asc(), SourceRecord.id.asc())
        .limit(batch_size)
        .with_for_update(skip_locked=True)
    )

    records = list(session.scalars(stmt).all())
    for record in records:
        record.processing_status = RecordProcessingStatus.PROCESSING
        record.locked_until = lock_expiry
    session.flush()
    return records


def complete_source_record_processing(
    session: Session,
    *,
    record_id: int,
    candidate: NormalizedIncidentCandidate,
    now: datetime | None = None,
) -> SourceRecord:
    """Transition a source record to NORMALIZED and PROCESSED upon successful normalization (T04).

    - Sets normalization_status = NORMALIZED
    - Sets processing_status = PROCESSED
    - Releases lease lock (locked_until = None)
    - Persists normalized candidate DTO payload
    - Updates normalized_url and clears last_error
    """
    record = session.get(SourceRecord, record_id, with_for_update=True)
    if record is None:
        raise ValueError(f"SourceRecord {record_id} not found")

    record.normalization_status = NormalizationStatus.NORMALIZED
    record.processing_status = RecordProcessingStatus.PROCESSED
    record.locked_until = None
    record.normalized_payload = candidate.model_dump(mode="json")
    record.last_error = None

    if candidate.normalized_url:
        record.normalized_url = candidate.normalized_url

    session.flush()
    return record


def fail_source_record_processing(
    session: Session,
    *,
    record_id: int,
    error_message: str,
    now: datetime | None = None,
) -> SourceRecord:
    """Quarantine an irrecoverably malformed record as FAILED (T04).

    Prevents corrupted items from blocking queue throughput:
    - Sets normalization_status = FAILED
    - Sets processing_status = FAILED
    - Releases lease lock (locked_until = None)
    - Records error message in last_error
    """
    record = session.get(SourceRecord, record_id, with_for_update=True)
    if record is None:
        raise ValueError(f"SourceRecord {record_id} not found")

    record.normalization_status = NormalizationStatus.FAILED
    record.processing_status = RecordProcessingStatus.FAILED
    record.locked_until = None
    record.last_error = error_message

    session.flush()
    return record


def retry_source_record_processing(
    session: Session,
    *,
    record_id: int,
    error_message: str,
    next_retry_at: datetime,
    now: datetime | None = None,
) -> SourceRecord:
    """Schedule a retry for a transient failure with exponential backoff delay (T04).

    - Re-queues processing_status = PENDING
    - Releases active lease lock (locked_until = None)
    - Sets next_retry_at to prevent immediate premature reclaiming
    - Increments attempt_count and records last_error
    """
    record = session.get(SourceRecord, record_id, with_for_update=True)
    if record is None:
        raise ValueError(f"SourceRecord {record_id} not found")

    record.processing_status = RecordProcessingStatus.PENDING
    record.locked_until = None
    record.attempt_count = (record.attempt_count or 0) + 1
    record.next_retry_at = ensure_utc(next_retry_at, field_name="next_retry_at")
    record.last_error = error_message

    session.flush()
    return record


def recover_stale_record_locks(
    session: Session,
    *,
    now: datetime | None = None,
) -> int:
    """Release expired lease locks on source_records left behind by crashed workers (T04).

    Finds records with processing_status = PROCESSING and locked_until <= now,
    and returns them to PENDING with locked_until = None.
    """
    current_time = ensure_utc(now, field_name="now") if now else utc_now()
    assert current_time is not None

    stmt = (
        select(SourceRecord)
        .where(
            SourceRecord.processing_status == RecordProcessingStatus.PROCESSING,
            SourceRecord.locked_until.is_not(None),
            SourceRecord.locked_until <= current_time,
        )
        .with_for_update()
    )

    stale_records = list(session.scalars(stmt).all())
    for record in stale_records:
        record.processing_status = RecordProcessingStatus.PENDING
        record.locked_until = None

    session.flush()
    return len(stale_records)


def record_assessment_and_enqueue_alerts(
    session: Session,
    *,
    decision: AssessmentDecision,
    alert_inputs: Sequence[AlertOutboxItemInput] = (),
    now: datetime | None = None,
) -> tuple[EventAssessment, list[AlertOutbox]]:
    """Persist an `EventAssessment` and enqueue `AlertOutbox` jobs in the SAME transaction (Section 5.2 & 6.3).

    If an `AlertOutbox` row with the same `idempotency_key` already exists, duplicate
    alert creation is suppressed without failing the assessment transaction.
    """
    incident = session.get(Incident, decision.incident_id)
    if incident is None:
        raise ValueError(f"Incident {decision.incident_id} does not exist")

    assessment = EventAssessment(
        incident_id=decision.incident_id,
        rule_id=decision.rule_id,
        rule_version=decision.rule_version,
        action=decision.action,
        decision_reason=decision.decision_reason,
        matched_conditions=decision.matched_conditions,
        verification_status=decision.verification_status,
        severity=decision.severity,
        assessed_at=decision.assessed_at,
    )
    session.add(assessment)

    incident.severity = decision.severity
    incident.verification_status = decision.verification_status
    incident.updated_at = decision.assessed_at
    session.flush()

    resolved_now = now() if callable(now) else now
    enqueued_at = ensure_utc(resolved_now) or decision.assessed_at or utc_now()
    created_alerts: list[AlertOutbox] = []
    for item in alert_inputs:
        if item.incident_id != decision.incident_id:
            raise ValueError(
                f"Alert incident_id ({item.incident_id}) must match assessment incident_id ({decision.incident_id})"
            )
        idem_key = item.resolved_idempotency_key()
        stmt = (
            pg_insert(AlertOutbox)
            .values(
                incident_id=item.incident_id,
                assessment_id=assessment.id,
                channel=item.channel,
                idempotency_key=idem_key,
                status=AlertOutboxStatus.PENDING,
                claim_generation=0,
                attempt_count=0,
                next_attempt_at=enqueued_at,
                locked_until=None,
                payload=item.payload,
                created_at=enqueued_at,
                updated_at=enqueued_at,
            )
            .on_conflict_do_nothing(index_elements=[AlertOutbox.idempotency_key])
            .returning(AlertOutbox.id)
        )
        inserted_id = session.execute(stmt).scalar_one_or_none()
        if inserted_id is not None:
            outbox_row = session.get(AlertOutbox, inserted_id)
            if outbox_row is not None:
                created_alerts.append(outbox_row)

    session.flush()
    return assessment, created_alerts


def claim_alert_outbox_batch(
    session: Session,
    *,
    batch_size: int = 10,
    lock_duration_seconds: int = 120,
    max_attempts: int | None = None,
    now: datetime | None = None,
) -> list[AlertOutbox]:
    """Claim ready or lock-expired `AlertOutbox` jobs using `FOR UPDATE SKIP LOCKED` (Section 5.2 & 7.1).

    Contract (T01 & T06):
    - Designed to be called inside a short transaction that commits immediately
      BEFORE any external notification HTTP request is made.
    - Atomically increments monotonic `claim_generation` fencing token (+1).
    - Preserves `attempt_count` on claim; attempts are consumed on delivery completion or crash recovery.
    - When `max_attempts` is provided, excludes rows with `attempt_count >= max_attempts`.
    """
    current_time = ensure_utc(now, field_name="now") if now else utc_now()
    assert current_time is not None
    lock_expiry = current_time + timedelta(seconds=lock_duration_seconds)

    ready_or_expired = or_(
        and_(
            AlertOutbox.status.in_(
                [AlertOutboxStatus.PENDING, AlertOutboxStatus.RETRY_WAIT]
            ),
            AlertOutbox.next_attempt_at <= current_time,
        ),
        and_(
            AlertOutbox.status == AlertOutboxStatus.PROCESSING,
            AlertOutbox.locked_until.is_not(None),
            AlertOutbox.locked_until <= current_time,
        ),
    )

    where_clause = (
        and_(AlertOutbox.attempt_count < max_attempts, ready_or_expired)
        if max_attempts is not None
        else ready_or_expired
    )

    stmt = (
        select(AlertOutbox)
        .where(where_clause)
        .order_by(AlertOutbox.next_attempt_at.asc(), AlertOutbox.id.asc())
        .limit(batch_size)
        .with_for_update(skip_locked=True)
    )

    jobs = list(session.scalars(stmt).all())
    for job in jobs:
        job.claim_generation = (job.claim_generation or 0) + 1
        job.status = AlertOutboxStatus.PROCESSING
        job.locked_until = lock_expiry
        job.updated_at = current_time
    session.flush()
    return jobs


def complete_alert_delivery(
    session: Session,
    *,
    outbox_id: int,
    result: AlertDeliveryResult,
    max_attempts: int = 5,
    next_retry_at: datetime | None = None,
    external_message_id: str | None = None,
    http_status: int | None = None,
    duration_ms: int | None = None,
    error_message: str | None = None,
    attempted_at: datetime | None = None,
) -> AlertOutbox:
    """Record the outcome of an alert delivery attempt in a short post-HTTP transaction (Section 7.1)."""
    now = ensure_utc(attempted_at, field_name="attempted_at") if attempted_at else utc_now()
    assert now is not None

    outbox = session.get(AlertOutbox, outbox_id, with_for_update=True)
    if outbox is None:
        raise ValueError(f"AlertOutbox {outbox_id} not found")

    outbox.attempt_count += 1
    outbox.locked_until = None
    outbox.updated_at = now

    delivery = AlertDelivery(
        outbox_id=outbox.id,
        channel=outbox.channel,
        attempted_at=now,
        result=result,
        external_message_id=external_message_id,
        http_status=http_status,
        duration_ms=duration_ms,
        error_message=error_message,
    )
    session.add(delivery)

    if result == AlertDeliveryResult.SUCCESS:
        outbox.status = AlertOutboxStatus.SENT
        outbox.sent_at = now
        outbox.last_error = None
    elif (
        result == AlertDeliveryResult.PERMANENT_FAILURE
        or outbox.attempt_count >= max_attempts
    ):
        outbox.status = AlertOutboxStatus.DEAD_LETTER
        outbox.last_error = error_message
    else:
        outbox.status = AlertOutboxStatus.RETRY_WAIT
        outbox.last_error = error_message
        if next_retry_at is not None:
            retry_utc = ensure_utc(next_retry_at, field_name="next_retry_at")
            assert retry_utc is not None
            outbox.next_attempt_at = retry_utc
        else:
            outbox.next_attempt_at = now + timedelta(seconds=30)

    session.flush()
    return outbox


def verify_outbox_lease_before_send(
    session: Session,
    *,
    outbox_id: int,
    expected_generation: int,
    expected_locked_until: datetime,
    now: datetime | None = None,
) -> tuple[bool, AlertDelivery | None]:
    """Pre-HTTP fencing guard and prior-success short-circuit check (T06).

    Must be called inside a short transaction that commits and closes BEFORE making
    any external HTTP request.

    Returns:
        `(False, None)`: Fencing token overtaken, row missing, or lease already expired.
        `(True, prior_delivery)`: Prior wire attempt already succeeded (`AlertDelivery.result == SUCCESS`);
            `AlertOutbox` is finalized to `SENT` immediately so caller must skip external re-send.
        `(True, None)`: Lease is valid and no prior success exists; caller may proceed to external HTTP send.
    """
    current_time = ensure_utc(now, field_name="now") if now else utc_now()
    expected_until_utc = ensure_utc(expected_locked_until, field_name="expected_locked_until")
    assert current_time is not None and expected_until_utc is not None

    outbox = session.get(AlertOutbox, outbox_id, with_for_update=True)
    if outbox is None:
        return False, None

    actual_until_utc = ensure_utc(outbox.locked_until, field_name="outbox.locked_until")
    if (
        outbox.claim_generation != expected_generation
        or outbox.status != AlertOutboxStatus.PROCESSING
        or actual_until_utc is None
        or actual_until_utc != expected_until_utc
        or actual_until_utc <= current_time
    ):
        return False, None

    prior_success = session.scalars(
        select(AlertDelivery)
        .where(
            and_(
                AlertDelivery.outbox_id == outbox_id,
                AlertDelivery.result == AlertDeliveryResult.SUCCESS,
            )
        )
        .order_by(AlertDelivery.attempted_at.desc(), AlertDelivery.id.desc())
        .limit(1)
    ).first()

    if prior_success is not None:
        outbox.status = AlertOutboxStatus.SENT
        outbox.sent_at = prior_success.attempted_at
        outbox.locked_until = None
        outbox.last_error = None
        outbox.updated_at = current_time
        session.flush()
        return True, prior_success

    return True, None


def complete_alert_delivery_cas(
    session: Session,
    *,
    outbox_id: int,
    expected_generation: int,
    expected_locked_until: datetime,
    result: AlertDeliveryResult,
    max_attempts: int = 5,
    next_retry_at: datetime | None = None,
    external_message_id: str | None = None,
    http_status: int | None = None,
    duration_ms: int | None = None,
    error_message: str | None = None,
    attempted_at: datetime | None = None,
) -> tuple[bool, AlertOutbox | None, AlertDelivery | None]:
    """Atomically persist `AlertDelivery` and transition `AlertOutbox` via 4-way fencing CAS (T06).

    If the worker's fencing token (`claim_generation`) or lease (`locked_until > now`) was lost
    during the external HTTP call:
    - `AlertOutbox` is strictly left untouched (`cas_applied = False`), preventing split-brain overwrites.
    - An immutable forensic `AlertDelivery` row is still appended (tagged `[STALE_LEASE_WIRE_ATTEMPT ...]`)
      so external message IDs and wire outcomes are never lost and downstream workers can short-circuit.
    """
    now = ensure_utc(attempted_at, field_name="attempted_at") if attempted_at else utc_now()
    expected_until_utc = ensure_utc(expected_locked_until, field_name="expected_locked_until")
    assert now is not None and expected_until_utc is not None

    outbox = session.get(AlertOutbox, outbox_id, with_for_update=True)
    if outbox is None:
        return False, None, None

    actual_until_utc = ensure_utc(outbox.locked_until, field_name="outbox.locked_until")
    is_fencing_valid = (
        outbox.claim_generation == expected_generation
        and outbox.status == AlertOutboxStatus.PROCESSING
        and actual_until_utc is not None
        and actual_until_utc == expected_until_utc
        and actual_until_utc > now
    )

    if not is_fencing_valid:
        stale_tag = (
            f"[STALE_LEASE_WIRE_ATTEMPT expected_gen={expected_generation} "
            f"actual_gen={outbox.claim_generation} status={outbox.status.value}]"
        )
        forensic_error = f"{stale_tag} {error_message}".strip() if error_message else stale_tag
        delivery = AlertDelivery(
            outbox_id=outbox.id,
            channel=outbox.channel,
            attempted_at=now,
            result=result,
            external_message_id=external_message_id,
            http_status=http_status,
            duration_ms=duration_ms,
            error_message=forensic_error,
        )
        session.add(delivery)
        session.flush()
        return False, outbox, delivery

    outbox.attempt_count = (outbox.attempt_count or 0) + 1
    outbox.locked_until = None
    outbox.updated_at = now

    delivery = AlertDelivery(
        outbox_id=outbox.id,
        channel=outbox.channel,
        attempted_at=now,
        result=result,
        external_message_id=external_message_id,
        http_status=http_status,
        duration_ms=duration_ms,
        error_message=error_message,
    )
    session.add(delivery)

    if result == AlertDeliveryResult.SUCCESS:
        outbox.status = AlertOutboxStatus.SENT
        outbox.sent_at = now
        outbox.last_error = None
    elif result == AlertDeliveryResult.PERMANENT_FAILURE:
        outbox.status = AlertOutboxStatus.DEAD_LETTER
        outbox.last_error = error_message
    elif outbox.attempt_count >= max_attempts:
        outbox.status = AlertOutboxStatus.DEAD_LETTER
        if error_message and not error_message.startswith("[MAX_ATTEMPTS_EXCEEDED]"):
            outbox.last_error = f"[MAX_ATTEMPTS_EXCEEDED] {error_message}"
        else:
            outbox.last_error = error_message or "[MAX_ATTEMPTS_EXCEEDED]"
    else:
        outbox.status = AlertOutboxStatus.RETRY_WAIT
        outbox.last_error = error_message
        if next_retry_at is not None:
            retry_utc = ensure_utc(next_retry_at, field_name="next_retry_at")
            assert retry_utc is not None
            outbox.next_attempt_at = retry_utc
        else:
            outbox.next_attempt_at = now + timedelta(seconds=30)

    session.flush()
    return True, outbox, delivery


def recover_stale_outbox_locks(
    session: Session,
    *,
    max_attempts: int = 5,
    now: datetime | None = None,
) -> int:
    """Recover expired `AlertOutbox` processing leases via 2-step CAS without blind overwrites (T06).

    - If a prior `AlertDelivery(result=SUCCESS)` already exists for the row, finalizes `status = SENT`.
    - Otherwise accounts for the crashed attempt (`attempt_count += 1`), transitioning to `DEAD_LETTER`
      when `attempt_count >= max_attempts`, or `RETRY_WAIT` (`next_attempt_at = now`) otherwise.
    """
    current_time = ensure_utc(now, field_name="now") if now else utc_now()
    assert current_time is not None

    stmt = (
        select(
            AlertOutbox.id,
            AlertOutbox.claim_generation,
            AlertOutbox.locked_until,
            AlertOutbox.attempt_count,
        )
        .where(
            and_(
                AlertOutbox.status == AlertOutboxStatus.PROCESSING,
                AlertOutbox.locked_until.is_not(None),
                AlertOutbox.locked_until <= current_time,
            )
        )
    )
    stale_candidates = list(session.execute(stmt).all())
    if not stale_candidates:
        return 0

    recovered_count = 0
    for outbox_id, target_gen, target_until, current_attempts in stale_candidates:
        row = session.scalar(
            select(AlertOutbox)
            .where(AlertOutbox.id == outbox_id)
            .with_for_update(skip_locked=True)
        )
        if row is None:
            continue

        row_until_utc = ensure_utc(row.locked_until, field_name="row.locked_until")
        target_until_utc = ensure_utc(target_until, field_name="target_until")
        if (
            row.status != AlertOutboxStatus.PROCESSING
            or row.claim_generation != target_gen
            or row_until_utc is None
            or row_until_utc != target_until_utc
            or row_until_utc > current_time
        ):
            continue

        prior_success = session.scalars(
            select(AlertDelivery)
            .where(
                and_(
                    AlertDelivery.outbox_id == row.id,
                    AlertDelivery.result == AlertDeliveryResult.SUCCESS,
                )
            )
            .order_by(AlertDelivery.attempted_at.desc(), AlertDelivery.id.desc())
            .limit(1)
        ).first()

        row.locked_until = None
        row.updated_at = current_time

        if prior_success is not None:
            row.status = AlertOutboxStatus.SENT
            row.sent_at = prior_success.attempted_at
            row.last_error = None
        else:
            new_attempts = (current_attempts or 0) + 1
            row.attempt_count = new_attempts
            if new_attempts >= max_attempts:
                row.status = AlertOutboxStatus.DEAD_LETTER
                row.last_error = "[STALE_LOCK_RECOVERED_MAX_ATTEMPTS_EXCEEDED]"
            else:
                row.status = AlertOutboxStatus.RETRY_WAIT
                row.next_attempt_at = current_time
                row.last_error = "[STALE_LOCK_RECOVERED]"

        recovered_count += 1

    session.flush()
    return recovered_count


def requeue_dead_letter_alert(
    session: Session,
    *,
    outbox_id: int,
    now: datetime | None = None,
) -> AlertOutbox:
    """Manually re-queue a quarantined `DEAD_LETTER` alert job for replay (Blueprint Section 7.1 & T06).

    Resets `status = PENDING` and `attempt_count = 0` while strictly preserving monotonic
    `claim_generation` and all historical `AlertDelivery` audit records.
    """
    current_time = ensure_utc(now, field_name="now") if now else utc_now()
    assert current_time is not None

    outbox = session.get(AlertOutbox, outbox_id, with_for_update=True)
    if outbox is None:
        raise ValueError(f"AlertOutbox {outbox_id} not found")
    if outbox.status != AlertOutboxStatus.DEAD_LETTER:
        raise ValueError(
            f"AlertOutbox {outbox_id} must be in 'dead_letter' status to requeue, got {outbox.status.value!r}"
        )

    outbox.status = AlertOutboxStatus.PENDING
    outbox.attempt_count = 0
    outbox.locked_until = None
    outbox.next_attempt_at = current_time
    outbox.updated_at = current_time
    session.flush()
    return outbox


def requeue_unprocessed_outbox_item_cas(
    session: Session,
    *,
    outbox_id: int,
    expected_generation: int,
    expected_locked_until: datetime,
    reason: str = "INSUFFICIENT_LEASE_BUDGET",
    now: datetime | None = None,
) -> bool:
    """Safely return an unattempted AlertOutbox job to PENDING via strict fencing CAS (T06).

    Called when a claimed outbox job cannot be safely transmitted before its lease
    expires or because the remaining lease duration is insufficient for HTTP delivery.
    Because the worker knows external HTTP delivery was never initiated, returning the
    job to PENDING preserves `attempt_count` without penalty.

    Fencing CAS preconditions (checked with row lock):
    - row.id == outbox_id
    - row.claim_generation == expected_generation (fails if overtaken by a new claim)
    - row.status == AlertOutboxStatus.PROCESSING (fails if already recovered by stale sweeper or completed)
    - row.locked_until == expected_locked_until (fails if lease was already re-assigned)

    State transition on CAS success (first-to-win):
    - row.status = AlertOutboxStatus.PENDING
    - row.locked_until = None
    - row.next_attempt_at = current_time (immediately eligible for next claim)
    - row.attempt_count is strictly preserved (NOT incremented!)
    - row.updated_at = current_time
    - row.last_error = f"[REQUEUED] {reason}"

    Returns:
        True if CAS succeeded and row was safely re-queued.
        False if fencing check failed (generation changed, status changed, lease re-assigned, or missing row).
    """
    current_time = ensure_utc(now, field_name="now") if now else utc_now()
    expected_until_utc = ensure_utc(expected_locked_until, field_name="expected_locked_until")
    assert current_time is not None and expected_until_utc is not None

    row = session.get(AlertOutbox, outbox_id, with_for_update=True)
    if row is None:
        return False

    row_until_utc = ensure_utc(row.locked_until, field_name="row.locked_until")
    if (
        row.claim_generation != expected_generation
        or row.status != AlertOutboxStatus.PROCESSING
        or row_until_utc is None
        or row_until_utc != expected_until_utc
    ):
        return False

    row.status = AlertOutboxStatus.PENDING
    row.locked_until = None
    row.next_attempt_at = current_time
    # row.attempt_count is strictly preserved (NOT incremented)
    row.updated_at = current_time
    row.last_error = f"[REQUEUED] {reason}"
    session.flush()
    return True


def requeue_unprocessed_outbox_batch_cas(
    session: Session,
    *,
    contexts: Sequence[ClaimedOutboxContext],
    reason: str = "INSUFFICIENT_LEASE_BUDGET",
    now: datetime | None = None,
) -> int:
    """Requeue multiple unattempted AlertOutbox items in a single CAS transaction (T06).

    Returns the count of successfully re-queued items.
    """
    requeued_count = 0
    for ctx in contexts:
        if requeue_unprocessed_outbox_item_cas(
            session,
            outbox_id=ctx.outbox_id,
            expected_generation=ctx.claim_generation,
            expected_locked_until=ctx.locked_until,
            reason=reason,
            now=now,
        ):
            requeued_count += 1
    return requeued_count


# =============================================================================
# T05: Incident Linking, 2-Phase Queue, and CAS Stale-Lock Primitives
# =============================================================================


def claim_source_records_for_linking(
    session: Session,
    *,
    batch_size: int = 50,
    lock_duration_seconds: int = 120,
    max_attempts: int = 5,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Phase 1: Claim normalized records for incident linking with monotonic generation increments (T05).

    Contract:
    - Atomically increments claim_generation in DB (never decremented or reused).
    - link_attempt_count is NOT incremented upon claim; it is preserved and only consumed on failure.
    - Uses FOR UPDATE SKIP LOCKED to prevent multi-worker contention.
    - Excludes records with link_attempt_count >= max_attempts.
    """
    current_time = ensure_utc(now, field_name="now") if now else utc_now()
    assert current_time is not None
    lock_expiry = current_time + timedelta(seconds=lock_duration_seconds)

    # 1. Select eligible record IDs with FOR UPDATE SKIP LOCKED
    pending_clause = and_(
        SourceRecord.link_status == LinkStatus.PENDING,
        or_(
            SourceRecord.link_next_retry_at.is_(None),
            SourceRecord.link_next_retry_at <= current_time,
        ),
    )
    expired_clause = and_(
        SourceRecord.link_status == LinkStatus.LINKING,
        SourceRecord.link_locked_until.is_not(None),
        SourceRecord.link_locked_until <= current_time,
    )

    stmt = (
        select(SourceRecord.id)
        .where(
            and_(
                SourceRecord.normalization_status == NormalizationStatus.NORMALIZED,
                SourceRecord.processing_status == RecordProcessingStatus.PROCESSED,
                SourceRecord.normalized_payload.is_not(None),
                SourceRecord.link_attempt_count < max_attempts,
                or_(pending_clause, expired_clause),
            )
        )
        .order_by(SourceRecord.observed_at.asc(), SourceRecord.id.asc())
        .limit(batch_size)
        .with_for_update(skip_locked=True)
    )

    record_ids = list(session.scalars(stmt).all())
    if not record_ids:
        return []

    # 2. Update claim status and increment claim_generation
    claimed_contexts: list[dict[str, Any]] = []
    for rec_id in record_ids:
        rec = session.get(SourceRecord, rec_id)
        if rec is not None:
            rec.claim_generation = (rec.claim_generation or 0) + 1
            rec.link_status = LinkStatus.LINKING
            rec.link_locked_until = lock_expiry
            claimed_contexts.append(
                {
                    "record_id": rec.id,
                    "claim_generation": rec.claim_generation,
                    "link_locked_until": rec.link_locked_until,
                    "link_attempt_count": rec.link_attempt_count or 0,
                    "normalized_payload": rec.normalized_payload,
                }
            )

    session.flush()
    return claimed_contexts


def verify_record_lease_and_lock(
    session: Session,
    *,
    record_id: int,
    expected_generation: int,
    expected_locked_until: datetime,
    now: datetime | None = None,
) -> bool:
    """Phase 2 verification: Verify that worker's lease is still valid and lock row (T05).

    Returns True if lease and generation match exactly; False if lease expired or overtaken.
    """
    current_time = ensure_utc(now, field_name="now") if now else utc_now()
    assert current_time is not None

    stmt = (
        select(SourceRecord)
        .where(SourceRecord.id == record_id)
        .with_for_update()
    )
    record = session.scalar(stmt)
    if record is None:
        return False

    if record.claim_generation != expected_generation:
        return False
    if record.link_status != LinkStatus.LINKING:
        return False
    if record.link_locked_until is None or record.link_locked_until <= current_time:
        return False
    if record.link_locked_until != expected_locked_until:
        return False

    return True


def complete_record_linking_cas(
    session: Session,
    *,
    record_id: int,
    expected_generation: int,
    expected_locked_until: datetime,
    now: datetime | None = None,
) -> bool:
    """Transition record to LINKED via atomic CAS (T05).

    Requires claim_generation, link_status, and link_locked_until to match exactly,
    AND verifies that the worker's lease has not expired (link_locked_until > current_time).
    """
    current_time = ensure_utc(now, field_name="now") if now else utc_now()
    assert current_time is not None

    record = session.get(SourceRecord, record_id, with_for_update=True)
    if record is None:
        return False
    if (
        record.claim_generation != expected_generation
        or record.link_status != LinkStatus.LINKING
        or record.link_locked_until != expected_locked_until
        or record.link_locked_until <= current_time
    ):
        return False

    record.link_status = LinkStatus.LINKED
    record.link_locked_until = None
    record.link_next_retry_at = None
    record.link_last_error = None
    session.flush()
    return True


def fail_record_linking_cas(
    session: Session,
    *,
    record_id: int,
    expected_generation: int,
    expected_locked_until: datetime,
    error_message: str,
    now: datetime | None = None,
) -> bool:
    """Transition record to FAILED via atomic CAS (T05). Consumes 1 attempt.

    Fails if generation/locked_until differs or if worker lease has expired (locked_until <= now).
    """
    current_time = ensure_utc(now, field_name="now") if now else utc_now()
    assert current_time is not None

    record = session.get(SourceRecord, record_id, with_for_update=True)
    if record is None:
        return False
    if (
        record.claim_generation != expected_generation
        or record.link_status != LinkStatus.LINKING
        or record.link_locked_until != expected_locked_until
        or record.link_locked_until <= current_time
    ):
        return False

    record.link_status = LinkStatus.FAILED
    record.link_attempt_count = (record.link_attempt_count or 0) + 1
    record.link_locked_until = None
    record.link_next_retry_at = None
    record.link_last_error = error_message
    session.flush()
    return True


def retry_record_linking_cas(
    session: Session,
    *,
    record_id: int,
    expected_generation: int,
    expected_locked_until: datetime,
    error_message: str,
    next_retry_at: datetime,
    now: datetime | None = None,
) -> bool:
    """Reschedule record with backoff delay via atomic CAS (T05). Consumes 1 attempt.

    Fails if generation/locked_until differs or if worker lease has expired (locked_until <= now).
    """
    current_time = ensure_utc(now, field_name="now") if now else utc_now()
    assert current_time is not None

    record = session.get(SourceRecord, record_id, with_for_update=True)
    if record is None:
        return False
    if (
        record.claim_generation != expected_generation
        or record.link_status != LinkStatus.LINKING
        or record.link_locked_until != expected_locked_until
        or record.link_locked_until <= current_time
    ):
        return False

    record.link_status = LinkStatus.PENDING
    record.link_attempt_count = (record.link_attempt_count or 0) + 1
    record.link_locked_until = None
    record.link_next_retry_at = ensure_utc(next_retry_at, field_name="next_retry_at")
    record.link_last_error = error_message
    session.flush()
    return True


def block_record_linking_config_error_cas(
    session: Session,
    *,
    record_id: int,
    expected_generation: int,
    expected_locked_until: datetime,
    error_message: str,
    next_retry_at: datetime,
    now: datetime | None = None,
) -> bool:
    """Put record on hold due to unconfigured alert channels without consuming attempt count (T05).

    Fails if generation/locked_until differs or if worker lease has expired (locked_until <= now).
    """
    current_time = ensure_utc(now, field_name="now") if now else utc_now()
    assert current_time is not None

    record = session.get(SourceRecord, record_id, with_for_update=True)
    if record is None:
        return False
    if (
        record.claim_generation != expected_generation
        or record.link_status != LinkStatus.LINKING
        or record.link_locked_until != expected_locked_until
        or record.link_locked_until <= current_time
    ):
        return False

    record.link_status = LinkStatus.PENDING
    # link_attempt_count is strictly preserved (NOT incremented)
    record.link_locked_until = None
    record.link_next_retry_at = ensure_utc(next_retry_at, field_name="next_retry_at")
    record.link_last_error = f"[CONFIG_ERROR] {error_message}"
    session.flush()
    return True


def recover_stale_linking_locks(
    session: Session,
    *,
    max_attempts: int = 5,
    now: datetime | None = None,
) -> int:
    """Recover expired linking lease locks via 2-step CAS without blind overwrites (T05).

    If worker crashed leaving lease behind, increments link_attempt_count by 1.
    If attempt count reaches max_attempts, quarantines record as FAILED.
    """
    current_time = ensure_utc(now, field_name="now") if now else utc_now()
    assert current_time is not None

    stmt = (
        select(
            SourceRecord.id,
            SourceRecord.claim_generation,
            SourceRecord.link_locked_until,
            SourceRecord.link_attempt_count,
        )
        .where(
            and_(
                SourceRecord.link_status == LinkStatus.LINKING,
                SourceRecord.link_locked_until.is_not(None),
                SourceRecord.link_locked_until <= current_time,
            )
        )
    )
    stale_candidates = list(session.execute(stmt).all())
    if not stale_candidates:
        return 0

    recovered_count = 0
    for rec_id, target_gen, target_until, current_attempts in stale_candidates:
        rec = session.get(SourceRecord, rec_id, with_for_update=True)
        if rec is None:
            continue
        # CAS matching check
        if (
            rec.claim_generation == target_gen
            and rec.link_status == LinkStatus.LINKING
            and rec.link_locked_until == target_until
        ):
            new_attempts = (current_attempts or 0) + 1
            rec.link_attempt_count = new_attempts
            rec.link_locked_until = None
            rec.link_next_retry_at = None
            if new_attempts >= max_attempts:
                rec.link_status = LinkStatus.FAILED
                rec.link_last_error = "[STALE_LOCK_RECOVERED_MAX_ATTEMPTS_EXCEEDED]"
            else:
                rec.link_status = LinkStatus.PENDING
                rec.link_last_error = "[STALE_LOCK_RECOVERED]"
            recovered_count += 1

    session.flush()
    return recovered_count


def fetch_open_incidents_in_window(
    session: Session,
    *,
    observed_at: datetime,
    event_time: datetime | None = None,
    window_hours: int = 2,
) -> list[Incident]:
    """Retrieve active crisis incidents overlapping the candidate time window (T05).

    Compares like with like:
    - Candidate observed_at is checked against Incident observation bounds (first_observed_at / last_observed_at).
    - If candidate event_time is present, Incident event_time is also matched within window_hours.
    """
    window_delta = timedelta(hours=window_hours)
    obs_clause = and_(
        Incident.first_observed_at <= observed_at + window_delta,
        Incident.last_observed_at >= observed_at - window_delta,
    )

    if event_time is not None:
        # Strict matching aligned with IncidentLinker:
        # If candidate has event_time, incidents with event_time must match on event_time window.
        # Incidents without event_time fall back to observed_at window matching.
        time_condition = or_(
            and_(
                Incident.event_time.is_not(None),
                Incident.event_time >= event_time - window_delta,
                Incident.event_time <= event_time + window_delta,
            ),
            and_(
                Incident.event_time.is_(None),
                obs_clause,
            ),
        )
    else:
        time_condition = obs_clause

    stmt = (
        select(Incident)
        .where(
            and_(
                Incident.status == IncidentStatus.ACTIVE,
                time_condition,
            )
        )
        .order_by(Incident.last_observed_at.desc(), Incident.id.asc())
    )
    return list(session.scalars(stmt).all())


def _should_update_representative_info(
    candidate: NormalizedIncidentCandidate,
    incident: Incident,
) -> bool:
    """Determine deterministically whether candidate should update incident's representative title and summary.

    - Prefers comprehensive follow-up reports (`(종합2보)` > `(종합)` > `(상보)`) over breaking 1-line reports,
      and prefers `report_kind == "event"` over `reaction`/`analysis` reports (B'-3, B'-5).
    - Within the same priority tier:
      - If candidate.observed_at > incident.last_observed_at: strictly newer observation wins.
      - If candidate.observed_at < incident.last_observed_at: older/delayed observation is discarded.
      - If candidate.observed_at == incident.last_observed_at: deterministic tie-breaker using
        (len(title), title, len(summary), summary) total ordering so that processing order
        (A then B vs B then A) yields identical representative title and summary even when titles match.
    """
    from war_alarm.pipeline.clustering import representative_title_priority

    cand_prio = representative_title_priority(candidate.title, getattr(candidate, "report_kind", "event"))
    inc_prio = representative_title_priority(
        incident.representative_title,
        getattr(incident, "report_kind", "event"),
    )
    if cand_prio > inc_prio:
        return True
    if cand_prio < inc_prio:
        return False

    if candidate.observed_at > incident.last_observed_at:
        return True
    if candidate.observed_at < incident.last_observed_at:
        return False

    # Tie-breaker on equal observed_at: commutative total order on title AND summary
    cand_title = candidate.title or ""
    inc_title = incident.representative_title or ""
    cand_summary = candidate.summary or ""
    inc_summary = incident.summary or ""

    cand_key = (
        len(cand_title),
        cand_title,
        len(cand_summary),
        cand_summary,
    )
    inc_key = (
        len(inc_title),
        inc_title,
        len(inc_summary),
        inc_summary,
    )
    return cand_key > inc_key


def create_incident_with_link(
    session: Session,
    *,
    candidate: NormalizedIncidentCandidate,
    link_reason: str,
    source_record_id: int | None = None,
    now: datetime | None = None,
) -> tuple[Incident, IncidentSource]:
    """Create a new ACTIVE Incident and atomically link candidate SourceRecord (T05).

    Observation times (first_observed_at, last_observed_at) are strictly set to
    candidate.observed_at, preserving system observation history. Event time is tracked separately.
    """
    current_time = ensure_utc(now, field_name="now") if now else utc_now()
    assert current_time is not None

    target_record_id = source_record_id if source_record_id is not None else candidate.record_id

    incident = Incident(
        representative_title=candidate.title,
        summary=candidate.summary,
        incident_type=candidate.incident_type,
        region=candidate.primary_region,
        report_kind=getattr(candidate, "report_kind", "event"),
        map_eligible=candidate.map_eligible,
        map_exclusion_reason=candidate.map_exclusion_reason,
        first_observed_at=candidate.observed_at,
        last_observed_at=candidate.observed_at,
        event_time=candidate.event_time,
        status=IncidentStatus.ACTIVE,
        created_at=current_time,
        updated_at=current_time,
    )
    session.add(incident)
    session.flush()

    link = IncidentSource(
        incident_id=incident.id,
        source_record_id=target_record_id,
        link_reason=link_reason,
        linked_at=current_time,
    )
    session.add(link)
    incident.source_links.append(link)
    session.flush()

    return incident, link


def link_record_to_incident(
    session: Session,
    *,
    incident_id: int,
    candidate: NormalizedIncidentCandidate,
    link_reason: str,
    source_record_id: int | None = None,
    now: datetime | None = None,
) -> tuple[Incident, IncidentSource]:
    """Link candidate SourceRecord to an existing active Incident and refresh boundaries & representative text (T05).

    Observation boundaries are updated strictly using candidate.observed_at.
    Representative title and summary are updated deterministically via _should_update_representative_info,
    preventing older/delayed records from overwriting newer info and ensuring arrival-order independence.
    """
    current_time = ensure_utc(now, field_name="now") if now else utc_now()
    assert current_time is not None

    incident = session.get(Incident, incident_id, with_for_update=True)
    if incident is None:
        raise ValueError(f"Incident {incident_id} not found")

    target_record_id = source_record_id if source_record_id is not None else candidate.record_id

    # Deterministic representative title and summary update
    if _should_update_representative_info(candidate, incident):
        incident.representative_title = candidate.title
        if candidate.summary and candidate.summary.strip():
            incident.summary = candidate.summary

    # Expand observed_at temporal bounds strictly using observed_at
    if candidate.observed_at > incident.last_observed_at:
        incident.last_observed_at = candidate.observed_at
    if candidate.observed_at < incident.first_observed_at:
        incident.first_observed_at = candidate.observed_at

    # Track earliest incident event_time if present
    if candidate.event_time is not None:
        if incident.event_time is None or candidate.event_time < incident.event_time:
            incident.event_time = candidate.event_time

    # Specialize region if candidate is more specific or propagates region to an unlocated cluster (B'-3)
    if candidate.primary_region and not incident.region:
        incident.region = candidate.primary_region

    if getattr(candidate, "report_kind", "event") == "event" and getattr(incident, "report_kind", "event") != "event":
        incident.report_kind = "event"

    from war_alarm.pipeline.normalizer import evaluate_map_eligibility, is_digest_article

    if getattr(candidate, "map_exclusion_reason", None) in ("stale_article", "published_at_missing") and not incident.map_eligible:
        incident.map_eligible = False
        incident.map_exclusion_reason = candidate.map_exclusion_reason
    else:
        eligible, reason = evaluate_map_eligibility(
            incident_type=incident.incident_type,
            primary_region=incident.region,
            report_kind=getattr(incident, "report_kind", "event"),
            is_digest=is_digest_article(incident.representative_title),
            check_age_gate=False,
        )
        incident.map_eligible = eligible
        incident.map_exclusion_reason = reason

    # Incident remains ACTIVE throughout lifecycle (Blueprint Section 5.1 & T05_TASK.md)
    incident.status = IncidentStatus.ACTIVE
    incident.updated_at = current_time

    link = IncidentSource(
        incident_id=incident.id,
        source_record_id=target_record_id,
        link_reason=link_reason,
        linked_at=current_time,
    )
    session.add(link)
    incident.source_links.append(link)
    session.flush()

    return incident, link


# =============================================================================
# T07 Read-Only Query Operations (Section 2 & 3 of T07 Design)
# =============================================================================


def encode_incident_cursor(dt: datetime, incident_id: int) -> str:
    """Encode an (observed_at, incident_id) tuple into a URL-safe Base64 opaque cursor token."""
    utc_dt = ensure_utc(dt, field_name="cursor_dt")
    assert utc_dt is not None
    payload = f"{utc_dt.isoformat()}|{incident_id}"
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")


def decode_incident_cursor(cursor_str: str) -> tuple[datetime, int]:
    """Decode a URL-safe Base64 cursor token into an (observed_at, incident_id) tuple.

    Raises ValueError if cursor format is corrupt or unparseable.
    """
    try:
        raw = base64.urlsafe_b64decode(cursor_str.encode("ascii")).decode("utf-8")
        dt_str, id_str = raw.split("|", 1)
        dt = datetime.fromisoformat(dt_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(timezone.utc)
        return dt, int(id_str)
    except Exception as exc:
        raise ValueError(f"Invalid cursor format: {cursor_str!r}") from exc


def get_system_status_telemetry(
    session: Session,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute comprehensive system health, freshness, and alert pipeline telemetry (T07).

    Evaluates:
    1. Database connectivity & latency via `SELECT 1` ping.
    2. Per-source freshness and SLA bounds using Section 3.2 unified metrics.
    3. Alert outbox backlog, dead letter, and stale lock counts.
    4. Deterministic 3-tier overall status ('healthy', 'degraded', 'unhealthy').
    """
    now_utc = ensure_utc(now) if now else utc_now()
    assert now_utc is not None

    # 1. Database Ping & Latency
    db_latency_ms: float | None = None
    db_status = "connected"
    t_start = time.perf_counter()
    try:
        session.execute(text("SELECT 1"))
        db_latency_ms = round((time.perf_counter() - t_start) * 1000, 2)
    except Exception as exc:
        from war_alarm.notifier.base import sanitize_error_message
        logger.error("System telemetry: Database ping failed: %s", sanitize_error_message(str(exc)))
        db_status = "disconnected"

    if db_status != "connected":
        return {
            "status": "unhealthy",
            "timestamp": now_utc.isoformat(),
            "database": {
                "status": db_status,
                "latency_ms": None,
            },
            "collectors": {
                "total_sources": 0,
                "active_sources": 0,
                "healthy_sources": 0,
                "degraded_sources": 0,
                "down_sources": 0,
            },
            "alert_pipeline": {
                "pending_count": 0,
                "processing_count": 0,
                "retry_wait_count": 0,
                "dead_letter_count": 0,
                "sent_24h_count": 0,
                "stale_locks_count": 0,
            },
        }

    # 2. Collector Freshness
    sources = session.scalars(
        select(Source).options(joinedload(Source.state)).order_by(Source.id)
    ).unique().all()

    total_sources = len(sources)
    active_sources = 0
    healthy_sources = 0
    degraded_sources = 0
    down_sources = 0

    for src in sources:
        if not src.is_enabled:
            continue
        active_sources += 1
        st = src.state
        last_succ = st.last_success_at if st else None
        consec_failures = st.consecutive_failures if st else 0

        if last_succ is not None:
            staleness_sec = max(0.0, (now_utc - last_succ).total_seconds())
        else:
            ref_dt = src.created_at if src.created_at else now_utc
            staleness_sec = max(0.0, (now_utc - ref_dt).total_seconds())

        poll_interval = float(src.poll_interval_seconds)

        # Unified SLA formula from Section 3.2
        if staleness_sec <= poll_interval * 2.0 and consec_failures < 3:
            healthy_sources += 1
        elif staleness_sec <= poll_interval * 5.0 and consec_failures < 10:
            degraded_sources += 1
        else:
            down_sources += 1

    # 3. Alert Pipeline Telemetry
    # Query state counts from alert_outbox
    outbox_status_counts: dict[AlertOutboxStatus, int] = {
        st: 0 for st in AlertOutboxStatus
    }
    status_rows = session.execute(
        select(AlertOutbox.status, func.count(AlertOutbox.id)).group_by(AlertOutbox.status)
    ).all()
    for row_status, count in status_rows:
        if row_status in outbox_status_counts:
            outbox_status_counts[row_status] = count

    # Sent in last 24h
    day_ago = now_utc - timedelta(hours=24)
    sent_24h_count = session.scalar(
        select(func.count(AlertOutbox.id)).where(
            AlertOutbox.status == AlertOutboxStatus.SENT,
            AlertOutbox.sent_at >= day_ago,
        )
    ) or 0

    # Stale locks in outbox: status == PROCESSING and locked_until < now_utc
    stale_locks_count = session.scalar(
        select(func.count(AlertOutbox.id)).where(
            AlertOutbox.status == AlertOutboxStatus.PROCESSING,
            AlertOutbox.locked_until.is_not(None),
            AlertOutbox.locked_until < now_utc,
        )
    ) or 0

    pending_count = outbox_status_counts[AlertOutboxStatus.PENDING]
    processing_count = outbox_status_counts[AlertOutboxStatus.PROCESSING]
    retry_wait_count = outbox_status_counts[AlertOutboxStatus.RETRY_WAIT]
    dead_letter_count = outbox_status_counts[AlertOutboxStatus.DEAD_LETTER]

    # 4. Three-tier System Status Decision Matrix (Section 3.2)
    if db_status != "connected":
        system_status = "unhealthy"
    elif (active_sources > 0 and down_sources == active_sources) or retry_wait_count > 100 or stale_locks_count > 20:
        system_status = "unhealthy"
    elif degraded_sources > 0 or down_sources > 0 or dead_letter_count > 0 or (10 < retry_wait_count <= 100) or (5 < stale_locks_count <= 20):
        system_status = "degraded"
    else:
        system_status = "healthy"

    return {
        "status": system_status,
        "timestamp": now_utc.isoformat(),
        "database": {
            "status": db_status,
            "latency_ms": db_latency_ms,
        },
        "collectors": {
            "total_sources": total_sources,
            "active_sources": active_sources,
            "healthy_sources": healthy_sources,
            "degraded_sources": degraded_sources,
            "down_sources": down_sources,
        },
        "alert_pipeline": {
            "pending_count": pending_count,
            "processing_count": processing_count,
            "retry_wait_count": retry_wait_count,
            "dead_letter_count": dead_letter_count,
            "sent_24h_count": sent_24h_count,
            "stale_locks_count": stale_locks_count,
        },
    }


def list_incidents_paginated(
    session: Session,
    *,
    severity: list[SeverityLevel] | None = None,
    verification: list[VerificationStatus] | None = None,
    action: list[AssessmentAction] | None = None,
    region: str | None = None,
    status: list[IncidentStatus] | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    cursor: str | None = None,
    limit: int = 20,
) -> tuple[list[dict[str, Any]], str | None, bool]:
    """Retrieve filtered incidents with Keyset Cursor Pagination and latest action (T07)."""
    fetch_limit = min(max(1, limit), 100)

    # Base query
    stmt = select(Incident)

    # Filters
    filters = []
    if severity:
        filters.append(Incident.severity.in_(severity))
    if verification:
        filters.append(Incident.verification_status.in_(verification))
    if region:
        clean_region = region.strip()
        if clean_region:
            filters.append(Incident.region == clean_region)
    if status:
        filters.append(Incident.status.in_(status))
    else:
        # Default status filter: ACTIVE and UPDATED
        filters.append(Incident.status.in_([IncidentStatus.ACTIVE, IncidentStatus.UPDATED]))

    if since:
        since_utc = ensure_utc(since)
        if since_utc:
            filters.append(Incident.last_observed_at >= since_utc)
    if until:
        until_utc = ensure_utc(until)
        if until_utc:
            filters.append(Incident.last_observed_at <= until_utc)

    # Filter by action if specified (requires subquery / correlation on EventAssessment)
    if action:
        # Latest assessment action match
        latest_assessment_subq = (
            select(EventAssessment.incident_id)
            .where(EventAssessment.action.in_(action))
            .distinct()
        )
        filters.append(Incident.id.in_(latest_assessment_subq))

    # Keyset Cursor: (last_observed_at, id) < (cursor_dt, cursor_id)
    if cursor:
        cursor_dt, cursor_id = decode_incident_cursor(cursor)
        cursor_cond = or_(
            Incident.last_observed_at < cursor_dt,
            and_(
                Incident.last_observed_at == cursor_dt,
                Incident.id < cursor_id,
            ),
        )
        filters.append(cursor_cond)

    if filters:
        stmt = stmt.where(and_(*filters))

    # Deterministic order by last_observed_at DESC, id DESC
    stmt = stmt.order_by(Incident.last_observed_at.desc(), Incident.id.desc())

    # Pre-fetch assessments to determine latest_action and source links count without N+1
    stmt = stmt.options(
        selectinload(Incident.assessments),
        selectinload(Incident.source_links),
    )

    # Fetch limit + 1 to detect has_more
    stmt = stmt.limit(fetch_limit + 1)

    records = list(session.scalars(stmt).unique().all())

    has_more = len(records) > fetch_limit
    items_to_return = records[:fetch_limit]

    next_cursor = None
    if has_more and items_to_return:
        last_item = items_to_return[-1]
        next_cursor = encode_incident_cursor(last_item.last_observed_at, last_item.id)

    results = []
    for inc in items_to_return:
        # Extract latest action from assessments
        latest_action = None
        if inc.assessments:
            sorted_assessments = sorted(inc.assessments, key=lambda a: a.assessed_at, reverse=True)
            latest_action = sorted_assessments[0].action

        results.append(
            {
                "id": inc.id,
                "representative_title": inc.representative_title,
                "summary": inc.summary,
                "incident_type": inc.incident_type,
                "region": inc.region,
                "severity": inc.severity,
                "verification_status": inc.verification_status,
                "status": inc.status,
                "first_observed_at": inc.first_observed_at.isoformat(),
                "last_observed_at": inc.last_observed_at.isoformat(),
                "event_time": inc.event_time.isoformat() if inc.event_time else None,
                "sources_count": len(inc.source_links),
                "latest_action": latest_action,
                "created_at": inc.created_at.isoformat(),
                "updated_at": inc.updated_at.isoformat(),
            }
        )

    return results, next_cursor, has_more


def get_incident_detail_with_provenance(
    session: Session,
    incident_id: int,
) -> dict[str, Any] | None:
    """Retrieve full incident details with provenance records and explainable 3-axis assessments (T07).

    Guarantees N+1 prevention by utilizing single-phase joinedload and selectinload.
    """
    stmt = (
        select(Incident)
        .where(Incident.id == incident_id)
        .options(
            selectinload(Incident.assessments),
            joinedload(Incident.source_links)
            .joinedload(IncidentSource.source_record)
            .joinedload(SourceRecord.source),
        )
    )

    incident = session.scalar(stmt)
    if incident is None:
        return None

    # Map provenance
    provenance = []
    for link in sorted(incident.source_links, key=lambda l: l.linked_at):
        rec = link.source_record
        src = rec.source if rec else None
        provenance.append(
            {
                "source_id": src.id if src else (rec.source_id if rec else "unknown"),
                "source_name": src.name if src else "Unknown Source",
                "is_official": src.is_official if src else False,
                "source_record_id": rec.id if rec else link.source_record_id,
                "external_id": rec.external_id if rec else None,
                "url": rec.url if rec else None,
                "original_title": rec.title if rec else "",
                "published_at": rec.published_at.isoformat() if rec and rec.published_at else None,
                "observed_at": rec.observed_at.isoformat() if rec else link.linked_at.isoformat(),
                "link_reason": link.link_reason,
            }
        )

    # Map assessments
    assessments = []
    for asm in sorted(incident.assessments, key=lambda a: a.assessed_at, reverse=True):
        assessments.append(
            {
                "id": asm.id,
                "rule_id": asm.rule_id,
                "rule_version": asm.rule_version,
                "action": asm.action,
                "severity": asm.severity,
                "verification_status": asm.verification_status,
                "decision_reason": asm.decision_reason,
                "matched_conditions": asm.matched_conditions,
                "assessed_at": asm.assessed_at.isoformat(),
            }
        )

    return {
        "id": incident.id,
        "representative_title": incident.representative_title,
        "summary": incident.summary,
        "incident_type": incident.incident_type,
        "region": incident.region,
        "severity": incident.severity,
        "verification_status": incident.verification_status,
        "status": incident.status,
        "first_observed_at": incident.first_observed_at.isoformat(),
        "last_observed_at": incident.last_observed_at.isoformat(),
        "event_time": incident.event_time.isoformat() if incident.event_time else None,
        "created_at": incident.created_at.isoformat(),
        "updated_at": incident.updated_at.isoformat(),
        "provenance": provenance,
        "assessments": assessments,
    }


def list_sources_with_freshness(
    session: Session,
    *,
    is_enabled: bool | None = None,
    health_status: SourceHealthStatus | None = None,
    is_official: bool | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """List all registered upstream sources with freshness staleness, failure counts, and health (T07)."""
    from war_alarm.notifier.base import sanitize_error_message
    now_utc = ensure_utc(now) if now else utc_now()
    assert now_utc is not None

    stmt = select(Source).options(joinedload(Source.state))

    filters = []
    if is_enabled is not None:
        filters.append(Source.is_enabled == is_enabled)
    if is_official is not None:
        filters.append(Source.is_official == is_official)

    if filters:
        stmt = stmt.where(and_(*filters))

    stmt = stmt.order_by(Source.id)

    sources = session.scalars(stmt).unique().all()
    results = []

    for src in sources:
        st = src.state
        last_succ = st.last_success_at if st else None
        last_attempt = st.last_attempt_at if st else None
        consec_failures = st.consecutive_failures if st else 0
        consec_empty = st.consecutive_empty_count if st else 0
        raw_error = st.last_error if st else None
        last_error = sanitize_error_message(raw_error)
        next_poll = st.next_poll_at.isoformat() if st and st.next_poll_at else None

        if last_succ is not None:
            staleness_sec = int(max(0.0, (now_utc - last_succ).total_seconds()))
        else:
            ref_dt = src.created_at if src.created_at else now_utc
            staleness_sec = int(max(0.0, (now_utc - ref_dt).total_seconds()))

        poll_interval = float(src.poll_interval_seconds)

        if not src.is_enabled:
            computed_health = SourceHealthStatus.DISABLED
        elif staleness_sec <= poll_interval * 2.0 and consec_failures < 3:
            computed_health = SourceHealthStatus.HEALTHY
        elif staleness_sec <= poll_interval * 5.0 and consec_failures < 10:
            computed_health = SourceHealthStatus.DEGRADED
        else:
            computed_health = SourceHealthStatus.DOWN

        if health_status is not None and computed_health != health_status:
            continue

        results.append(
            {
                "id": src.id,
                "name": src.name,
                "url": src.url,
                "source_type": src.source_type,
                "parser_type": src.parser_type,
                "poll_interval_seconds": src.poll_interval_seconds,
                "is_enabled": src.is_enabled,
                "is_official": src.is_official,
                "default_region": src.default_region,
                "health_status": computed_health,
                "staleness_seconds": staleness_sec,
                "last_attempt_at": last_attempt.isoformat() if last_attempt else None,
                "last_success_at": last_succ.isoformat() if last_succ else None,
                "consecutive_failures": consec_failures,
                "consecutive_empty_count": consec_empty,
                "last_error": last_error,
                "next_poll_at": next_poll,
            }
        )

    return results


def get_alert_outbox_summary(
    session: Session,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Retrieve alert queue distribution, channel delivery statistics, and stale lock counts (T07)."""
    now_utc = ensure_utc(now) if now else utc_now()
    assert now_utc is not None

    status_counts: dict[str, int] = {st.value: 0 for st in AlertOutboxStatus}
    rows = session.execute(
        select(AlertOutbox.status, func.count(AlertOutbox.id)).group_by(AlertOutbox.status)
    ).all()
    for row_status, count in rows:
        status_key = row_status.value if hasattr(row_status, "value") else str(row_status)
        if status_key in status_counts:
            status_counts[status_key] = count

    # Channel stats (sent vs total delivery attempts)
    day_ago = now_utc - timedelta(hours=24)
    channel_rows = session.execute(
        select(
            AlertDelivery.channel,
            AlertDelivery.result,
            func.count(AlertDelivery.id),
            func.avg(AlertDelivery.duration_ms),
        )
        .where(AlertDelivery.attempted_at >= day_ago)
        .group_by(AlertDelivery.channel, AlertDelivery.result)
    ).all()

    channel_stats: dict[str, dict[str, Any]] = {}
    for ch, res, cnt, avg_dur in channel_rows:
        if ch not in channel_stats:
            channel_stats[ch] = {
                "success_count": 0,
                "transient_failure_count": 0,
                "permanent_failure_count": 0,
                "avg_duration_ms": 0.0,
            }
        res_val = res.value if hasattr(res, "value") else str(res)
        if res_val == AlertDeliveryResult.SUCCESS.value:
            channel_stats[ch]["success_count"] = cnt
            channel_stats[ch]["avg_duration_ms"] = round(float(avg_dur or 0.0), 1)
        elif res_val == AlertDeliveryResult.TRANSIENT_FAILURE.value:
            channel_stats[ch]["transient_failure_count"] = cnt
        elif res_val == AlertDeliveryResult.PERMANENT_FAILURE.value:
            channel_stats[ch]["permanent_failure_count"] = cnt

    stale_locks_count = session.scalar(
        select(func.count(AlertOutbox.id)).where(
            AlertOutbox.status == AlertOutboxStatus.PROCESSING,
            AlertOutbox.locked_until.is_not(None),
            AlertOutbox.locked_until < now_utc,
        )
    ) or 0

    return {
        "queue_status": status_counts,
        "channels_24h": channel_stats,
        "stale_locks_count": stale_locks_count,
        "timestamp": now_utc.isoformat(),
    }


def list_alert_outbox_records(
    session: Session,
    *,
    status: AlertOutboxStatus | None = None,
    channel: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Retrieve alert outbox queue items with sanitized error messages (T07)."""
    from war_alarm.notifier.base import sanitize_error_message
    fetch_limit = min(max(1, limit), 100)
    fetch_offset = max(0, offset)

    stmt = select(AlertOutbox)
    filters = []
    if status is not None:
        filters.append(AlertOutbox.status == status)
    if channel is not None:
        filters.append(AlertOutbox.channel == channel.strip())

    if filters:
        stmt = stmt.where(and_(*filters))

    stmt = stmt.order_by(AlertOutbox.id.desc()).offset(fetch_offset).limit(fetch_limit)
    records = session.scalars(stmt).all()

    results = []
    for item in records:
        results.append(
            {
                "id": item.id,
                "incident_id": item.incident_id,
                "assessment_id": item.assessment_id,
                "channel": item.channel,
                "idempotency_key": item.idempotency_key,
                "status": item.status,
                "claim_generation": item.claim_generation,
                "attempt_count": item.attempt_count,
                "next_attempt_at": item.next_attempt_at.isoformat(),
                "locked_until": item.locked_until.isoformat() if item.locked_until else None,
                "last_error": sanitize_error_message(item.last_error),
                "payload": item.payload,
                "sent_at": item.sent_at.isoformat() if item.sent_at else None,
                "created_at": item.created_at.isoformat(),
                "updated_at": item.updated_at.isoformat(),
            }
        )
    return results

def list_alert_deliveries_records(
    session: Session,
    *,
    channel: str | None = None,
    result: AlertDeliveryResult | None = None,
    outbox_id: int | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Retrieve external notification attempt logs with sanitized error messages (T07)."""
    from war_alarm.notifier.base import sanitize_error_message
    fetch_limit = min(max(1, limit), 100)
    fetch_offset = max(0, offset)

    stmt = select(AlertDelivery)
    filters = []
    if channel is not None:
        filters.append(AlertDelivery.channel == channel.strip())
    if result is not None:
        filters.append(AlertDelivery.result == result)
    if outbox_id is not None:
        filters.append(AlertDelivery.outbox_id == outbox_id)

    if filters:
        stmt = stmt.where(and_(*filters))

    stmt = stmt.order_by(AlertDelivery.id.desc()).offset(fetch_offset).limit(fetch_limit)
    records = session.scalars(stmt).all()

    results = []
    for d in records:
        results.append(
            {
                "id": d.id,
                "outbox_id": d.outbox_id,
                "channel": d.channel,
                "attempted_at": d.attempted_at.isoformat(),
                "result": d.result,
                "external_message_id": d.external_message_id,
                "http_status": d.http_status,
                "duration_ms": d.duration_ms,
                "error_message": sanitize_error_message(d.error_message),
            }
        )
    return results


# =============================================================================
# T08: Cross-Process Pipeline Stage Heartbeat Persistence
# =============================================================================

ALLOWED_PIPELINE_STAGES: frozenset[str] = frozenset(
    {"collector", "normalizer", "engine", "notifier", "backup"}
)
ALLOWED_PIPELINE_STATUSES: frozenset[str] = frozenset(
    {"healthy", "degraded", "unhealthy", "error"}
)


def record_pipeline_stage_heartbeat(
    session: Session,
    stage: str,
    *,
    status: str = "healthy",
    error_code: str | Any | None = None,
    now: datetime | None = None,
) -> None:
    """Record or update a pipeline stage heartbeat via atomic single-statement upsert (T08).

    Guarantees cross-process visibility so watchdog can detect stalled workers
    even when the API server process is running normally.
    Uses native dialect UPSERT (ON CONFLICT DO UPDATE) preventing first-record race conditions.
    Contains strictly zero incident data, raw exceptions, or PII.
    """
    clean_stage = stage.strip().lower() if isinstance(stage, str) else ""
    if clean_stage not in ALLOWED_PIPELINE_STAGES:
        raise ValueError(
            f"Invalid stage {stage!r}. Must be one of {sorted(ALLOWED_PIPELINE_STAGES)}"
        )

    clean_status = status.strip().lower() if isinstance(status, str) else ""
    if clean_status not in ALLOWED_PIPELINE_STATUSES:
        raise ValueError(
            f"Invalid status {status!r}. Must be one of {sorted(ALLOWED_PIPELINE_STATUSES)}"
        )

    error_code_val: str | None = None
    if error_code is not None:
        from war_alarm.monitoring.security import HeartbeatErrorCode

        valid_codes = {c.value for c in HeartbeatErrorCode}
        if isinstance(error_code, HeartbeatErrorCode):
            error_code_val = error_code.value
        elif isinstance(error_code, str) and error_code.strip() in valid_codes:
            error_code_val = error_code.strip()
        else:
            raise ValueError(
                f"Invalid error_code {error_code!r}. Must be one of {sorted(valid_codes)}"
            )

    ts = ensure_utc(now, field_name="now") if now else utc_now()
    assert ts is not None

    bind = session.get_bind()
    dialect_name = bind.dialect.name

    if dialect_name == "postgresql":
        pg_stmt = (
            pg_insert(PipelineStageHeartbeat)
            .values(
                stage=clean_stage,
                last_heartbeat_at=ts,
                last_status=clean_status,
                error_code=error_code_val,
            )
        )
        stmt = pg_stmt.on_conflict_do_update(
            index_elements=[PipelineStageHeartbeat.stage],
            set_={
                "last_heartbeat_at": pg_stmt.excluded.last_heartbeat_at,
                "last_status": pg_stmt.excluded.last_status,
                "error_code": pg_stmt.excluded.error_code,
            },
            where=(pg_stmt.excluded.last_heartbeat_at >= PipelineStageHeartbeat.last_heartbeat_at),
        )
    else:
        sqlite_stmt = (
            sqlite_insert(PipelineStageHeartbeat)
            .values(
                stage=clean_stage,
                last_heartbeat_at=ts,
                last_status=clean_status,
                error_code=error_code_val,
            )
        )
        stmt = sqlite_stmt.on_conflict_do_update(
            index_elements=[PipelineStageHeartbeat.stage],
            set_={
                "last_heartbeat_at": sqlite_stmt.excluded.last_heartbeat_at,
                "last_status": sqlite_stmt.excluded.last_status,
                "error_code": sqlite_stmt.excluded.error_code,
            },
            where=(sqlite_stmt.excluded.last_heartbeat_at >= PipelineStageHeartbeat.last_heartbeat_at),
        )

    session.execute(stmt)
    session.flush()


def get_pipeline_stage_heartbeats(
    session: Session,
) -> dict[str, dict[str, Any]]:
    """Fetch all recorded stage heartbeats from the database (T08)."""
    stmt = select(PipelineStageHeartbeat)
    rows = session.execute(stmt).scalars().all()
    return {
        r.stage: {
            "last_heartbeat_at": r.last_heartbeat_at,
            "last_status": r.last_status,
            "error_code": r.error_code,
        }
        for r in rows
    }


# =============================================================================
# T13: Korean Peninsula Crisis Map & 7-Day Geo-Spatial Intelligence Queries
# =============================================================================

DEFAULT_MAP_RETENTION_DAYS: int = 7

DEFAULT_MAP_SEVERITIES: tuple[SeverityLevel, ...] = (
    SeverityLevel.CRITICAL,
    SeverityLevel.HIGH,
    SeverityLevel.CAUTION,
)

VERIFICATION_LABELS_KO: dict[VerificationStatus, str] = {
    VerificationStatus.OFFICIAL_CONFIRMED: "공식확인",
    VerificationStatus.MULTI_SOURCE_CONFIRMED: "다중출처",
    VerificationStatus.SINGLE_SOURCE: "단일출처",
    VerificationStatus.UNVERIFIED: "미검증",
}


class MapIncidentRecord(dict[str, Any]):
    """Hybrid dictionary and attribute-accessible DTO for map incident features (T13)."""

    def __getattr__(self, name: str) -> Any:
        if name in self:
            return self[name]
        if name == "id" and "incident_id" in self:
            return self["incident_id"]
        if name == "representative_title" and "title" in self:
            return self["title"]
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")


def _format_utc_z(dt: datetime | None) -> str:
    """Format a datetime as an ISO-8601 UTC string with trailing 'Z'."""
    utc_dt = ensure_utc(dt) or utc_now()
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_severity_filter(
    severities: Sequence[SeverityLevel | str] | None,
) -> list[SeverityLevel]:
    """Normalize severity filter values (accepting SeverityLevel enums or case-insensitive strings)."""
    if severities is None:
        return list(DEFAULT_MAP_SEVERITIES)
    resolved: list[SeverityLevel] = []
    for item in severities:
        if isinstance(item, SeverityLevel):
            resolved.append(item)
        elif isinstance(item, str) and item.strip():
            resolved.append(SeverityLevel(item.strip().lower()))
    return resolved


def _resolve_incident_first_article_url(incident: Incident) -> str | None:
    """Resolve the original article URL from the earliest linked source record."""
    def _order_key(link: IncidentSource) -> tuple[datetime, int]:
        linked_at = ensure_utc(link.linked_at) or datetime.max.replace(tzinfo=timezone.utc)
        return linked_at, link.id or 0

    for link in sorted(incident.source_links, key=_order_key):
        sr = link.source_record
        url = (sr.url or "").strip() if sr is not None else ""
        if url:
            return url
    return None


def _incident_to_cluster_member(incident: Incident) -> Any:
    """Convert an `Incident` ORM instance into a `ClusterMember` for B'-3 / B''-1 event clustering."""
    from war_alarm.pipeline.clustering import (
        ClusterMember,
        extract_event_title_bigrams,
        extract_weapon_categories,
    )
    from war_alarm.pipeline.normalizer import classify_report_kind, is_digest_article

    sev_enum = (
        incident.severity
        if isinstance(incident.severity, SeverityLevel)
        else SeverityLevel(str(incident.severity).lower())
    )
    ver_enum = (
        incident.verification_status
        if isinstance(incident.verification_status, VerificationStatus)
        else VerificationStatus(str(incident.verification_status).lower())
    )

    source_ids: set[str] = set()
    published_candidates: list[datetime] = []
    for link in incident.source_links:
        sr = link.source_record
        if sr is not None:
            if sr.source_id:
                source_ids.add(sr.source_id)
            pub_dt = ensure_utc(getattr(sr, "published_at", None))
            if pub_dt is not None:
                published_candidates.append(pub_dt)
    if not source_ids:
        source_ids.add("default")

    article_cnt = max(1, len(incident.source_links))
    first_obs = ensure_utc(incident.first_observed_at) or utc_now()
    last_obs = ensure_utc(incident.last_observed_at) or first_obs
    # B''-1 unified clock: published_at when available, falling back to first_observed_at
    unified_ts = min(published_candidates) if published_candidates else first_obs

    rep_kind = getattr(incident, "report_kind", None) or classify_report_kind(
        incident.representative_title,
        incident.summary,
    )
    digest_flag = (
        getattr(incident, "map_exclusion_reason", None) == "digest_article"
        or is_digest_article(incident.representative_title)
    )

    member_articles: list[dict[str, Any]] = []
    for link in incident.source_links:
        sr = link.source_record
        if sr is not None:
            s_name = getattr(getattr(sr, "source", None), "name", None) or sr.source_id
            pub_str = _format_utc_z(sr.published_at) if sr.published_at else None
            member_articles.append({
                "source_id": sr.source_id,
                "source_name": s_name,
                "title": sr.title,
                "url": sr.url,
                "published_at": pub_str,
                "severity": sev_enum.value,
                "report_kind": rep_kind,
            })
    if not member_articles:
        member_articles.append({
            "source_id": list(source_ids)[0] if source_ids else "unknown",
            "source_name": list(source_ids)[0] if source_ids else "unknown",
            "title": incident.representative_title,
            "url": _resolve_incident_first_article_url(incident),
            "published_at": _format_utc_z(unified_ts),
            "severity": sev_enum.value,
            "report_kind": rep_kind,
        })

    return ClusterMember(
        item_id=incident.id,
        title=incident.representative_title,
        summary=incident.summary or "",
        incident_type=incident.incident_type,
        region=incident.region,
        dateline_location=None,
        report_kind=rep_kind,
        is_digest=digest_flag,
        timestamp=unified_ts,
        first_observed_at=first_obs,
        last_observed_at=last_obs,
        source_ids=source_ids,
        article_count=article_cnt,
        article_url=_resolve_incident_first_article_url(incident),
        severity=sev_enum.value,
        verification_status=ver_enum.value,
        raw_obj=incident,
        bigrams=extract_event_title_bigrams(incident.representative_title),
        weapons=extract_weapon_categories(incident.representative_title),
        map_exclusion_reason=getattr(incident, "map_exclusion_reason", None),
        articles=member_articles,
    )


def query_clustered_map_incidents_and_unlocated(
    session: Session,
    since_utc: datetime | None = None,
    severities: Sequence[SeverityLevel | str] | None = None,
    *,
    include_resolved: bool = False,
    now: datetime | None = None,
) -> tuple[list[MapIncidentRecord], list[MapIncidentRecord]]:
    """Query active incidents within the 7-day retention window, apply B'-3 / B''-1 event clustering,
    and return `(located_map_incidents, unlocated_event_clusters)` (B'-3, B'-5, B'-6, B''-4).
    """
    from war_alarm.config import get_settings
    from war_alarm.domain.coordinates import resolve_coordinate_details
    from war_alarm.pipeline.clustering import EventClusterer
    from war_alarm.pipeline.normalizer import truncate_summary

    now_utc = ensure_utc(now) if now else utc_now()
    assert now_utc is not None

    cutoff_utc = (
        ensure_utc(since_utc)
        if since_utc is not None
        else now_utc - timedelta(days=DEFAULT_MAP_RETENTION_DAYS)
    )
    assert cutoff_utc is not None

    resolved_severities = _normalize_severity_filter(severities)
    if not resolved_severities:
        return [], []

    filters = [
        Incident.event_time.is_not(None),
        Incident.event_time >= cutoff_utc,
        Incident.severity.in_(resolved_severities),
    ]
    if not include_resolved:
        filters.append(
            Incident.status.notin_([IncidentStatus.RESOLVED, IncidentStatus.SUPERSEDED])
        )

    stmt = (
        select(Incident)
        .where(and_(*filters))
        .options(
            joinedload(Incident.source_links)
            .joinedload(IncidentSource.source_record)
            .joinedload(SourceRecord.source),
        )
        .order_by(Incident.event_time.desc(), Incident.id.desc())
    )

    incidents = list(session.scalars(stmt).unique().all())
    if not incidents:
        return [], []

    settings = get_settings()
    clusterer = EventClusterer(
        anchor_window_hours=settings.cluster_anchor_window_hours,
        title_window_hours=settings.cluster_title_window_hours,
        region_window_hours=settings.cluster_region_window_hours,
        cross_source_window_hours=settings.cluster_cross_source_window_hours,
        title_ngram_threshold=settings.cluster_title_ngram_threshold,
        near_miss_threshold=settings.cluster_near_miss_threshold,
        eligible_types=frozenset(settings.map_eligible_incident_types),
    )

    members = [_incident_to_cluster_member(inc) for inc in incidents]
    clusters = clusterer.cluster_members(members)
    # Sort clusters by anchor_timestamp / event_time DESC, cluster_id DESC
    clusters.sort(key=lambda c: (c.anchor_timestamp or c.last_observed_at, c.cluster_id), reverse=True)

    seen_coords: set[tuple[float, float]] = set()
    located_results: list[MapIncidentRecord] = []
    unlocated_results: list[MapIncidentRecord] = []

    for cl in clusters:
        sev_enum = SeverityLevel(cl.severity.lower())
        ver_enum = VerificationStatus(cl.verification_status.lower())

        if cl.map_eligible and cl.region:
            text_hint = f"{cl.representative_title} {cl.summary}".strip()
            details = resolve_coordinate_details(
                cl.region,
                text_hint=text_hint,
                fallback_to_default=False,
            )
            if details is None:
                continue
            lat, lon, precision, needs_review, coord_source = details
            if (lat, lon) in seen_coords:
                jittered = resolve_coordinate_details(
                    cl.region,
                    text_hint=text_hint,
                    jitter_seed=cl.cluster_id,
                    fallback_to_default=False,
                )
                if jittered is not None:
                    lat, lon, precision, needs_review, coord_source = jittered
            seen_coords.add((lat, lon))

            located_results.append(
                MapIncidentRecord(
                    incident_id=cl.cluster_id,
                    title=cl.representative_title,
                    severity=sev_enum.value,
                    severity_label=sev_enum.value.upper(),
                    verification_status=ver_enum.value,
                    verification_label=VERIFICATION_LABELS_KO.get(ver_enum, "미검증"),
                    region=cl.region,
                    latitude=lat,
                    longitude=lon,
                    precision=precision,
                    needs_review=needs_review,
                    coord_source=coord_source,
                    summary=truncate_summary(cl.summary),
                    first_observed_at=_format_utc_z(cl.first_observed_at),
                    last_observed_at=_format_utc_z(cl.last_observed_at),
                    article_count=cl.article_count,
                    source_count=cl.source_count,
                    article_url=cl.article_url,
                    report_kind=cl.report_kind,
                    articles=cl.articles,
                )
            )
        elif cl.map_exclusion_reason == "location_unknown":
            unlocated_results.append(
                MapIncidentRecord(
                    incident_id=cl.cluster_id,
                    title=cl.representative_title,
                    incident_type=cl.incident_type,
                    severity=sev_enum.value,
                    severity_label=sev_enum.value.upper(),
                    verification_status=ver_enum.value,
                    verification_label=VERIFICATION_LABELS_KO.get(ver_enum, "미검증"),
                    region="위치 미상",
                    map_exclusion_reason="location_unknown",
                    summary=truncate_summary(cl.summary),
                    first_observed_at=_format_utc_z(cl.first_observed_at),
                    last_observed_at=_format_utc_z(cl.last_observed_at),
                    article_count=cl.article_count,
                    source_count=cl.source_count,
                    article_url=cl.article_url,
                    report_kind=cl.report_kind,
                    articles=cl.articles,
                )
            )

    return located_results, unlocated_results


def list_active_map_incidents(
    session: Session,
    since_utc: datetime | None = None,
    severities: Sequence[SeverityLevel | str] | None = None,
    *,
    include_resolved: bool = False,
    now: datetime | None = None,
) -> list[MapIncidentRecord]:
    """Query active alert-grade incidents within the 7-day retention window for map visualization (T13, B'-3)."""
    located, _ = query_clustered_map_incidents_and_unlocated(
        session,
        since_utc=since_utc,
        severities=severities,
        include_resolved=include_resolved,
        now=now,
    )
    return located


def list_unlocated_map_events(
    session: Session,
    since_utc: datetime | None = None,
    severities: Sequence[SeverityLevel | str] | None = None,
    *,
    include_resolved: bool = False,
    now: datetime | None = None,
) -> list[MapIncidentRecord]:
    """Query active security event clusters lacking a specific location ('location_unknown', B'-6)."""
    _, unlocated = query_clustered_map_incidents_and_unlocated(
        session,
        since_utc=since_utc,
        severities=severities,
        include_resolved=include_resolved,
        now=now,
    )
    return unlocated


class _DualSessionMapMethod:
    """Descriptor allowing `IncidentRepository.list_active_map_incidents` to be called
    either on an instance (`IncidentRepository(session).list_active_map_incidents(...)`)
    or on the class (`IncidentRepository.list_active_map_incidents(session, ...)`).
    """

    def __get__(self, instance: IncidentRepository | None, owner: type[IncidentRepository]) -> Any:
        if instance is not None and instance.session is not None:
            def _bound(
                since_utc: datetime | None = None,
                severities: Sequence[SeverityLevel | str] | None = None,
                *,
                include_resolved: bool = False,
                now: datetime | None = None,
            ) -> list[MapIncidentRecord]:
                assert instance.session is not None
                return list_active_map_incidents(
                    instance.session,
                    since_utc=since_utc,
                    severities=severities,
                    include_resolved=include_resolved,
                    now=now,
                )

            return _bound

        def _unbound(
            session: Session,
            since_utc: datetime | None = None,
            severities: Sequence[SeverityLevel | str] | None = None,
            *,
            include_resolved: bool = False,
            now: datetime | None = None,
        ) -> list[MapIncidentRecord]:
            return list_active_map_incidents(
                session,
                since_utc=since_utc,
                severities=severities,
                include_resolved=include_resolved,
                now=now,
            )

        return _unbound


class IncidentRepository:
    """Repository facade for crisis incident queries including 7-day geo-spatial map intelligence (T13)."""

    def __init__(self, session: Session | None = None) -> None:
        self.session = session

    list_active_map_incidents = _DualSessionMapMethod()

    def list_active_map_incidents_and_unlocated(
        self,
        since_utc: datetime | None = None,
        severities: Sequence[SeverityLevel | str] | None = None,
        *,
        include_resolved: bool = False,
        now: datetime | None = None,
    ) -> tuple[list[MapIncidentRecord], list[MapIncidentRecord]]:
        assert self.session is not None
        return query_clustered_map_incidents_and_unlocated(
            self.session,
            since_utc=since_utc,
            severities=severities,
            include_resolved=include_resolved,
            now=now,
        )


def recalculate_map_eligibility(session: Session) -> dict[str, int]:
    """Re-evaluate `incident_type`, `region`, `report_kind`, `map_eligible`, and `map_exclusion_reason` for existing DB records (B-3, B'-5, B'-6).

    Re-runs `RecordNormalizer` classification/region extraction on existing `Incident` rows
    and persists updated values.
    """
    from war_alarm.pipeline.normalizer import (
        RecordNormalizer,
        classify_report_kind,
        evaluate_map_eligibility,
        is_digest_article,
        strip_dateline,
    )

    normalizer = RecordNormalizer()
    incidents = list(session.scalars(select(Incident)).all())
    eligible_count = 0
    excluded_count = 0

    for inc in incidents:
        raw_text = f"{inc.representative_title}\n\n{inc.summary or ''}".strip()
        cleaned_text, dl_loc = strip_dateline(raw_text)
        digest_flag = is_digest_article(inc.representative_title)
        if digest_flag:
            inc_type = "general_alert"
            primary_reg = None
            rep_kind = "event"
        else:
            inc_type, _ = normalizer._classify_incident_and_keywords(cleaned_text or raw_text)
            primary_reg, _ = normalizer._extract_regions(cleaned_text or raw_text)
            rep_kind = classify_report_kind(inc.representative_title, inc.summary)
        inc.incident_type = inc_type
        inc.region = primary_reg
        inc.report_kind = rep_kind
        eligible, reason = evaluate_map_eligibility(
            incident_type=inc_type,
            primary_region=primary_reg,
            dateline_location=dl_loc,
            report_kind=rep_kind,
            is_digest=digest_flag,
            check_age_gate=False,
        )
        inc.map_eligible = eligible
        inc.map_exclusion_reason = reason
        if eligible:
            eligible_count += 1
        else:
            excluded_count += 1

    session.flush()
    return {
        "total": len(incidents),
        "map_eligible": eligible_count,
        "map_excluded": excluded_count,
    }



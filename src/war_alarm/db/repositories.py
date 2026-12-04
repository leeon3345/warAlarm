"""Core transactional database operations shared across T02-T06 (T01).

Implements the data integrity and concurrency primitives required by the blueprint:
- Atomic raw record persistence + checkpoint advancement (Section 3.3, 4.4, 5.2)
- Persistent queue claiming with `FOR UPDATE SKIP LOCKED` and `locked_until` expiry recovery (Section 5.2)
- Same-transaction event assessment + idempotent alert outbox enqueueing (Section 5.2, 6.3)
- Short-transaction alert outbox claiming & delivery outcome recording (Section 5.2, 7.1)
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import base64
import logging
import math
import re
import time
from typing import Any

from sqlalchemy import and_, case, delete, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, joinedload, load_only, selectinload

logger = logging.getLogger(__name__)

from war_alarm.db.models import (
    AlertDelivery,
    AlertOutbox,
    CollectionRun,
    EventAssessment,
    Incident,
    IncidentSource,
    NotificationPreference,
    PipelineStageHeartbeat,
    Source,
    SourceRecord,
    SourceState,
    TelemetrySnapshot,
)
from war_alarm.domain.corrections import (
    CORRECTION_KIND_ALERT_MISFIRE,
    CORRECTION_KIND_INCIDENT_DENIAL,
    CORRECTION_KINDS,
    correction_suppresses_alerts,
    effective_correction_kind,
    stronger_correction_kind,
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
from typing import TYPE_CHECKING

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


CORRECTION_LINK_WINDOW_HOURS = 48
CORRECTION_NOTE_MAX_CHARS = 500


def find_correction_target_incidents(
    session: Session,
    *,
    candidate: NormalizedIncidentCandidate,
    window_hours: int = CORRECTION_LINK_WINDOW_HOURS,
) -> list[Incident]:
    """Find earlier ACTIVE *event* incidents that a correction/false-alarm report refers to (T19 Step 4).

    A correction targets incidents in the SAME canonical region observed within `window_hours` before the
    correction and of the same (or a related: air_raid/missile/evacuation/...) incident type. Reports without a
    resolvable region never match: guessing a target would silence the wrong alert.
    """
    from war_alarm.engine.rules import GLOBAL_UNASSIGNED_ROOT, RELATED_TYPE_GROUPS, resolve_canonical_root

    root = resolve_canonical_root(candidate.primary_region)
    if root == GLOBAL_UNASSIGNED_ROOT:
        return []

    reference = candidate.event_time or candidate.observed_at
    since = reference - timedelta(hours=window_hours)
    rows = session.scalars(
        select(Incident)
        .where(
            Incident.status == IncidentStatus.ACTIVE,
            Incident.report_kind == "event",
            Incident.region.is_not(None),
            Incident.last_observed_at >= since,
            Incident.first_observed_at <= candidate.observed_at,
        )
        .order_by(Incident.last_observed_at.desc(), Incident.id.desc())
    ).all()

    def _related(a: str, b: str) -> bool:
        return a == b or any(a in group and b in group for group in RELATED_TYPE_GROUPS)

    matches = [
        inc
        for inc in rows
        if resolve_canonical_root(inc.region) == root and _related(inc.incident_type, candidate.incident_type)
    ]
    # T24: region + type alone is not a link. On 2026-11-26 two Ministry-of-Interior training stories (region 경북) were read
    # as corrections and flagged nine unrelated 경북 incidents (a road accident, a travel column ...). A report that the
    # alert TEXT was wrong can only refer to an incident that is itself about an alert, so such targets must talk about the
    # alert channel in their headline or summary.
    from war_alarm.pipeline.normalizer import classify_correction_kind, mentions_alert_channel

    if classify_correction_kind(candidate.title, candidate.summary) == CORRECTION_KIND_ALERT_MISFIRE:
        matches = [
            inc
            for inc in matches
            if mentions_alert_channel(f"{inc.representative_title or ''}\n{inc.summary or ''}")
        ]
    return matches


def mark_incidents_corrected(
    session: Session,
    incidents: Sequence[Incident],
    *,
    note: str,
    kind: str | None = None,
    relabel_legacy: bool = False,
    now: datetime | None = None,
) -> int:
    """Record a correction on each incident (`correction_note`, `corrected_at`, `correction_kind`).

    Never touches alert rows. `kind` is `alert_misfire` / `incident_denial` (None = denial, the T19 behaviour). A denial
    always wins over an alert-text correction. A legacy corrected row (no kind stored) counts as a denial unless
    `relabel_legacy` is set (only the operator-driven recheck does that).
    """
    current_time = ensure_utc(now, field_name="now") if now else utc_now()
    assert current_time is not None
    clean_note = " ".join((note or "").split())[:CORRECTION_NOTE_MAX_CHARS] or "정정 보도"
    new_kind = kind if kind in CORRECTION_KINDS else CORRECTION_KIND_INCIDENT_DENIAL
    for inc in incidents:
        if inc.corrected_at is None:
            inc.corrected_at = current_time
            inc.correction_kind = new_kind
        elif inc.correction_kind is None and relabel_legacy:
            inc.correction_kind = new_kind
        else:
            inc.correction_kind = stronger_correction_kind(
                inc.correction_kind or CORRECTION_KIND_INCIDENT_DENIAL, new_kind
            )
        inc.correction_note = clean_note
    session.flush()
    return len(incidents)


def recheck_correction_links(
    session: Session,
    *,
    hours: int = 72,
    apply: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Re-judge recent incidents with the CURRENT correction patterns and refresh correction links (T20 Step 2).

    Rows processed before T19 Step 4 (or before a pattern was added) were never re-evaluated, so a correction report such as
    "잘못 보낸 '북한 항공기' 경보 문자" still shows as an ordinary event and its original incident has no
    "정정 보도 있음" badge. For every ACTIVE incident observed within `hours`:

    Each correction is also classified (T21 Step 0): `alert_misfire` (the alert text was wrong, event real: badge
    "경보 문자 정정 있음", alerts keep flowing) or `incident_denial` (event denied: alerts suppressed). The result lists the
    corrected incident ids per kind in `by_kind`; a legacy corrected row without a kind gets its real kind (`relabeled_ids`).

    - a holder whose records are ALL corrections is a correcting incident: it is re-labelled `report_kind='correction'`
      (off the map, never alerting) and the earlier event incident(s) it refers to are marked corrected;
    - a holder that mixes a correction record with ordinary records (the T19-4 merge shape) is marked corrected itself.

    It writes `corrected_at`/`correction_note`/`report_kind`/map flags only: no outbox rows, no assessments, no new
    incidents. With `apply=False` the same plan is computed and flushed so the caller can roll back (default dry-run).
    """
    from war_alarm.pipeline.base import NormalizedIncidentCandidate
    from war_alarm.pipeline.normalizer import (
        classify_correction_kind,
        clean_and_normalize_text,
        strip_boilerplate_sections,
    )

    reference_time = ensure_utc(now, field_name="now") if now else utc_now()
    assert reference_time is not None
    since = reference_time - timedelta(hours=max(1, int(hours)))

    holders = session.scalars(
        select(Incident)
        .options(selectinload(Incident.source_links).selectinload(IncidentSource.source_record))
        .where(Incident.status == IncidentStatus.ACTIVE, Incident.last_observed_at >= since)
        .order_by(Incident.id.asc())
    ).all()

    def _record_kind(rec: SourceRecord) -> str | None:
        title = clean_and_normalize_text(rec.title or "")
        body = strip_boilerplate_sections(clean_and_normalize_text(rec.body_or_summary or ""))
        return classify_correction_kind(title, body)

    def _strongest(kinds: Sequence[str | None]) -> str:
        merged: str | None = None
        for kind in kinds:
            merged = stronger_correction_kind(merged, kind)
        return merged or CORRECTION_KIND_INCIDENT_DENIAL

    pure: dict[int, tuple[Incident, list[SourceRecord]]] = {}
    mixed: list[tuple[Incident, list[SourceRecord]]] = []
    for inc in holders:
        records = [link.source_record for link in inc.source_links if link.source_record is not None]
        if not records:
            continue  # orphan incidents have no provenance to re-judge
        flagged = [rec for rec in records if _record_kind(rec) is not None]
        if not flagged:
            continue
        if len(flagged) == len(records):
            pure[inc.id] = (inc, flagged)
        else:
            mixed.append((inc, flagged))

    result: dict[str, Any] = {
        "apply": apply,
        "hours": hours,
        "scanned_incidents": len(holders),
        "correction_incidents": [],
        "mixed_incidents": [],
        "newly_corrected_ids": [],
        "already_corrected_ids": [],
        "relabeled_ids": [],
        "by_kind": {CORRECTION_KIND_ALERT_MISFIRE: [], CORRECTION_KIND_INCIDENT_DENIAL: []},
        "unmatched": [],
    }
    newly: set[int] = set()
    already: set[int] = set()
    relabeled: set[int] = set()
    kind_of: dict[int, str] = {}  # final kind of every corrected incident touched by this run

    def _mark(targets: Sequence[Incident], note: str, kind: str) -> None:
        # Classify by the state BEFORE this run touched the row: a target hit by several corrections is "new" once.
        fresh = []
        for t in targets:
            if t.id not in newly and t.id not in already:
                if t.corrected_at is None:
                    newly.add(t.id)
                    fresh.append(t)
                else:
                    already.add(t.id)
            if t.corrected_at is not None and t.id in already:
                before = t.correction_kind
                # Rows corrected before T21 carry no kind: the recheck is where they get their real one. Note and
                # timestamp of an existing correction stay as they were.
                t.correction_kind = kind if before is None else stronger_correction_kind(before, kind)
                if t.correction_kind != before:
                    relabeled.add(t.id)
            kind_of[t.id] = stronger_correction_kind(kind_of.get(t.id), kind) or kind
        if fresh:
            mark_incidents_corrected(session, fresh, note=note, kind=kind, now=reference_time)

    for holder_id, (holder, flagged_records) in pure.items():
        target_ids: list[int] = []
        note = holder.representative_title
        for rec in flagged_records:
            payload = rec.normalized_payload if isinstance(rec.normalized_payload, dict) else None
            if not payload:
                continue
            try:
                candidate = NormalizedIncidentCandidate.model_validate(payload)
            except Exception:
                logger.warning("recheck_correction_links: record %s has an invalid normalized_payload; skipped", rec.id)
                continue
            candidate = candidate.model_copy(update={"report_kind": "correction"})
            note = rec.title or note
            for target in find_correction_target_incidents(session, candidate=candidate):
                if target.id == holder_id or target.id in pure or target.id in target_ids:
                    continue
                target_ids.append(target.id)
        holder_kind = _strongest([_record_kind(rec) for rec in flagged_records])
        targets = [session.get(Incident, tid) for tid in target_ids]
        _mark([t for t in targets if t is not None], note, holder_kind)
        entry = {
            "incident_id": holder_id,
            "title": holder.representative_title,
            "previous_report_kind": holder.report_kind,
            "target_incident_ids": target_ids,
            "correction_kind": holder_kind,
        }
        result["correction_incidents"].append(entry)
        if not target_ids:
            result["unmatched"].append(holder_id)
        if holder.report_kind != "correction":
            holder.report_kind = "correction"
            holder.map_eligible = False
            holder.map_exclusion_reason = "non_event_report"
        for rec in flagged_records:
            if isinstance(rec.normalized_payload, dict) and rec.normalized_payload.get("report_kind") != "correction":
                rec.normalized_payload = {**rec.normalized_payload, "report_kind": "correction"}

    for holder, flagged_records in mixed:
        note = flagged_records[0].title or holder.representative_title
        mixed_kind = _strongest([_record_kind(rec) for rec in flagged_records])
        _mark([holder], note, mixed_kind)
        result["mixed_incidents"].append(
            {"incident_id": holder.id, "title": holder.representative_title, "correction_kind": mixed_kind}
        )

    session.flush()
    result["newly_corrected_ids"] = sorted(newly)
    result["already_corrected_ids"] = sorted(already)
    result["relabeled_ids"] = sorted(relabeled)
    for incident_id, kind in sorted(kind_of.items()):
        result["by_kind"][kind].append(incident_id)
    return result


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
    if incident.corrected_at is not None and correction_suppresses_alerts(incident.correction_kind) and alert_inputs:
        # T19 Step 4: a correction that DENIES the incident is linked to it, so no NEW outbound alert may be
        # created. (T21 Step 0: a correction of only the alert TEXT, `alert_misfire`, does not suppress.)
        # The assessment is still recorded for audit; alerts that were already sent stay untouched.
        logger.info(
            "Suppressed %d new alert(s) for incident %d: correction recorded at %s",
            len(alert_inputs),
            incident.id,
            incident.corrected_at.isoformat(),
        )
        alert_inputs = ()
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

    was_map_eligible = bool(incident.map_eligible)
    prior_exclusion = getattr(incident, "map_exclusion_reason", None)
    candidate_role = getattr(candidate, "location_role", None)
    cand_excl = getattr(candidate, "map_exclusion_reason", None)

    active_location_roles = ("occurred_at", "targeted", "affected")
    non_location_hard_exclusions = (
        "stale_article",
        "published_at_missing",
        "historical_event",
        "non_security_lifestyle",
        "ai_excluded_historical",
        "ai_excluded_non_risk",
    )

    if hasattr(session, "scalars"):
        linked_payloads = list(
            session.scalars(
                select(SourceRecord.normalized_payload)
                .join(IncidentSource, IncidentSource.source_record_id == SourceRecord.id)
                .where(IncidentSource.incident_id == incident.id)
            ).all()
        )
    else:
        linked_payloads = [
            getattr(getattr(link, "source_record", None), "normalized_payload", None)
            for link in getattr(incident, "source_links", ()) or ()
        ]
    existing_roles = [
        payload.get("location_role")
        for payload in linked_payloads
        if isinstance(payload, dict) and payload.get("location_role") is not None
    ]

    # Specialize region if candidate is more specific or propagates region to an unlocated cluster (B'-3)
    if candidate.primary_region:
        if not incident.region and candidate_role not in ("mentioned", "none"):
            incident.region = candidate.primary_region
        elif (
            not was_map_eligible
            and prior_exclusion == "mentioned_only"
            and candidate_role in active_location_roles
        ):
            incident.region = candidate.primary_region

    if getattr(candidate, "report_kind", "event") == "event" and getattr(incident, "report_kind", "event") != "event":
        incident.report_kind = "event"

    all_roles = [*existing_roles, *([candidate_role] if candidate_role is not None else [])]
    effective_location_role = next(
        (role for role in all_roles if role in active_location_roles),
        None,
    )
    if effective_location_role is None:
        if was_map_eligible and incident.region:
            effective_location_role = "occurred_at"
        elif candidate_role is not None:
            effective_location_role = candidate_role
        elif existing_roles:
            effective_location_role = existing_roles[0]

    from war_alarm.pipeline.normalizer import (
        evaluate_map_eligibility,
        is_digest_article,
    )

    if (
        not was_map_eligible
        and cand_excl in non_location_hard_exclusions
        and prior_exclusion != "location_unknown"
    ):
        incident.map_eligible = False
        incident.map_exclusion_reason = cand_excl
    elif (
        not was_map_eligible
        and prior_exclusion in non_location_hard_exclusions
        and (cand_excl in non_location_hard_exclusions or getattr(candidate, "report_kind", "event") != "event")
    ):
        pass
    else:
        eligible, reason = evaluate_map_eligibility(
            incident_type=incident.incident_type,
            primary_region=incident.region,
            location_role=effective_location_role,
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
    last_collected_at: datetime | None = None

    for src in sources:
        if not src.is_enabled:
            continue
        active_sources += 1
        st = src.state
        last_succ = st.last_success_at if st else None
        if last_succ is not None and (last_collected_at is None or last_succ > last_collected_at):
            last_collected_at = last_succ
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
            "last_collected_at": last_collected_at.isoformat() if last_collected_at else None,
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


def _extract_incident_ai_fields(
    source_links: Sequence[IncidentSource],
) -> tuple[str | None, str | None, str | None, dict[str, Any] | None]:
    """Extract preferred AI classification metadata from linked `SourceRecord.normalized_payload` dicts."""
    best_payload: dict[str, Any] | None = None
    best_ai: dict[str, Any] | None = None
    for link in sorted(
        source_links,
        key=lambda l: ensure_utc(l.linked_at) or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    ):
        rec = getattr(link, "source_record", None)
        payload = getattr(rec, "normalized_payload", None)
        if not isinstance(payload, dict):
            continue
        ai_cls = payload.get("ai_classification")
        has_risk_domain = payload.get("risk_domain") is not None
        has_theater = payload.get("theater") is not None
        if isinstance(ai_cls, dict):
            if best_ai is None or ai_cls.get("is_active_risk") is True:
                best_payload = payload
                best_ai = ai_cls
                if ai_cls.get("is_active_risk") is True:
                    break
        elif best_payload is None and (has_risk_domain or has_theater):
            best_payload = payload

    if best_payload is None:
        return None, None, None, None

    ai_dict = best_ai if isinstance(best_ai, dict) else best_payload.get("ai_classification")
    risk_domain = best_payload.get("risk_domain") or (
        ai_dict.get("risk_domain") if isinstance(ai_dict, dict) else None
    )
    theater = best_payload.get("theater") or (
        ai_dict.get("theater") if isinstance(ai_dict, dict) else None
    )
    location_role = best_payload.get("location_role") or (
        ai_dict.get("location_role") if isinstance(ai_dict, dict) else None
    )
    return (
        str(risk_domain) if risk_domain is not None else None,
        str(theater) if theater is not None else None,
        str(location_role) if location_role is not None else None,
        dict(ai_dict) if isinstance(ai_dict, dict) else None,
    )


_INCIDENT_SEVERITY_RANK: dict[SeverityLevel, int] = {
    SeverityLevel.CRITICAL: 5,
    SeverityLevel.HIGH: 4,
    SeverityLevel.CAUTION: 3,
    SeverityLevel.LOW: 2,
    SeverityLevel.INFO: 1,
}


def encode_priority_cursor(sev_rank: int, event_dt: datetime, incident_id: int) -> str:
    """Encode a (severity_rank, event_or_observed_at, incident_id) tuple into an opaque cursor token."""
    utc_dt = ensure_utc(event_dt, field_name="cursor_dt")
    assert utc_dt is not None
    payload = f"{int(sev_rank)}|{utc_dt.isoformat()}|{int(incident_id)}"
    encoded = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")
    return f"ep:{encoded}"


def decode_priority_cursor(cursor_str: str) -> tuple[int, datetime, int]:
    """Decode an `ep:` event-priority cursor token into (sev_rank, dt, incident_id)."""
    try:
        if not cursor_str.startswith("ep:"):
            raise ValueError("Missing ep: prefix")
        raw = base64.urlsafe_b64decode(cursor_str[3:].encode("ascii")).decode("utf-8")
        rank_str, dt_str, id_str = raw.split("|", 2)
        dt = datetime.fromisoformat(dt_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(timezone.utc)
        return int(rank_str), dt, int(id_str)
    except Exception as exc:
        raise ValueError(f"Invalid priority cursor format: {cursor_str!r}") from exc


def _matches_scope(theater: str | None, region: str | None, scope: str) -> bool:
    """Filter an incident by normalized theater scope (`all`, `korea_impact`, `korea`, `global`)."""
    clean_scope = (scope or "all").strip().lower()
    if clean_scope == "all":
        return True

    eff_theater = (theater or "").strip().lower()
    if not eff_theater:
        from war_alarm.engine.rules import GLOBAL_STRATEGIC_REGIONS

        reg = (region or "").strip()
        eff_theater = "global" if reg in GLOBAL_STRATEGIC_REGIONS else "korea_peninsula"

    if clean_scope == "korea_impact":
        return eff_theater in ("korea_peninsula", "both")
    if clean_scope == "korea":
        return eff_theater == "korea_peninsula"
    if clean_scope == "global":
        return eff_theater in ("global", "both")
    return True


def _resolve_effective_incident_theater(
    stored_theater: str | None,
    region: str | None,
    *,
    title: str = "",
    summary: str | None = None,
    source_ids: Sequence[str] = (),
) -> str:
    """Resolve effective incident theater from stored metadata, region, source provenance, and text.

    Corrects legacy overseas records that falsely matched Korean context via timezone strings
    ('한국시간') or foreign defense ministry prefixes ('러시아 국방부', '사우디 국방부'), or unlocated
    international/kr-yonhap-intl articles that defaulted to 'korea_peninsula'.

    Pure function of its arguments and static tables, so it is memoized (T30): the map, tension and country-risk
    endpoints call it once per stored incident on every request.
    """
    return _resolve_effective_incident_theater_cached(
        stored_theater, region, title or "", summary, tuple(source_ids)
    )


@lru_cache(maxsize=16384)
def _resolve_effective_incident_theater_cached(
    stored_theater: str | None,
    region: str | None,
    title: str,
    summary: str | None,
    source_ids: tuple[str, ...],
) -> str:
    from war_alarm.engine.rules import (
        GLOBAL_NEWS_SOURCE_IDS,
        GLOBAL_STRATEGIC_REGIONS,
        INTERNATIONAL_SOURCE_PREFIX,
        _FOREIGN_MOD_NOISE_RE,
        _KST_TIMEZONE_NOISE_RE,
        has_korea_theater_context,
    )
    from war_alarm.pipeline.normalizer import RecordNormalizer

    clean_region = (region or "").strip() or None
    text = f"{title or ''}\n{summary or ''}".strip()
    inferred_overseas = (
        RecordNormalizer.extract_overseas_region(text)
        if clean_region is None and text
        else None
    )
    is_global_region = (clean_region in GLOBAL_STRATEGIC_REGIONS) or (
        clean_region is None and inferred_overseas is not None
    )
    is_intl_prefix = any((sid or "").startswith(INTERNATIONAL_SOURCE_PREFIX) for sid in source_ids)
    is_global_news_feed = any(sid in GLOBAL_NEWS_SOURCE_IDS for sid in source_ids)
    is_global_source = is_intl_prefix or is_global_news_feed
    real_kr_ctx = has_korea_theater_context(text) if text else False
    has_false_kr_noise = bool(
        text and (_KST_TIMEZONE_NOISE_RE.search(text) or _FOREIGN_MOD_NOISE_RE.search(text))
    )

    eff_stored = (stored_theater or "").strip().lower()
    if clean_region is not None and clean_region not in GLOBAL_STRATEGIC_REGIONS:
        return "both" if eff_stored == "both" else "korea_peninsula"

    if (is_global_region or is_global_source) and not real_kr_ctx:
        if eff_stored in ("", "korea_peninsula"):
            return "global"
        if eff_stored == "both" and (is_global_news_feed or has_false_kr_noise):
            return "global"
        # 발생지가 해외 전략 지역인데 본문에 한국 관련 맥락(한국·서울·South Korea 등)이 전혀 없으면,
        # AI가 'both'(한국 영향)로 판정했더라도 해외 사건으로 본다. 그렇지 않으면 이란·우크라이나 등
        # 순수 해외 분쟁이 '한반도' 범위 화면과 위험 지표 보드에 섞여 들어간다.
        if eff_stored == "both" and is_global_region:
            return "global"

    if eff_stored:
        return eff_stored
    return "global" if (is_global_region or is_global_source) else "korea_peninsula"


_DOMAIN_FILTER_ALIASES: dict[str, str] = {
    "war": "war_military",
    "war_military": "war_military",
    "war_geopolitics": "war_military",
    "military": "war_military",
    "cyber": "cyber_hacking",
    "cyber_hacking": "cyber_hacking",
    "cyber_security": "cyber_hacking",
    "finance": "financial_sanctions",
    "financial": "financial_sanctions",
    "financial_sanctions": "financial_sanctions",
    "finance_macro": "financial_sanctions",
    "disease": "disease_health",
    "disease_health": "disease_health",
    "health": "disease_health",
    "disaster": "disaster_safety",
    "disaster_safety": "disaster_safety",
    "civil": "civil_defense",
    "civil_defense": "civil_defense",
    "diplomatic": "diplomatic_general",
    "diplomatic_general": "diplomatic_general",
    "irrelevant": "diplomatic_general",
}


def _matches_region_filter(
    region_query: str,
    eff_region: str | None,
    title: str,
    summary: str | None,
) -> bool:
    """Match Live Incidents region filter across direct text, aliases, and parent provincial roots."""
    q = (region_query or "").strip()
    if not q:
        return True
    q_lower = q.lower()
    eff = (eff_region or "").strip()

    if eff and q_lower in eff.lower():
        return True
    if title and q_lower in title.lower():
        return True
    if summary and q_lower in summary.lower():
        return True

    from war_alarm.domain.coordinates import _BROAD_PROVINCIAL_REGIONS, get_gazetteer_entry
    from war_alarm.engine.rules import CANONICAL_ROOT_MAP
    from war_alarm.pipeline.normalizer import RecordNormalizer

    entry = get_gazetteer_entry(q)
    extracted_kr, _ = RecordNormalizer._extract_regions(q)
    extracted_ov = RecordNormalizer.extract_overseas_region(q)
    q_targets = {t for t in (q, entry.name if entry else None, extracted_kr, extracted_ov) if t}
    if eff and eff in q_targets:
        return True

    broad_queries = {
        t
        for t in q_targets
        if t in _BROAD_PROVINCIAL_REGIONS or CANONICAL_ROOT_MAP.get(t) == t
    }
    if eff and broad_queries:
        eff_root = CANONICAL_ROOT_MAP.get(eff, eff)
        if eff_root in broad_queries:
            return True

    return False


def _matches_domain_filter(
    domain_query: str,
    incident_type: str | None,
    title: str,
    summary: str | None,
    risk_domain: str | None,
) -> bool:
    """Match Live Incidents risk domain filter against catalog keys and pipeline domain aliases."""
    q = (domain_query or "").strip().lower()
    if not q or q == "all":
        return True
    canonical_key = _DOMAIN_FILTER_ALIASES.get(q, q)
    from war_alarm.web.router import classify_risk_domain

    domain_meta = classify_risk_domain(
        incident_type,
        title,
        summary,
        ai_risk_domain=risk_domain,
    )
    return domain_meta.get("key") == canonical_key


def _info_recovery_sql_clause(eligible_types: Sequence[str]) -> Any:
    """SQL twin of the Python guard that lets an ``info`` incident be re-scored in global scope (T27/T28).

    Only these rows can ever surface above ``info`` there, so a query that needs alert-grade incidents can filter in the
    database (``severity IN (...) OR <this>``) instead of hydrating every stored ``info`` row (~85 % of the table) just to
    discard it. Must stay equivalent to the ``report_kind``/``incident_type``/``map_eligible`` checks next to the
    ``evaluate_record_severity`` calls below.
    """
    return and_(
        Incident.severity == SeverityLevel.INFO,
        Incident.report_kind == "event",
        Incident.incident_type.in_(sorted(eligible_types)),
        or_(Incident.map_eligible.is_(True), Incident.map_exclusion_reason == "location_unknown"),
    )


def list_scoped_incident_severity_events(
    session: Session,
    *,
    scope: str = "korea_impact",
    since: datetime,
    until: datetime | None = None,
    severities: Sequence[SeverityLevel] | None = None,
) -> list[dict[str, Any]]:
    """Active/updated incidents since ``since`` with their effective severity, filtered to a dashboard scope.

    Shared by the safety score (`get_risk_baseline_telemetry`) and the T28 tension index so both count news the same
    way. ``until`` (optional) bounds both the event time and the first-observed time, for historical replays.

    ``severities`` (T30) limits the result to those *effective* severities and lets the database drop everything else
    before it is loaded (plus, in global scope, the ``info`` rows that can still be re-scored upward). ``None`` keeps the
    historical behaviour of returning every severity.
    """
    from war_alarm.config import get_settings
    from war_alarm.engine.rules import evaluate_record_severity

    scope_mode = (scope or "korea_impact").strip().lower()
    eligible_types = frozenset(get_settings().map_eligible_incident_types)
    event_expr = func.coalesce(Incident.event_time, Incident.last_observed_at)
    conds = [
        Incident.status.in_([IncidentStatus.ACTIVE, IncidentStatus.UPDATED]),
        event_expr >= since,
    ]
    if until is not None:
        conds.append(event_expr <= until)
        conds.append(Incident.first_observed_at <= until)
    wanted: frozenset[SeverityLevel] | None = None
    if severities is not None:
        wanted = frozenset(severities)
        sev_cond = Incident.severity.in_(sorted(wanted, key=lambda v: v.value))
        if scope_mode == "global":
            sev_cond = or_(sev_cond, _info_recovery_sql_clause(sorted(eligible_types)))
        conds.append(sev_cond)
    stmt = (
        select(Incident)
        .where(and_(*conds))
        .options(
            # theater resolution needs only the source id and the AI classification inside normalized_payload
            selectinload(Incident.source_links)
            .joinedload(IncidentSource.source_record)
            .load_only(SourceRecord.id, SourceRecord.source_id, SourceRecord.normalized_payload),
        )
    )
    rows = list(session.scalars(stmt).unique().all())

    out: list[dict[str, Any]] = []
    for inc in rows:
        _, stored_theater, _, _ = _extract_incident_ai_fields(inc.source_links)
        source_ids = [
            link.source_record.source_id
            for link in inc.source_links
            if link.source_record is not None and link.source_record.source_id
        ]
        eff_theater = _resolve_effective_incident_theater(
            stored_theater,
            inc.region,
            title=inc.representative_title,
            summary=inc.summary,
            source_ids=source_ids,
        )
        if scope_mode != "all" and not _matches_scope(eff_theater, inc.region, scope_mode):
            continue

        sev_enum = (
            inc.severity
            if isinstance(inc.severity, SeverityLevel)
            else SeverityLevel(str(inc.severity).lower())
        )
        if (
            scope_mode == "global"
            and sev_enum == SeverityLevel.INFO
            and getattr(inc, "report_kind", "event") == "event"
            and inc.incident_type in eligible_types
            and (
                getattr(inc, "map_eligible", False)
                or getattr(inc, "map_exclusion_reason", None) == "location_unknown"
            )
        ):
            recovered_sev, _, _ = evaluate_record_severity(
                f"{inc.representative_title}\n{inc.summary or ''}",
                base_incident_type=inc.incident_type,
                is_foreign_wire=False,
            )
            if recovered_sev != SeverityLevel.INFO:
                sev_enum = recovered_sev

        if wanted is not None and sev_enum not in wanted:
            continue
        sev_key = sev_enum.value
        out.append(
            {
                "id": inc.id,
                "title": inc.representative_title,
                "summary": inc.summary,
                "severity": sev_key,
                "incident_type": inc.incident_type,
                "region": inc.region,
                "event_at": ensure_utc(inc.event_time or inc.last_observed_at),
                "first_observed_at": ensure_utc(inc.first_observed_at),
            }
        )
    return out


def get_risk_baseline_telemetry(
    session: Session,
    *,
    window_hours: int = 72,
    scope: str = "korea_impact",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute full-stream safety score, 7-day rolling baseline comparison, and non-alert ratio."""
    now_utc = ensure_utc(now) if now else utc_now()
    assert now_utc is not None

    cutoff_7d = now_utc - timedelta(days=7)
    cutoff_win = now_utc - timedelta(hours=max(1, int(window_hours)))

    win_counts = {"critical": 0, "high": 0, "caution": 0, "low": 0, "info": 0}
    base_counts = {"critical": 0, "high": 0, "caution": 0, "low": 0, "info": 0}

    for item in list_scoped_incident_severity_events(session, scope=scope, since=cutoff_7d):
        sev_key = item["severity"]
        if sev_key not in base_counts:
            sev_key = "info"
        base_counts[sev_key] += 1

        ev_dt = item["event_at"]
        if ev_dt is not None and ev_dt >= cutoff_win:
            win_counts[sev_key] += 1

    all_window_total = sum(win_counts.values())
    all_7d_total = sum(base_counts.values())
    normal_or_info_count = win_counts["info"] + win_counts["low"] + win_counts["caution"]
    normal_traffic_pct = (
        round((normal_or_info_count / all_window_total) * 100.0, 1)
        if all_window_total > 0
        else 100.0
    )

    # 수집 커버리지 보정:
    # - win_counts는 event_time >= now - window_hours 기준이므로 window_days도 window_hours/24.0으로 일치시킨다.
    # - 7일 누적 평균(baseline_days=7.0)은 실제 수집 커버리지(first_observed_at 기준)가 3일 미만이면
    #   RSS 스냅샷 일부만 들어와 편차가 과도해지므로 score_confidence로 신뢰도를 별도 표기한다.
    earliest_observed = ensure_utc(session.scalar(select(func.min(Incident.first_observed_at))))
    coverage_hours = (
        max(0.0, (now_utc - earliest_observed).total_seconds() / 3600.0)
        if earliest_observed is not None
        else 0.0
    )
    window_days = max(1.0, float(window_hours) / 24.0)
    baseline_days = 7.0

    win_risk_points = (
        win_counts["critical"] * 25.0
        + win_counts["high"] * 8.0
        + win_counts["caution"] * 1.0
    )
    avg_7d_risk_points = (
        base_counts["critical"] * 25.0
        + base_counts["high"] * 8.0
        + base_counts["caution"] * 1.0
    )
    win_daily_points = win_risk_points / window_days
    avg_7d_daily_points = avg_7d_risk_points / baseline_days

    safety_score = round(100.0 * (60.0 / (60.0 + win_daily_points)), 1)
    avg_7d_safety_score = round(100.0 * (60.0 / (60.0 + avg_7d_daily_points)), 1)

    # 신뢰도: 기준선 커버리지(일)와 경보급 표본 수로 판정한다.
    alert_7d_total = base_counts["critical"] + base_counts["high"] + base_counts["caution"]
    coverage_days = coverage_hours / 24.0
    if coverage_days >= 7.0 and alert_7d_total >= 30:
        confidence = "high"
    elif coverage_days >= 3.0 and alert_7d_total >= 10:
        confidence = "medium"
    else:
        confidence = "low"

    return {
        "all_window_total": all_window_total,
        "all_7d_total": all_7d_total,
        "normal_or_info_count": normal_or_info_count,
        "info_count": win_counts["info"],
        "normal_traffic_pct": normal_traffic_pct,
        "safety_score": safety_score,
        "avg_7d_daily_risk_points": round(avg_7d_daily_points, 2),
        "window_daily_risk_points": round(win_daily_points, 2),
        "avg_7d_safety_score": avg_7d_safety_score,
        "window_severity_counts": win_counts,
        "baseline_7d_severity_counts": base_counts,
        "coverage_days": round(coverage_days, 1),
        "baseline_days": round(baseline_days, 1),
        "alert_7d_total": alert_7d_total,
        "score_confidence": confidence,
    }


def list_incidents_paginated(
    session: Session,
    *,
    severity: list[SeverityLevel] | None = None,
    verification: list[VerificationStatus] | None = None,
    action: list[AssessmentAction] | None = None,
    region: str | None = None,
    domain: str | None = None,
    status: list[IncidentStatus] | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    window_hours: int | None = None,
    exclude_info: bool = False,
    exclude_low: bool = False,
    scope: str | None = None,
    sort: str = "observed",
    cursor: str | None = None,
    limit: int = 20,
) -> tuple[list[dict[str, Any]], str | None, bool]:
    """Retrieve filtered incidents with Keyset Cursor Pagination and latest action (T07, T15)."""
    from war_alarm.config import get_settings
    from war_alarm.engine.rules import evaluate_record_severity
    from war_alarm.pipeline.normalizer import RecordNormalizer

    fetch_limit = min(max(1, limit), 100)
    scope_mode = (scope or "").strip().lower() or None
    if scope_mode == "all":
        scope_mode = None
    region_query = (region or "").strip() or None
    domain_query = (domain or "").strip() or None
    eligible_types = frozenset(get_settings().map_eligible_incident_types)

    effective_sort = (
        "event_priority"
        if (sort == "event_priority" or (cursor and cursor.startswith("ep:")))
        else "observed"
    )

    sev_rank_expr = case(
        (Incident.severity == SeverityLevel.CRITICAL, 5),
        (Incident.severity == SeverityLevel.HIGH, 4),
        (Incident.severity == SeverityLevel.CAUTION, 3),
        (Incident.severity == SeverityLevel.LOW, 2),
        else_=1,
    )
    event_order_expr = func.coalesce(Incident.event_time, Incident.last_observed_at)

    # Filters
    base_filters = []
    if severity:
        if scope_mode == "global" and SeverityLevel.INFO not in severity:
            base_filters.append(
                Incident.severity.in_(list(dict.fromkeys([*severity, SeverityLevel.INFO])))
            )
        else:
            base_filters.append(Incident.severity.in_(severity))
    elif exclude_info or exclude_low:
        allowed_sevs = [SeverityLevel.CRITICAL, SeverityLevel.HIGH, SeverityLevel.CAUTION]
        if not exclude_low:
            allowed_sevs.append(SeverityLevel.LOW)
        if scope_mode == "global" or not exclude_info:
            allowed_sevs.append(SeverityLevel.INFO)
        base_filters.append(Incident.severity.in_(allowed_sevs))
    if verification:
        base_filters.append(Incident.verification_status.in_(verification))
    if status:
        base_filters.append(Incident.status.in_(status))
    else:
        # Default status filter: ACTIVE and UPDATED
        base_filters.append(Incident.status.in_([IncidentStatus.ACTIVE, IncidentStatus.UPDATED]))

    if window_hours is not None and window_hours > 0:
        window_cutoff = utc_now() - timedelta(hours=int(window_hours))
        base_filters.append(event_order_expr >= window_cutoff)
    if since:
        since_utc = ensure_utc(since)
        if since_utc:
            base_filters.append(Incident.last_observed_at >= since_utc)
    if until:
        until_utc = ensure_utc(until)
        if until_utc:
            base_filters.append(Incident.last_observed_at <= until_utc)

    # Filter by action if specified (requires subquery / correlation on EventAssessment)
    if action:
        # Latest assessment action match
        latest_assessment_subq = (
            select(EventAssessment.incident_id)
            .where(EventAssessment.action.in_(action))
            .distinct()
        )
        base_filters.append(Incident.id.in_(latest_assessment_subq))

    def _build_cursor_condition(active_cursor: str | None):
        if not active_cursor:
            return None
        if effective_sort == "event_priority":
            c_rank, c_dt, c_id = decode_priority_cursor(active_cursor)
            return or_(
                sev_rank_expr < c_rank,
                and_(sev_rank_expr == c_rank, event_order_expr < c_dt),
                and_(sev_rank_expr == c_rank, event_order_expr == c_dt, Incident.id < c_id),
            )
        cursor_dt, cursor_id = decode_incident_cursor(active_cursor)
        return or_(
            Incident.last_observed_at < cursor_dt,
            and_(
                Incident.last_observed_at == cursor_dt,
                Incident.id < cursor_id,
            ),
        )

    def _encode_row_cursor(row: Incident) -> str:
        if effective_sort == "event_priority":
            r_rank = _INCIDENT_SEVERITY_RANK.get(row.severity, 1)
            r_dt = row.event_time if row.event_time is not None else row.last_observed_at
            return encode_priority_cursor(r_rank, r_dt, row.id)
        return encode_incident_cursor(row.last_observed_at, row.id)

    chunk_size = (
        (fetch_limit + 1)
        if (scope_mode is None and not region_query and not domain_query)
        else max(fetch_limit * 4, 80)
    )
    matched_entries: list[
        tuple[Incident, str | None, str | None, str | None, dict[str, Any] | None, str | None, SeverityLevel]
    ] = []
    active_cursor = cursor

    while len(matched_entries) <= fetch_limit:
        chunk_filters = list(base_filters)
        cursor_cond = _build_cursor_condition(active_cursor)
        if cursor_cond is not None:
            chunk_filters.append(cursor_cond)

        stmt = select(Incident)
        if chunk_filters:
            stmt = stmt.where(and_(*chunk_filters))

        if effective_sort == "event_priority":
            stmt = stmt.order_by(sev_rank_expr.desc(), event_order_expr.desc(), Incident.id.desc())
        else:
            stmt = stmt.order_by(Incident.last_observed_at.desc(), Incident.id.desc())

        # Pre-fetch assessments and source_links/source_record payloads without N+1
        stmt = stmt.options(
            selectinload(Incident.assessments),
            selectinload(Incident.source_links).joinedload(IncidentSource.source_record),
        ).limit(chunk_size)

        batch = list(session.scalars(stmt).unique().all())
        if not batch:
            break

        for inc in batch:
            risk_domain, theater, location_role, ai_cls = _extract_incident_ai_fields(inc.source_links)
            source_ids = [
                link.source_record.source_id
                for link in inc.source_links
                if link.source_record is not None and link.source_record.source_id
            ]
            eff_theater = _resolve_effective_incident_theater(
                theater,
                inc.region,
                title=inc.representative_title,
                summary=inc.summary,
                source_ids=source_ids,
            )
            if scope_mode is not None and not _matches_scope(eff_theater, inc.region, scope_mode):
                continue

            eff_severity = (
                inc.severity
                if isinstance(inc.severity, SeverityLevel)
                else SeverityLevel(str(inc.severity).lower())
            )
            if (
                scope_mode == "global"
                and eff_severity == SeverityLevel.INFO
                and (exclude_info or (severity and SeverityLevel.INFO not in severity))
                and getattr(inc, "report_kind", "event") == "event"
                and inc.incident_type in eligible_types
                and (
                    getattr(inc, "map_eligible", False)
                    or getattr(inc, "map_exclusion_reason", None) == "location_unknown"
                )
            ):
                recovered_sev, _, _ = evaluate_record_severity(
                    f"{inc.representative_title}\n{inc.summary or ''}",
                    base_incident_type=inc.incident_type,
                    is_foreign_wire=False,
                )
                if recovered_sev != SeverityLevel.INFO:
                    eff_severity = recovered_sev

            if severity and eff_severity not in severity:
                continue
            if exclude_info and not severity and eff_severity == SeverityLevel.INFO:
                continue
            if exclude_low and not severity and eff_severity == SeverityLevel.LOW:
                continue

            eff_region = inc.region
            if not eff_region and inc.incident_type in eligible_types:
                eff_region = RecordNormalizer.extract_overseas_region(
                    f"{inc.representative_title}\n{inc.summary or ''}".strip()
                )

            if region_query and not _matches_region_filter(
                region_query, eff_region, inc.representative_title, inc.summary
            ):
                continue
            if domain_query and not _matches_domain_filter(
                domain_query, inc.incident_type, inc.representative_title, inc.summary, risk_domain
            ):
                continue

            matched_entries.append(
                (inc, risk_domain, eff_theater, location_role, ai_cls, eff_region, eff_severity)
            )
            if len(matched_entries) > fetch_limit:
                break

        if len(batch) < chunk_size:
            break
        active_cursor = _encode_row_cursor(batch[-1])

    has_more = len(matched_entries) > fetch_limit
    entries_to_return = matched_entries[:fetch_limit]

    next_cursor = None
    if has_more and entries_to_return:
        next_cursor = _encode_row_cursor(entries_to_return[-1][0])

    results = []
    for inc, risk_domain, theater, location_role, ai_cls, eff_region, eff_severity in entries_to_return:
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
                "region": eff_region,
                "risk_domain": risk_domain,
                "theater": theater,
                "location_role": location_role,
                "ai_classification": ai_cls,
                "severity": eff_severity,
                "report_kind": inc.report_kind,
                "verification_status": inc.verification_status,
                "status": inc.status,
                "first_observed_at": inc.first_observed_at.isoformat(),
                "last_observed_at": inc.last_observed_at.isoformat(),
                "event_time": inc.event_time.isoformat() if inc.event_time else None,
                "sources_count": len(inc.source_links),
                "latest_action": latest_action,
                "correction_note": inc.correction_note,
                "corrected_at": inc.corrected_at.isoformat() if inc.corrected_at else None,
                "correction_kind": inc.correction_kind if inc.corrected_at else None,
                "created_at": inc.created_at.isoformat(),
                "updated_at": inc.updated_at.isoformat(),
            }
        )

    return results, next_cursor, has_more


def list_group_candidate_items(
    session: Session,
    incident_id: int,
    *,
    window_hours: int = 36,
    limit: int = 300,
) -> list[dict[str, Any]]:
    """Feed-shaped dicts for `incident_id` and every located ACTIVE/UPDATED incident within `window_hours` of it (T20 Step 3).

    Used by the detail page to find "the other reports of the same story" with the SAME grouping rule the feed uses
    (`web.display.same_incident_group`); read-only, no DB change.
    """
    target = session.get(Incident, incident_id)
    if target is None:
        return []
    center = ensure_utc(target.event_time or target.last_observed_at)
    assert center is not None
    event_order_expr = func.coalesce(Incident.event_time, Incident.last_observed_at)
    rows = session.scalars(
        select(Incident)
        .where(
            Incident.status.in_([IncidentStatus.ACTIVE, IncidentStatus.UPDATED]),
            Incident.region.is_not(None),
            event_order_expr >= center - timedelta(hours=window_hours),
            event_order_expr <= center + timedelta(hours=window_hours),
        )
        .options(selectinload(Incident.source_links).joinedload(IncidentSource.source_record))
        .order_by(event_order_expr.desc(), Incident.id.desc())
        .limit(limit)
    ).unique().all()
    if all(row.id != target.id for row in rows):
        rows = [target, *rows]
    items: list[dict[str, Any]] = []
    for inc in rows:
        risk_domain, theater, _, ai_cls = _extract_incident_ai_fields(inc.source_links)
        items.append(
            {
                "id": inc.id,
                "representative_title": inc.representative_title,
                "summary": inc.summary,
                "incident_type": inc.incident_type,
                "region": inc.region,
                "risk_domain": risk_domain,
                "theater": theater,
                "ai_classification": ai_cls,
                "severity": inc.severity,
                "report_kind": inc.report_kind,
                "verification_status": inc.verification_status,
                "event_time": inc.event_time.isoformat() if inc.event_time else None,
                "last_observed_at": inc.last_observed_at.isoformat(),
                "sources_count": len(inc.source_links),
                "correction_note": inc.correction_note,
                "corrected_at": inc.corrected_at.isoformat() if inc.corrected_at else None,
                "correction_kind": inc.correction_kind if inc.corrected_at else None,
            }
        )
    return items


def list_corrected_incident_ids(session: Session, *, window_hours: int = 168, limit: int = 500) -> list[int]:
    """IDs of recently observed incidents whose event was denied (dims their map markers; T19 Step 4, T21 Step 0).

    An alert-text correction (`alert_misfire`) does not dim the marker: the event itself was real."""
    since = utc_now() - timedelta(hours=window_hours)
    return [
        int(row)
        for row in session.scalars(
            select(Incident.id)
            .where(
                Incident.corrected_at.is_not(None),
                or_(Incident.correction_kind.is_(None), Incident.correction_kind != CORRECTION_KIND_ALERT_MISFIRE),
                Incident.last_observed_at >= since,
            )
            .order_by(Incident.id.desc())
            .limit(limit)
        ).all()
    ]


def get_incident_overview_counts(session: Session) -> dict[str, int]:
    """Return high-level active incident breakdown counts for the operator admin console."""
    active_statuses = [IncidentStatus.ACTIVE, IncidentStatus.UPDATED]
    rows = session.execute(
        select(Incident.severity, Incident.map_eligible, func.count(Incident.id))
        .where(Incident.status.in_(active_statuses))
        .group_by(Incident.severity, Incident.map_eligible)
    ).all()
    total_active = 0
    alert_grade_count = 0
    info_count = 0
    map_eligible_count = 0
    for sev, map_elig, cnt in rows:
        count_val = int(cnt or 0)
        total_active += count_val
        if sev in (SeverityLevel.CRITICAL, SeverityLevel.HIGH, SeverityLevel.CAUTION):
            alert_grade_count += count_val
        else:
            info_count += count_val
        if map_elig:
            map_eligible_count += count_val
    return {
        "total_active": total_active,
        "alert_grade_count": alert_grade_count,
        "info_count": info_count,
        "map_eligible_count": map_eligible_count,
    }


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
        payload = rec.normalized_payload if (rec and isinstance(rec.normalized_payload, dict)) else {}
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
                "risk_domain": payload.get("risk_domain"),
                "theater": payload.get("theater"),
                "location_role": payload.get("location_role"),
            }
        )

    risk_domain, theater, location_role, ai_cls = _extract_incident_ai_fields(incident.source_links)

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
        "risk_domain": risk_domain,
        "theater": theater,
        "location_role": location_role,
        "ai_classification": ai_cls,
        "severity": incident.severity,
        "verification_status": incident.verification_status,
        "status": incident.status,
        "first_observed_at": incident.first_observed_at.isoformat(),
        "last_observed_at": incident.last_observed_at.isoformat(),
        "event_time": incident.event_time.isoformat() if incident.event_time else None,
        "correction_note": incident.correction_note,
        "corrected_at": incident.corrected_at.isoformat() if incident.corrected_at else None,
        "correction_kind": incident.correction_kind if incident.corrected_at else None,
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
    # ``source_links`` has no ORDER BY, so its order follows whatever plan the database picked. Fix the order here (oldest
    # first, the same key the cluster merge uses, plus source/url as tie-breaks) so a response never reshuffles (T30).
    member_articles.sort(
        key=lambda a: (
            a.get("published_at") is None,
            a.get("published_at") or "",
            a.get("title") or "",
            a.get("source_id") or "",
            a.get("url") or "",
        )
    )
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

    risk_domain, _, _, _ = _extract_incident_ai_fields(incident.source_links)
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
        risk_domain=risk_domain,
        articles=member_articles,
    )


def _hub_standin_needs_review(region: str | None, source_links: Sequence[IncidentSource]) -> bool:
    """T27 Step 9: a global-hub marker is a country-level stand-in when every AI-reported event location is more
    specific than the hub and not grounded in the gazetteer; the marker is then shown as unverified."""
    from war_alarm.pipeline.normalizer import overseas_hub_standin_conflict

    locations: list[str] = []
    for link in source_links:
        rec = getattr(link, "source_record", None)
        payload = getattr(rec, "normalized_payload", None)
        ai_cls = payload.get("ai_classification") if isinstance(payload, dict) else None
        loc = ai_cls.get("event_location") if isinstance(ai_cls, dict) else None
        if isinstance(loc, str) and loc.strip():
            locations.append(loc)
    return bool(locations) and all(overseas_hub_standin_conflict(region, loc) for loc in locations)


def query_clustered_map_incidents_and_unlocated(
    session: Session,
    since_utc: datetime | None = None,
    severities: Sequence[SeverityLevel | str] | None = None,
    *,
    include_resolved: bool = False,
    now: datetime | None = None,
    scope: str | None = None,
) -> tuple[list[MapIncidentRecord], list[MapIncidentRecord]]:
    """Query active incidents within the 7-day retention window, apply B'-3 / B''-1 event clustering,
    and return `(located_map_incidents, unlocated_event_clusters)` (B'-3, B'-5, B'-6, B''-4).
    """
    from war_alarm.config import get_settings
    from war_alarm.domain.coordinates import resolve_coordinate_details
    from war_alarm.engine.rules import evaluate_record_severity
    from war_alarm.pipeline.clustering import EventClusterer
    from war_alarm.pipeline.normalizer import RecordNormalizer, truncate_summary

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

    scope_mode = scope.strip().lower() if scope and scope.strip().lower() != "all" else None
    include_info_out_of_theater = (
        scope_mode == "global" and SeverityLevel.INFO not in resolved_severities
    )
    eligible_types_for_query = get_settings().map_eligible_incident_types

    # T30: global scope also needs ``info`` rows, but only the few that can be re-scored upward (see the recovery guard
    # in the loop below). Filtering them in SQL avoids hydrating ~85 % of the table just to throw it away.
    severity_cond = Incident.severity.in_(resolved_severities)
    if include_info_out_of_theater:
        severity_cond = or_(severity_cond, _info_recovery_sql_clause(sorted(eligible_types_for_query)))
    filters = [
        Incident.event_time.is_not(None),
        Incident.event_time >= cutoff_utc,
        severity_cond,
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
    eligible_types = frozenset(settings.map_eligible_incident_types)
    clusterer = EventClusterer(
        anchor_window_hours=settings.cluster_anchor_window_hours,
        title_window_hours=settings.cluster_title_window_hours,
        region_window_hours=settings.cluster_region_window_hours,
        cross_source_window_hours=settings.cluster_cross_source_window_hours,
        title_ngram_threshold=settings.cluster_title_ngram_threshold,
        near_miss_threshold=settings.cluster_near_miss_threshold,
        eligible_types=eligible_types,
    )

    resolved_sev_set = set(resolved_severities)
    members = []
    standin_review_ids: set[int] = set()
    for inc in incidents:
        _, stored_theater, _, _ = _extract_incident_ai_fields(inc.source_links)
        source_ids = [
            link.source_record.source_id
            for link in inc.source_links
            if link.source_record is not None and link.source_record.source_id
        ]
        eff_theater = _resolve_effective_incident_theater(
            stored_theater,
            inc.region,
            title=inc.representative_title,
            summary=inc.summary,
            source_ids=source_ids,
        )
        if scope_mode is not None and not _matches_scope(eff_theater, inc.region, scope_mode):
            continue
        if _hub_standin_needs_review(inc.region, inc.source_links):
            standin_review_ids.add(int(inc.id))

        inc_sev = (
            inc.severity
            if isinstance(inc.severity, SeverityLevel)
            else SeverityLevel(str(inc.severity).lower())
        )
        override_sev: SeverityLevel | None = None
        if inc_sev not in resolved_sev_set:
            if (
                include_info_out_of_theater
                and getattr(inc, "report_kind", "event") == "event"
                and inc.incident_type in eligible_types
                and (
                    getattr(inc, "map_eligible", False)
                    or getattr(inc, "map_exclusion_reason", None) == "location_unknown"
                )
            ):
                recovered_sev, _, _ = evaluate_record_severity(
                    f"{inc.representative_title}\n{inc.summary or ''}",
                    base_incident_type=inc.incident_type,
                    is_foreign_wire=False,
                )
                if recovered_sev in resolved_sev_set:
                    override_sev = recovered_sev
            if override_sev is None:
                continue

        member = _incident_to_cluster_member(inc)
        if override_sev is not None:
            member.severity = override_sev.value
            for art in member.articles:
                art["severity"] = override_sev.value
        elif (
            inc_sev in (SeverityLevel.LOW, SeverityLevel.INFO)
            and inc_sev in resolved_sev_set
            and member.report_kind == "other"
            and member.map_exclusion_reason not in (
                "historical_event",
                "ai_excluded_historical",
                "digest_article",
                "stale_article",
                "published_at_missing",
            )
        ):
            member.report_kind = "event"
        members.append(member)

    if not members:
        return [], []

    clusters = clusterer.cluster_members(members)
    # Sort clusters by anchor_timestamp / event_time DESC, cluster_id DESC
    clusters.sort(key=lambda c: (c.anchor_timestamp or c.last_observed_at, c.cluster_id), reverse=True)

    seen_coords: set[tuple[float, float]] = set()
    located_results: list[MapIncidentRecord] = []
    unlocated_results: list[MapIncidentRecord] = []

    for cl in clusters:
        cl_ts = ensure_utc(cl.anchor_timestamp) if cl.anchor_timestamp is not None else None
        if cl_ts is not None and cl_ts < cutoff_utc:
            continue

        sev_enum = SeverityLevel(cl.severity.lower())
        ver_enum = VerificationStatus(cl.verification_status.lower())
        text_hint = f"{cl.representative_title} {cl.summary}".strip()

        resolved_region = cl.region
        is_located_candidate = bool(cl.map_eligible and resolved_region)
        promoted_from_unlocated = False
        if (
            not is_located_candidate
            and sev_enum in resolved_sev_set
            and sev_enum in (SeverityLevel.LOW, SeverityLevel.INFO)
            and cl.map_exclusion_reason not in (
                "historical_event",
                "ai_excluded_historical",
                "digest_article",
                "stale_article",
                "published_at_missing",
            )
        ):
            if not resolved_region:
                extracted_reg, _ = RecordNormalizer._extract_regions(text_hint)
                if extracted_reg:
                    resolved_region = extracted_reg
                elif scope_mode in (None, "global"):
                    resolved_region = RecordNormalizer.extract_overseas_region(text_hint)
            if resolved_region and (
                scope_mode is None or _matches_scope(None, resolved_region, scope_mode)
            ):
                is_located_candidate = True
                promoted_from_unlocated = True
        if (
            not is_located_candidate
            and cl.map_exclusion_reason == "location_unknown"
            and cl.report_kind == "event"
            and cl.incident_type in eligible_types
        ):
            inferred_overseas = RecordNormalizer.extract_overseas_region(text_hint)
            if inferred_overseas is not None:
                if scope_mode is None or _matches_scope("global", inferred_overseas, scope_mode):
                    resolved_region = inferred_overseas
                    is_located_candidate = True
                    promoted_from_unlocated = True

        if is_located_candidate and resolved_region:
            details = resolve_coordinate_details(
                resolved_region,
                text_hint=text_hint,
                fallback_to_default=False,
            )
            if details is not None:
                lat, lon, precision, needs_review, coord_source = details
                if (lat, lon) in seen_coords:
                    jittered = resolve_coordinate_details(
                        resolved_region,
                        text_hint=text_hint,
                        jitter_seed=cl.cluster_id,
                        fallback_to_default=False,
                    )
                    if jittered is not None:
                        lat, lon, precision, needs_review, coord_source = jittered
                if cl.cluster_id in standin_review_ids:
                    needs_review = True  # T27: hub is only a country-level stand-in for the AI-named place
                seen_coords.add((lat, lon))

                located_results.append(
                    MapIncidentRecord(
                        incident_id=cl.cluster_id,
                        title=cl.representative_title,
                        incident_type=cl.incident_type,
                        risk_domain=getattr(cl, "risk_domain", None),
                        severity=sev_enum.value,
                        severity_label=sev_enum.value.upper(),
                        verification_status=ver_enum.value,
                        verification_label=VERIFICATION_LABELS_KO.get(ver_enum, "미검증"),
                        region=resolved_region,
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
                continue
            if not promoted_from_unlocated:
                continue

        if cl.map_exclusion_reason == "location_unknown":
            unlocated_results.append(
                MapIncidentRecord(
                    incident_id=cl.cluster_id,
                    title=cl.representative_title,
                    incident_type=cl.incident_type,
                    risk_domain=getattr(cl, "risk_domain", None),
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
    scope: str | None = None,
) -> list[MapIncidentRecord]:
    """Query active alert-grade incidents within the 7-day retention window for map visualization (T13, B'-3)."""
    located, _ = query_clustered_map_incidents_and_unlocated(
        session,
        since_utc=since_utc,
        severities=severities,
        include_resolved=include_resolved,
        now=now,
        scope=scope,
    )
    return located


def list_unlocated_map_events(
    session: Session,
    since_utc: datetime | None = None,
    severities: Sequence[SeverityLevel | str] | None = None,
    *,
    include_resolved: bool = False,
    now: datetime | None = None,
    scope: str | None = None,
) -> list[MapIncidentRecord]:
    """Query active security event clusters lacking a specific location ('location_unknown', B'-6)."""
    _, unlocated = query_clustered_map_incidents_and_unlocated(
        session,
        since_utc=since_utc,
        severities=severities,
        include_resolved=include_resolved,
        now=now,
        scope=scope,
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
                scope: str | None = None,
            ) -> list[MapIncidentRecord]:
                assert instance.session is not None
                return list_active_map_incidents(
                    instance.session,
                    since_utc=since_utc,
                    severities=severities,
                    include_resolved=include_resolved,
                    now=now,
                    scope=scope,
                )

            return _bound

        def _unbound(
            session: Session,
            since_utc: datetime | None = None,
            severities: Sequence[SeverityLevel | str] | None = None,
            *,
            include_resolved: bool = False,
            now: datetime | None = None,
            scope: str | None = None,
        ) -> list[MapIncidentRecord]:
            return list_active_map_incidents(
                session,
                since_utc=since_utc,
                severities=severities,
                include_resolved=include_resolved,
                now=now,
                scope=scope,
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
        scope: str | None = None,
    ) -> tuple[list[MapIncidentRecord], list[MapIncidentRecord]]:
        assert self.session is not None
        return query_clustered_map_incidents_and_unlocated(
            self.session,
            since_utc=since_utc,
            severities=severities,
            include_resolved=include_resolved,
            now=now,
            scope=scope,
        )


def _reconcile_recalculated_incident_severity(
    inc: Incident,
    best_cand: NormalizedIncidentCandidate,
) -> None:
    """Downgrade stale CAUTION/HIGH severity on localized fires, minor livestock fires, or routine weather advisories during recalculation."""
    from war_alarm.engine.evaluator import _is_localized_building_fire_without_escalation
    from war_alarm.engine.rules import (
        evaluate_record_severity,
        is_minor_property_or_livestock_fire,
    )

    combined = f"{inc.representative_title}\n{inc.summary or ''}"
    if (
        inc.incident_type in ("major_fire", "general_alert")
        and inc.severity in (SeverityLevel.CAUTION, SeverityLevel.HIGH)
        and is_minor_property_or_livestock_fire(combined)
    ):
        re_sev, _, _ = evaluate_record_severity(
            combined,
            base_incident_type="major_fire",
            source_id=best_cand.source_id,
            regions=best_cand.regions,
        )
        if re_sev == SeverityLevel.LOW:
            inc.severity = SeverityLevel.LOW
            return
    if inc.incident_type == "major_fire" and inc.severity == SeverityLevel.HIGH and _is_localized_building_fire_without_escalation(best_cand):
        inc.severity = SeverityLevel.CAUTION
    elif inc.incident_type == "natural_disaster" and inc.severity == SeverityLevel.CAUTION:
        re_sev, _, _ = evaluate_record_severity(
            combined,
            base_incident_type=inc.incident_type,
            source_id=best_cand.source_id,
            regions=best_cand.regions,
        )
        if re_sev == SeverityLevel.LOW:
            inc.severity = SeverityLevel.LOW
    elif inc.incident_type == "cyber_attack" and inc.severity in (
        SeverityLevel.INFO,
        SeverityLevel.LOW,
        SeverityLevel.CAUTION,
    ):
        re_sev, _, _ = evaluate_record_severity(
            combined,
            base_incident_type="cyber_attack",
            source_id=best_cand.source_id,
            regions=best_cand.regions,
        )
        if _INCIDENT_SEVERITY_RANK.get(re_sev, 1) > _INCIDENT_SEVERITY_RANK.get(inc.severity, 1):
            inc.severity = re_sev
            return

    has_active_ai = (
        isinstance(best_cand.ai_classification, dict)
        and best_cand.ai_classification.get("is_active_risk") is True
    )
    if not has_active_ai and inc.severity in (
        SeverityLevel.CAUTION,
        SeverityLevel.HIGH,
        SeverityLevel.CRITICAL,
    ):
        re_sev, _, _ = evaluate_record_severity(
            best_cand.content_text or combined,
            base_incident_type=inc.incident_type,
            source_id=best_cand.source_id,
            regions=best_cand.regions,
        )
        if _INCIDENT_SEVERITY_RANK.get(
            re_sev, 1
        ) < _INCIDENT_SEVERITY_RANK.get(inc.severity, 3):
            inc.severity = re_sev


def recalculate_map_eligibility(
    session: Session,
    *,
    classifier_chain: Any | None = None,
    max_article_age_hours: int | None = None,
) -> dict[str, int]:
    """Re-evaluate `incident_type`, `region`, `report_kind`, `map_eligible`, and `map_exclusion_reason` for existing DB records (B-3, B'-5, B'-6, T14-3).

    When `classifier_chain` is provided (`cli.py incidents recalculate-map --use-llm`), classifies
    linked `SourceRecord` rows individually so per-article provenance and location evidence are
    preserved, updates each record's own `normalized_payload`, and aggregates incident-level
    eligibility across its linked records (with direct classification fallback only for orphan
    incidents that have no linked source records).
    """
    from war_alarm.pipeline.base import NormalizedIncidentCandidate
    from war_alarm.pipeline.classifier import (
        ArticleClassificationInput,
        ArticleClassificationResult,
        apply_ai_classification,
        should_classify_candidate,
    )
    from war_alarm.pipeline.normalizer import (
        MAP_ELIGIBLE_INCIDENT_TYPES,
        RecordNormalizer,
        classify_report_kind,
        clean_and_normalize_text,
        evaluate_map_eligibility,
        infer_location_role,
        is_digest_article,
        is_historical_or_memorial_article,
        is_individual_accident_or_routine_inspection,
        is_non_security_lifestyle_article,
        strip_boilerplate_sections,
        strip_dateline,
    )

    normalizer = RecordNormalizer()
    active_roles = ("occurred_at", "targeted", "affected")
    hard_exclusions = frozenset(
        {
            "digest_article",
            "historical_event",
            "non_security_lifestyle",
            "individual_accident",
            "ai_excluded_historical",
            "ai_excluded_non_risk",
        }
    )

    def _build_baseline_candidate(
        *,
        record_id: int,
        source_id: str,
        raw_title: str | None,
        raw_body: str | None,
        published_at: datetime | None,
        observed_at: datetime | None,
        event_time: datetime | None,
        source_obj: Source | None = None,
    ) -> tuple[NormalizedIncidentCandidate, str]:
        norm_title = clean_and_normalize_text(raw_title or "")
        norm_body = strip_boilerplate_sections(clean_and_normalize_text(raw_body or ""))
        clean_title, title_dl = strip_dateline(norm_title)
        clean_body, body_dl = strip_dateline(norm_body)
        dl_loc = body_dl or title_dl
        raw_text = f"{clean_title}\n\n{clean_body}".strip() if clean_body else clean_title
        digest_flag = is_digest_article(clean_title)
        hist_flag = (not digest_flag) and is_historical_or_memorial_article(clean_title, clean_body)
        life_flag = (
            (not digest_flag)
            and (not hist_flag)
            and is_non_security_lifestyle_article(clean_title, clean_body)
        )
        ind_acc_flag = (
            (not digest_flag)
            and (not hist_flag)
            and (not life_flag)
            and is_individual_accident_or_routine_inspection(clean_title, clean_body)
        )
        matched_kws: list[str] = []
        if digest_flag:
            inc_type = "general_alert"
            primary_reg = None
            detected_regs: list[str] = []
            rep_kind: Any = "event"
            loc_role: Any = "none"
        elif hist_flag or life_flag or ind_acc_flag:
            inc_type = "general_alert"
            primary_reg = None
            detected_regs = []
            rep_kind = "other"
            loc_role = "none"
        else:
            inc_type, matched_kws = normalizer._classify_incident_and_keywords(raw_text)
            primary_reg, detected_regs, from_default = normalizer._extract_regions_detailed(
                raw_text,
                source=source_obj,
                incident_type=inc_type,
            )
            rep_kind = classify_report_kind(clean_title, clean_body)
            loc_role = infer_location_role(
                clean_title,
                clean_body,
                primary_reg,
                incident_type=inc_type,
                from_source_default=from_default,
            )

        if max_article_age_hours is not None:
            effective_age_hours: int | None = max_article_age_hours
            use_age_gate = True
        elif (
            published_at is not None
            and observed_at is not None
            and (ensure_utc(observed_at) - ensure_utc(published_at)) > timedelta(days=14)
        ):
            effective_age_hours = 24 * 14
            use_age_gate = True
        else:
            effective_age_hours = None
            use_age_gate = False

        eligible, reason = evaluate_map_eligibility(
            incident_type=inc_type,
            primary_region=primary_reg,
            dateline_location=dl_loc,
            location_role=loc_role,
            report_kind=rep_kind,
            is_digest=digest_flag,
            is_historical=hist_flag,
            is_lifestyle=life_flag,
            is_individual_accident=ind_acc_flag,
            published_at=published_at,
            event_time=event_time,
            observed_at=observed_at,
            max_article_age_hours=effective_age_hours,
            check_age_gate=use_age_gate,
        )
        risk_dom, theater_scope = normalizer._derive_deterministic_domain_and_theater(
            incident_type=inc_type,
            content_text=raw_text or (raw_title or ""),
            source_id=source_id,
            source=source_obj,
            detected_regions=detected_regs,
            is_historical=hist_flag,
            is_lifestyle=life_flag,
        )
        candidate = NormalizedIncidentCandidate(
            record_id=max(1, int(record_id)),
            source_id=source_id,
            title=clean_title or (raw_title or "Untitled Incident"),
            summary=clean_body or None,
            content_text=raw_text or (raw_title or "Untitled Incident"),
            published_at=published_at,
            observed_at=ensure_utc(observed_at) or utc_now(),
            event_time=ensure_utc(event_time),
            incident_type=inc_type,
            primary_region=primary_reg,
            regions=detected_regs,
            dateline_location=dl_loc,
            location_role=loc_role,
            report_kind=rep_kind,
            is_digest=digest_flag,
            risk_domain=risk_dom,
            theater=theater_scope,
            map_eligible=eligible,
            map_exclusion_reason=reason,
            keywords=matched_kws,
        )
        return candidate, clean_body[:220]

    stmt = (
        select(Incident)
        .options(
            selectinload(Incident.source_links)
            .joinedload(IncidentSource.source_record)
            .joinedload(SourceRecord.source)
        )
        .order_by(Incident.id.asc())
    )
    incidents = list(session.scalars(stmt).unique().all())
    eligible_count = 0
    excluded_count = 0
    ai_classified_count = 0

    if classifier_chain is None:
        def _persisted_ai_result(rec: SourceRecord) -> ArticleClassificationResult | None:
            payload = getattr(rec, "normalized_payload", None)
            if not isinstance(payload, dict):
                return None
            raw_ai = payload.get("ai_classification")
            if not isinstance(raw_ai, dict):
                return None
            try:
                return ArticleClassificationResult.model_validate({"id": rec.id, **raw_ai})
            except Exception:
                return None

        for inc in incidents:
            recs_for_inc = [
                link.source_record
                for link in sorted(
                    inc.source_links,
                    key=lambda item: (
                        ensure_utc(item.linked_at) or datetime.min.replace(tzinfo=timezone.utc),
                        item.id or 0,
                    ),
                )
                if getattr(link, "source_record", None) is not None
            ]
            if recs_for_inc:
                member_cands_offline: list[NormalizedIncidentCandidate] = []
                for rec in recs_for_inc:
                    rec_cand, _ = _build_baseline_candidate(
                        record_id=rec.id,
                        source_id=rec.source_id,
                        raw_title=rec.title,
                        raw_body=rec.body_or_summary,
                        published_at=rec.published_at or rec.event_time or rec.observed_at,
                        observed_at=rec.observed_at,
                        event_time=rec.event_time,
                        source_obj=getattr(rec, "source", None),
                    )
                    persisted_ai = _persisted_ai_result(rec)
                    if persisted_ai is not None:
                        rec_cand = apply_ai_classification(
                            rec_cand,
                            persisted_ai,
                            max_article_age_hours=max_article_age_hours,
                            check_age_gate=bool(max_article_age_hours is not None),
                        )
                        if (
                            max_article_age_hours is None
                            and rec.published_at is not None
                            and rec.observed_at is not None
                            and (ensure_utc(rec.observed_at) - ensure_utc(rec.published_at)) > timedelta(days=14)
                        ):
                            rec_cand = rec_cand.model_copy(
                                update={"map_eligible": False, "map_exclusion_reason": "stale_article"}
                            )
                    updated_payload = (
                        dict(rec.normalized_payload)
                        if isinstance(rec.normalized_payload, dict)
                        else {}
                    )
                    updated_payload["incident_type"] = rec_cand.incident_type
                    updated_payload["primary_region"] = rec_cand.primary_region
                    updated_payload["regions"] = list(rec_cand.regions)
                    updated_payload["report_kind"] = rec_cand.report_kind
                    updated_payload["location_role"] = rec_cand.location_role
                    updated_payload["risk_domain"] = rec_cand.risk_domain
                    updated_payload["theater"] = rec_cand.theater
                    updated_payload["map_eligible"] = rec_cand.map_eligible
                    updated_payload["map_exclusion_reason"] = rec_cand.map_exclusion_reason
                    updated_payload["keywords"] = list(rec_cand.keywords)
                    rec.normalized_payload = updated_payload
                    member_cands_offline.append(rec_cand)

                eligible_members = [c for c in member_cands_offline if c.map_eligible]
                if eligible_members:
                    best = next(
                        (
                            c
                            for c in eligible_members
                            if c.location_role in active_roles and bool(c.primary_region)
                        ),
                        eligible_members[0],
                    )
                    inc.incident_type = best.incident_type
                    inc.region = best.primary_region
                    inc.report_kind = "event"
                    inc.map_eligible = True
                    inc.map_exclusion_reason = None
                    _reconcile_recalculated_incident_severity(inc, best)
                else:
                    active_members = [
                        c
                        for c in member_cands_offline
                        if not (c.is_digest or c.map_exclusion_reason in hard_exclusions)
                    ]
                    if not active_members:
                        first_hard = member_cands_offline[0]
                        inc.incident_type = first_hard.incident_type
                        inc.region = None
                        inc.report_kind = first_hard.report_kind
                        inc.map_eligible = False
                        inc.map_exclusion_reason = first_hard.map_exclusion_reason
                        # 비위협·단순사고 재분류 시 기존 CAUTION 이상 등급도 함께 강등한다.
                        from war_alarm.pipeline.normalizer import (
                            is_individual_accident as _is_ind_acc,
                            is_routine_inspection_or_admin as _is_routine_adm,
                        )

                        is_acc = any(
                            not _is_routine_adm(c.title, c.summary)
                            and (
                                (
                                    isinstance(c.ai_classification, dict)
                                    and c.ai_classification.get("exclude_reason") == "individual_accident"
                                )
                                or _is_ind_acc(c.title, c.summary)
                            )
                            for c in member_cands_offline
                        )
                        if is_acc:
                            inc.severity = SeverityLevel.LOW
                        elif first_hard.is_digest or first_hard.map_exclusion_reason in (
                            "digest_article",
                            "individual_accident",
                            "historical_event",
                            "non_security_lifestyle",
                            "ai_excluded_historical",
                            "ai_excluded_non_risk",
                        ):
                            inc.severity = SeverityLevel.INFO
                    else:
                        chosen_type = next(
                            (c.incident_type for c in active_members if c.incident_type in MAP_ELIGIBLE_INCIDENT_TYPES),
                            active_members[0].incident_type,
                        )
                        chosen_report_kind = (
                            "event"
                            if any(c.report_kind == "event" for c in active_members)
                            else active_members[0].report_kind
                        )
                        active_loc_cand = next(
                            (
                                c
                                for c in active_members
                                if c.location_role in active_roles and bool(c.primary_region)
                            ),
                            None,
                        )
                        if active_loc_cand is not None:
                            chosen_region = active_loc_cand.primary_region
                            chosen_role = active_loc_cand.location_role
                        else:
                            any_reg_cand = next((c for c in active_members if c.primary_region), None)
                            chosen_region = any_reg_cand.primary_region if any_reg_cand else None
                            chosen_role = (
                                any_reg_cand.location_role
                                if any_reg_cand
                                else active_members[0].location_role
                            )

                        agg_eligible, agg_excl = evaluate_map_eligibility(
                            incident_type=chosen_type,
                            primary_region=chosen_region,
                            dateline_location=active_members[0].dateline_location,
                            location_role=chosen_role,
                            report_kind=chosen_report_kind,
                            is_digest=False,
                            is_historical=False,
                            is_lifestyle=False,
                            check_age_gate=False,
                        )
                        inc.incident_type = chosen_type
                        inc.region = chosen_region
                        inc.report_kind = chosen_report_kind
                        inc.map_eligible = agg_eligible
                        inc.map_exclusion_reason = agg_excl
                        has_active_ai = any(
                            isinstance(c.ai_classification, dict)
                            and c.ai_classification.get("is_active_risk") is True
                            for c in active_members
                        )
                        if chosen_type == "cyber_attack" and inc.severity in (
                            SeverityLevel.INFO,
                            SeverityLevel.LOW,
                            SeverityLevel.CAUTION,
                        ):
                            from war_alarm.engine.rules import evaluate_record_severity

                            re_sev, _, _ = evaluate_record_severity(
                                f"{inc.representative_title}\n{inc.summary or ''}",
                                base_incident_type="cyber_attack",
                                source_id=active_members[0].source_id,
                                regions=active_members[0].regions,
                            )
                            if _INCIDENT_SEVERITY_RANK.get(re_sev, 1) > _INCIDENT_SEVERITY_RANK.get(inc.severity, 1):
                                inc.severity = re_sev
                        elif (
                            inc.severity in (SeverityLevel.CAUTION, SeverityLevel.HIGH, SeverityLevel.CRITICAL)
                            and not has_active_ai
                        ):
                            from war_alarm.engine.rules import evaluate_record_severity

                            re_sev, _, _ = evaluate_record_severity(
                                active_members[0].content_text or f"{inc.representative_title}\n{inc.summary or ''}",
                                base_incident_type=chosen_type,
                                source_id=active_members[0].source_id,
                                regions=active_members[0].regions,
                            )
                            if _INCIDENT_SEVERITY_RANK.get(re_sev, 1) < _INCIDENT_SEVERITY_RANK.get(inc.severity, 3):
                                inc.severity = re_sev
            else:
                final_cand, _ = _build_baseline_candidate(
                    record_id=inc.id,
                    source_id="recalculate",
                    raw_title=inc.representative_title,
                    raw_body=inc.summary,
                    published_at=inc.event_time or inc.last_observed_at,
                    observed_at=inc.last_observed_at,
                    event_time=inc.event_time,
                )
                inc.incident_type = final_cand.incident_type
                inc.region = final_cand.primary_region
                inc.report_kind = final_cand.report_kind
                inc.map_eligible = final_cand.map_eligible
                inc.map_exclusion_reason = final_cand.map_exclusion_reason
                if final_cand.map_exclusion_reason == "individual_accident":
                    inc.severity = SeverityLevel.LOW
                elif final_cand.is_digest or final_cand.map_exclusion_reason in (
                    "digest_article",
                    "historical_event",
                    "non_security_lifestyle",
                    "ai_excluded_historical",
                    "ai_excluded_non_risk",
                ):
                    inc.severity = SeverityLevel.INFO
                else:
                    _reconcile_recalculated_incident_severity(inc, final_cand)

            if inc.map_eligible:
                eligible_count += 1
            else:
                excluded_count += 1

        session.flush()
        return {
            "total": len(incidents),
            "map_eligible": eligible_count,
            "map_excluded": excluded_count,
        }

    # With LLM: classify linked SourceRecord rows per-record and orphan incidents separately.
    linked_records: dict[int, SourceRecord] = {}
    orphan_incidents: list[Incident] = []
    for inc in incidents:
        recs_for_inc = [
            link.source_record
            for link in inc.source_links
            if getattr(link, "source_record", None) is not None
        ]
        if not recs_for_inc:
            orphan_incidents.append(inc)
        else:
            for rec in recs_for_inc:
                linked_records[rec.id] = rec

    record_baselines: dict[int, NormalizedIncidentCandidate] = {}
    record_ai_inputs: list[ArticleClassificationInput] = []
    for rec_id, rec in sorted(linked_records.items()):
        rec_cand, rec_lead = _build_baseline_candidate(
            record_id=rec.id,
            source_id=rec.source_id,
            raw_title=rec.title,
            raw_body=rec.body_or_summary,
            published_at=rec.published_at or rec.event_time or rec.observed_at,
            observed_at=rec.observed_at,
            event_time=rec.event_time,
            source_obj=getattr(rec, "source", None),
        )
        record_baselines[rec_id] = rec_cand
        if should_classify_candidate(rec_cand):
            pub_dt = rec_cand.published_at or rec_cand.event_time
            record_ai_inputs.append(
                ArticleClassificationInput(
                    id=rec.id,
                    source_id=rec.source_id,
                    published_at=pub_dt.isoformat() if pub_dt else None,
                    title=rec_cand.title,
                    lead=rec_lead,
                )
            )

    record_ai_results = (
        classifier_chain.classify_batch(record_ai_inputs) if record_ai_inputs else {}
    )
    final_record_cands: dict[int, NormalizedIncidentCandidate] = {}
    for rec_id, rec in sorted(linked_records.items()):
        final_rec = record_baselines[rec_id]
        ai_res = record_ai_results.get(rec_id)
        if ai_res is not None:
            ai_classified_count += 1
            final_rec = apply_ai_classification(
                final_rec,
                ai_res,
                max_article_age_hours=max_article_age_hours,
                check_age_gate=False,
            )
            updated_payload = (
                dict(rec.normalized_payload)
                if isinstance(rec.normalized_payload, dict)
                else {}
            )
            updated_payload["incident_type"] = final_rec.incident_type
            updated_payload["primary_region"] = final_rec.primary_region
            updated_payload["regions"] = list(final_rec.regions)
            updated_payload["report_kind"] = final_rec.report_kind
            updated_payload["location_role"] = final_rec.location_role
            updated_payload["risk_domain"] = final_rec.risk_domain
            updated_payload["theater"] = final_rec.theater
            updated_payload["ai_classification"] = final_rec.ai_classification
            updated_payload["map_eligible"] = final_rec.map_eligible
            updated_payload["map_exclusion_reason"] = final_rec.map_exclusion_reason
            rec.normalized_payload = updated_payload
        final_record_cands[rec_id] = final_rec

    orphan_baselines: dict[int, NormalizedIncidentCandidate] = {}
    orphan_ai_inputs: list[ArticleClassificationInput] = []
    for inc in orphan_incidents:
        inc_cand, inc_lead = _build_baseline_candidate(
            record_id=inc.id,
            source_id="recalculate",
            raw_title=inc.representative_title,
            raw_body=inc.summary,
            published_at=inc.event_time or inc.last_observed_at,
            observed_at=inc.last_observed_at,
            event_time=inc.event_time,
        )
        orphan_baselines[inc.id] = inc_cand
        if should_classify_candidate(inc_cand):
            pub_dt = inc_cand.event_time or inc_cand.published_at
            orphan_ai_inputs.append(
                ArticleClassificationInput(
                    id=inc.id,
                    source_id="recalculate",
                    published_at=pub_dt.isoformat() if pub_dt else None,
                    title=inc_cand.title,
                    lead=inc_lead,
                )
            )

    orphan_ai_results = (
        classifier_chain.classify_batch(orphan_ai_inputs) if orphan_ai_inputs else {}
    )

    for inc in incidents:
        member_cands = [
            final_record_cands[link.source_record.id]
            for link in sorted(
                inc.source_links,
                key=lambda item: (
                    ensure_utc(item.linked_at) or datetime.min.replace(tzinfo=timezone.utc),
                    item.id or 0,
                ),
            )
            if getattr(link, "source_record", None) is not None
            and link.source_record.id in final_record_cands
        ]

        if member_cands:
            eligible_members = [c for c in member_cands if c.map_eligible]
            if eligible_members:
                best = next(
                    (
                        c
                        for c in eligible_members
                        if c.location_role in active_roles and bool(c.primary_region)
                    ),
                    eligible_members[0],
                )
                inc.incident_type = best.incident_type
                inc.region = best.primary_region
                inc.report_kind = "event"
                inc.map_eligible = True
                inc.map_exclusion_reason = None
                _reconcile_recalculated_incident_severity(inc, best)
            else:
                active_members = [
                    c
                    for c in member_cands
                    if not (c.is_digest or c.map_exclusion_reason in hard_exclusions)
                ]
                if not active_members:
                    first_hard = member_cands[0]
                    inc.incident_type = first_hard.incident_type
                    inc.region = None
                    inc.report_kind = first_hard.report_kind
                    inc.map_eligible = False
                    inc.map_exclusion_reason = first_hard.map_exclusion_reason
                else:
                    chosen_type = next(
                        (c.incident_type for c in active_members if c.incident_type in MAP_ELIGIBLE_INCIDENT_TYPES),
                        active_members[0].incident_type,
                    )
                    chosen_report_kind = (
                        "event"
                        if any(c.report_kind == "event" for c in active_members)
                        else active_members[0].report_kind
                    )
                    active_loc_cand = next(
                        (
                            c
                            for c in active_members
                            if c.location_role in active_roles and bool(c.primary_region)
                        ),
                        None,
                    )
                    if active_loc_cand is not None:
                        chosen_region = active_loc_cand.primary_region
                        chosen_role = active_loc_cand.location_role
                    else:
                        any_reg_cand = next((c for c in active_members if c.primary_region), None)
                        chosen_region = any_reg_cand.primary_region if any_reg_cand else None
                        chosen_role = (
                            any_reg_cand.location_role
                            if any_reg_cand
                            else active_members[0].location_role
                        )

                    agg_eligible, agg_excl = evaluate_map_eligibility(
                        incident_type=chosen_type,
                        primary_region=chosen_region,
                        dateline_location=active_members[0].dateline_location,
                        location_role=chosen_role,
                        report_kind=chosen_report_kind,
                        is_digest=False,
                        is_historical=False,
                        is_lifestyle=False,
                        check_age_gate=False,
                    )
                    inc.incident_type = chosen_type
                    inc.region = chosen_region
                    inc.report_kind = chosen_report_kind
                    inc.map_eligible = agg_eligible
                    inc.map_exclusion_reason = agg_excl
        else:
            final_cand = orphan_baselines[inc.id]
            ai_res = orphan_ai_results.get(inc.id)
            if ai_res is not None:
                ai_classified_count += 1
                final_cand = apply_ai_classification(
                    final_cand,
                    ai_res,
                    max_article_age_hours=max_article_age_hours,
                    check_age_gate=False,
                )
            inc.incident_type = final_cand.incident_type
            inc.region = final_cand.primary_region
            inc.report_kind = final_cand.report_kind
            inc.map_eligible = final_cand.map_eligible
            inc.map_exclusion_reason = final_cand.map_exclusion_reason

        if inc.map_eligible:
            eligible_count += 1
        else:
            excluded_count += 1

    session.flush()
    return {
        "total": len(incidents),
        "map_eligible": eligible_count,
        "map_excluded": excluded_count,
        "ai_classified": ai_classified_count,
    }


_HEADLINE_OUTLET_SUFFIX_RE = re.compile(
    r"(?:\s*[-–—]\s*(?:채널A|연합뉴스|SBS|동아일보|KBS|MBC|YTN)\s*$|\(\s*종합\d*보?\s*\)|\[\s*속보\s*\])",
    re.IGNORECASE,
)


def consolidate_duplicate_incidents(
    session: Session,
    *,
    window_hours: int = 24,
    since_hours: int = 72,
    max_incidents: int = 500,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Merge fragmented duplicate Incident rows sharing canonical root, incident_type, and entity/title signature (P1-1).

    T19 Step 6 hardening (the function is now run periodically and by the CLI):
    - Only ACTIVE incidents observed within `since_hours` are considered, newest `max_incidents` at most, so one pass
      is bounded (candidates are bucketed by (incident_type, canonical root) instead of an all-pairs scan).
    - Incidents that currently own a PROCESSING `alert_outbox` row (a notifier holds a lease on it) are skipped for
      this pass, as neither source nor target: re-pointing a leased row mid-delivery is unsafe.
    - No outbox row is ever created: existing rows are only re-pointed to the surviving incident (so
      `alert_outbox.incident_id` ON DELETE RESTRICT is never violated and nothing is re-sent).
    - `corrected_at` / `correction_note` (T19 Step 4) survive the merge, so a corrected cluster stays silent.

    The caller owns the transaction: commit to apply, roll back for a dry-run. The returned `plan` lists every merge.
    """
    from war_alarm.engine.linker import (
        _extract_entity_signature_tokens,
        extract_title_tokens,
        jaccard_similarity,
    )
    from war_alarm.engine.rules import resolve_canonical_root

    current_time = ensure_utc(now, field_name="now") if now else utc_now()
    assert current_time is not None
    cutoff = current_time - timedelta(hours=max(1, int(since_hours)))

    recent_ids = list(
        session.scalars(
            select(Incident.id)
            .where(Incident.status == IncidentStatus.ACTIVE, Incident.last_observed_at >= cutoff)
            .order_by(Incident.last_observed_at.desc(), Incident.id.desc())
            .limit(max(1, int(max_incidents)))
        ).all()
    )
    if not recent_ids:
        return {
            "scanned": 0,
            "merged_incidents": 0,
            "repointed_links": 0,
            "upgraded_multi_source": 0,
            "remaining_incidents": 0,
            "skipped_processing": 0,
            "plan": [],
        }

    processing_ids = set(
        session.scalars(
            select(AlertOutbox.incident_id)
            .where(AlertOutbox.incident_id.in_(recent_ids), AlertOutbox.status == AlertOutboxStatus.PROCESSING)
            .distinct()
        ).all()
    )
    eligible_ids = [i for i in recent_ids if i not in processing_ids]

    stmt = (
        select(Incident)
        .options(
            selectinload(Incident.source_links)
            .joinedload(IncidentSource.source_record)
            .joinedload(SourceRecord.source),
            selectinload(Incident.assessments),
            selectinload(Incident.alerts),
        )
        .where(Incident.id.in_(eligible_ids))
        .order_by(Incident.id.asc())
    )
    incidents = list(session.scalars(stmt).unique().all())
    merged_incidents = 0
    repointed_links = 0
    upgraded_multi_source = 0
    max_delta_sec = max(1, int(window_hours)) * 3600
    plan: list[dict[str, Any]] = []

    def _norm_headline(t: str) -> str:
        return _HEADLINE_OUTLET_SUFFIX_RE.sub("", (t or "")).strip().lower()

    kept_by_key: dict[tuple[str, str], list[Incident]] = {}
    kept_count = 0
    for inc in incidents:
        inc_norm_title = _norm_headline(inc.representative_title)
        inc_tokens = extract_title_tokens(inc_norm_title)
        inc_sigs = _extract_entity_signature_tokens(inc.representative_title)
        for lnk in inc.source_links:
            if lnk.source_record and lnk.source_record.title:
                inc_sigs.update(_extract_entity_signature_tokens(lnk.source_record.title))
        inc_root = resolve_canonical_root(inc.region)
        inc_first = ensure_utc(inc.first_observed_at) or utc_now()
        inc_last = ensure_utc(inc.last_observed_at) or inc_first
        bucket = kept_by_key.setdefault((inc.incident_type, inc_root), [])

        target_primary: Incident | None = None
        for cand_primary in bucket:
            cand_first = ensure_utc(cand_primary.first_observed_at) or utc_now()
            cand_last = ensure_utc(cand_primary.last_observed_at) or cand_first
            gap_sec = max(
                0.0,
                (inc_first - cand_last).total_seconds(),
                (cand_first - inc_last).total_seconds(),
            )
            if gap_sec > max_delta_sec:
                continue

            cand_norm_title = _norm_headline(cand_primary.representative_title)
            exact_title = bool(inc_norm_title and inc_norm_title == cand_norm_title)
            if inc.incident_type == "general_alert" and not exact_title:
                continue

            cand_sigs = _extract_entity_signature_tokens(cand_primary.representative_title)
            for lnk in cand_primary.source_links:
                if lnk.source_record and lnk.source_record.title:
                    cand_sigs.update(_extract_entity_signature_tokens(lnk.source_record.title))

            shared_sig = bool(inc_sigs and (inc_sigs & cand_sigs))
            title_sim = jaccard_similarity(inc_tokens, extract_title_tokens(cand_norm_title))
            if exact_title or shared_sig or title_sim >= 0.55:
                target_primary = cand_primary
                break

        if target_primary is None:
            bucket.append(inc)
            kept_count += 1
            continue

        plan.append(
            {
                "merged_id": inc.id,
                "into_id": target_primary.id,
                "incident_type": inc.incident_type,
                "region": inc.region,
                "title": inc.representative_title,
                "into_title": target_primary.representative_title,
                "links": len(inc.source_links),
                "alerts": len(inc.alerts),
            }
        )

        # Merge `inc` into `target_primary`
        existing_rec_ids = {lnk.source_record_id for lnk in target_primary.source_links}
        for lnk in list(inc.source_links):
            inc.source_links.remove(lnk)
            if lnk.source_record_id in existing_rec_ids:
                session.delete(lnk)
            else:
                lnk.incident = target_primary
                lnk.incident_id = target_primary.id
                existing_rec_ids.add(lnk.source_record_id)
                repointed_links += 1

        for assess in list(inc.assessments):
            inc.assessments.remove(assess)
            assess.incident = target_primary
            assess.incident_id = target_primary.id
        for al in list(inc.alerts):
            inc.alerts.remove(al)
            al.incident = target_primary
            al.incident_id = target_primary.id

        # T19 Step 4: a correction on either fragment applies to the merged cluster (it must stay silent).
        # T21 Step 0: a denial wins over an alert-text correction; a legacy NULL kind counts as a denial.
        if inc.corrected_at is not None:
            target_was_corrected = target_primary.corrected_at is not None
            if target_primary.corrected_at is None or inc.corrected_at < target_primary.corrected_at:
                target_primary.corrected_at = inc.corrected_at
            target_primary.correction_note = target_primary.correction_note or inc.correction_note
            target_primary.correction_kind = stronger_correction_kind(
                effective_correction_kind(target_primary.correction_kind) if target_was_corrected else None,
                effective_correction_kind(inc.correction_kind),
            )

        p_first = ensure_utc(target_primary.first_observed_at) or inc_first
        p_last = ensure_utc(target_primary.last_observed_at) or inc_last
        if inc_first < p_first:
            target_primary.first_observed_at = inc_first
        if inc_last >= p_last:
            target_primary.last_observed_at = inc_last
            if inc.map_eligible or not target_primary.map_eligible:
                target_primary.representative_title = inc.representative_title
                if inc.summary:
                    target_primary.summary = inc.summary

        if inc.map_eligible and not target_primary.map_eligible:
            target_primary.map_eligible = True
            target_primary.map_exclusion_reason = None
            target_primary.region = inc.region
            target_primary.report_kind = "event"

        if _INCIDENT_SEVERITY_RANK.get(inc.severity, 1) > _INCIDENT_SEVERITY_RANK.get(target_primary.severity, 1):
            target_primary.severity = inc.severity

        # Recompute verification_status across merged links
        distinct_sources: set[str] = set()
        has_official = target_primary.verification_status == VerificationStatus.OFFICIAL_CONFIRMED
        for lnk in target_primary.source_links:
            sr = lnk.source_record
            if sr is not None:
                distinct_sources.add(sr.source_id)
                if getattr(sr, "source", None) is not None and bool(sr.source.is_official):
                    has_official = True
        if has_official:
            target_primary.verification_status = VerificationStatus.OFFICIAL_CONFIRMED
        elif len(distinct_sources) >= 2 and target_primary.verification_status != VerificationStatus.MULTI_SOURCE_CONFIRMED:
            target_primary.verification_status = VerificationStatus.MULTI_SOURCE_CONFIRMED
            upgraded_multi_source += 1

        session.flush()
        session.delete(inc)
        session.flush()
        merged_incidents += 1

    return {
        "scanned": len(incidents),
        "merged_incidents": merged_incidents,
        "repointed_links": repointed_links,
        "upgraded_multi_source": upgraded_multi_source,
        "remaining_incidents": kept_count,
        "skipped_processing": len(processing_ids),
        "plan": plan,
    }


def backfill_missing_ai_classifications(
    session: Session,
    *,
    hours: int = 168,
    limit: int = 100,
    include_low_priority: bool = False,
    classifier_chain: Any | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Retroactively classify `ai_classification IS NULL` records within `hours` using Priority-1 dual-check routing (T18 Step 2).

    When `classifier_chain` is None (dry-run inspection), reports how many unverified records were
    scanned, how many are filtered out by the 1st-stage pre-filter, and how many Priority-1 / Priority-2
    candidates would be sent to the LLM. When `classifier_chain` is provided, classifies up to `limit`
    candidates and reconciles linked `Incident` rows.
    """
    from war_alarm.pipeline.classifier import (
        ArticleClassificationInput,
        apply_ai_classification,
        classify_candidate_priority,
    )
    from war_alarm.pipeline.normalizer import RecordNormalizer

    now_utc = ensure_utc(now) if now else utc_now()
    assert now_utc is not None
    cutoff_utc = now_utc - timedelta(hours=max(1, int(hours)))
    max_items = max(1, int(limit))

    stmt = (
        select(SourceRecord)
        .options(joinedload(SourceRecord.source))
        .where(
            or_(
                SourceRecord.observed_at >= cutoff_utc,
                and_(
                    SourceRecord.published_at.is_not(None),
                    SourceRecord.published_at >= cutoff_utc,
                ),
            )
        )
        .order_by(SourceRecord.observed_at.desc(), SourceRecord.id.desc())
    )
    records = list(session.scalars(stmt).unique().all())
    normalizer = RecordNormalizer(max_article_age_hours=max(72, int(hours)))

    unverified_count = 0
    skipped_prefilter_count = 0
    p1_candidates: list[tuple[SourceRecord, NormalizedIncidentCandidate]] = []
    p2_candidates: list[tuple[SourceRecord, NormalizedIncidentCandidate]] = []

    for rec in records:
        payload = rec.normalized_payload if isinstance(rec.normalized_payload, dict) else {}
        if isinstance(payload.get("ai_classification"), dict):
            continue
        if not (rec.title or rec.body_or_summary):
            continue
        unverified_count += 1
        try:
            cand = normalizer.normalize(rec, source=getattr(rec, "source", None), now=now_utc)
        except Exception:
            skipped_prefilter_count += 1
            continue

        prio = classify_candidate_priority(cand)
        if prio <= 0:
            skipped_prefilter_count += 1
        elif prio == 1:
            p1_candidates.append((rec, cand))
        else:
            p2_candidates.append((rec, cand))

    selected_p1 = p1_candidates[:max_items]
    remaining_slots = max(0, max_items - len(selected_p1))
    selected_p2 = p2_candidates[:remaining_slots] if include_low_priority and remaining_slots > 0 else []

    ai_classified_count = 0
    if classifier_chain is not None and (selected_p1 or selected_p2):
        def _to_input(rec_obj: SourceRecord, cand_obj: NormalizedIncidentCandidate) -> ArticleClassificationInput:
            lead_text = (
                cand_obj.summary
                if cand_obj.summary
                else (cand_obj.content_text if cand_obj.content_text != cand_obj.title else "")
            )
            pub_dt = cand_obj.published_at or cand_obj.event_time
            return ArticleClassificationInput(
                id=rec_obj.id,
                source_id=cand_obj.source_id,
                published_at=pub_dt.isoformat() if pub_dt else None,
                title=cand_obj.title,
                lead=(lead_text or "")[:220],
            )

        ai_results: dict[int, Any] = {}
        if selected_p1:
            ai_results.update(
                classifier_chain.classify_batch(
                    [_to_input(r, c) for r, c in selected_p1],
                    now=now_utc,
                    priority=1,
                )
            )
        if selected_p2:
            ai_results.update(
                classifier_chain.classify_batch(
                    [_to_input(r, c) for r, c in selected_p2],
                    now=now_utc,
                    priority=2,
                )
            )

        for rec_obj, cand_obj in [*selected_p1, *selected_p2]:
            ai_res = ai_results.get(rec_obj.id)
            if ai_res is None:
                continue
            ai_classified_count += 1
            overlaid = apply_ai_classification(
                cand_obj,
                ai_res,
                max_article_age_hours=max(72, int(hours)),
                check_age_gate=False,
            )
            updated_payload = (
                dict(rec_obj.normalized_payload)
                if isinstance(rec_obj.normalized_payload, dict)
                else {}
            )
            updated_payload["incident_type"] = overlaid.incident_type
            updated_payload["primary_region"] = overlaid.primary_region
            updated_payload["regions"] = list(overlaid.regions)
            updated_payload["report_kind"] = overlaid.report_kind
            updated_payload["location_role"] = overlaid.location_role
            updated_payload["risk_domain"] = overlaid.risk_domain
            updated_payload["theater"] = overlaid.theater
            updated_payload["ai_classification"] = overlaid.ai_classification
            updated_payload["needs_ai_review"] = False
            updated_payload["map_eligible"] = overlaid.map_eligible
            updated_payload["map_exclusion_reason"] = overlaid.map_exclusion_reason
            rec_obj.normalized_payload = updated_payload

        if ai_classified_count > 0:
            recalculate_map_eligibility(session, classifier_chain=None)

    session.flush()
    return {
        "hours": hours,
        "limit": max_items,
        "scanned_records": len(records),
        "unverified_records": unverified_count,
        "skipped_prefilter": skipped_prefilter_count,
        "priority_1_candidates": len(p1_candidates),
        "priority_2_candidates": len(p2_candidates),
        "selected_count": len(selected_p1) + len(selected_p2),
        "ai_classified": ai_classified_count,
        "sample_priority_1": [
            {
                "id": rec.id,
                "incident_type": cand.incident_type,
                "title": cand.title[:80],
            }
            for rec, cand in selected_p1[:5]
        ],
    }


# =============================================================================
# T16: Outbound Notification Preferences (Discord / Channel Filtering)
# =============================================================================

NOTIFICATION_PREFERENCE_CHANNELS: tuple[str, ...] = (
    "default",
    "korea_security",
    "disaster",
    "hybrid",
    "global",
)


def normalize_preference_channel(channel: str | None) -> str:
    """Map runtime delivery channels (e.g. 'discord:korea_security') to preference keys."""
    if not channel:
        return "default"
    cleaned = channel.strip().lower()
    if cleaned.startswith("discord:"):
        cleaned = cleaned.split(":", 1)[1].strip()
    if cleaned in NOTIFICATION_PREFERENCE_CHANNELS:
        return cleaned
    return "default"


DEFAULT_NOTIFICATION_PREFERENCES: dict[str, Any] = {
    "id": "default",
    "enabled": True,
    "scope": "all",
    "min_severity": "caution",
    "allowed_domains": [],
    "muted_keywords": [],
    "allow_single_source_high": False,
    "updated_at": None,
}


def _normalize_notification_preferences_row(
    row: Any,
    *,
    channel_id: str | None = None,
) -> dict[str, Any]:
    updated = getattr(row, "updated_at", None)
    resolved_id = channel_id or str(getattr(row, "id", "default") or "default")
    return {
        "id": resolved_id,
        "enabled": bool(getattr(row, "enabled", True)),
        "scope": str(getattr(row, "scope", "all") or "all").strip().lower(),
        "min_severity": str(getattr(row, "min_severity", "caution") or "caution").strip().lower(),
        "allowed_domains": [
            str(d).strip()
            for d in (getattr(row, "allowed_domains", None) or [])
            if str(d).strip()
        ],
        "muted_keywords": [
            str(k).strip()
            for k in (getattr(row, "muted_keywords", None) or [])
            if str(k).strip()
        ],
        "allow_single_source_high": bool(getattr(row, "allow_single_source_high", False)),
        "updated_at": _format_utc_z(updated) if updated is not None else None,
    }


def get_notification_preferences(
    session: Session,
    *,
    channel_id: str = "default",
    fallback_to_default: bool = True,
) -> dict[str, Any]:
    """Load operator outbound alert filter preferences for a channel (safe in read-only sessions)."""
    from sqlalchemy.exc import OperationalError, ProgrammingError

    norm_channel = normalize_preference_channel(channel_id)
    try:
        row = session.get(NotificationPreference, norm_channel)
        if row is None and norm_channel != "default" and fallback_to_default:
            row = session.get(NotificationPreference, "default")
    except (OperationalError, ProgrammingError):
        return {**DEFAULT_NOTIFICATION_PREFERENCES, "id": norm_channel}

    if row is None:
        return {**DEFAULT_NOTIFICATION_PREFERENCES, "id": norm_channel}
    return _normalize_notification_preferences_row(row, channel_id=norm_channel)


def get_all_notification_preferences(session: Session) -> dict[str, dict[str, Any]]:
    """Return effective preferences for all supported channels, marking custom overrides."""
    from sqlalchemy.exc import OperationalError, ProgrammingError

    rows_by_id: dict[str, Any] = {}
    try:
        rows = session.scalars(select(NotificationPreference)).all()
        rows_by_id = {str(r.id): r for r in rows}
    except (OperationalError, ProgrammingError):
        rows_by_id = {}

    default_row = rows_by_id.get("default")
    result: dict[str, dict[str, Any]] = {}
    for ch in NOTIFICATION_PREFERENCE_CHANNELS:
        custom_row = rows_by_id.get(ch)
        if custom_row is not None:
            prefs = _normalize_notification_preferences_row(custom_row, channel_id=ch)
            prefs["is_custom"] = True
        elif default_row is not None:
            prefs = _normalize_notification_preferences_row(default_row, channel_id=ch)
            prefs["is_custom"] = False
        else:
            prefs = {**DEFAULT_NOTIFICATION_PREFERENCES, "id": ch, "is_custom": False}
        result[ch] = prefs
    return result


def upsert_notification_preferences(
    session: Session,
    *,
    channel_id: str = "default",
    enabled: bool,
    scope: str,
    min_severity: str,
    allowed_domains: Sequence[str],
    muted_keywords: Sequence[str],
    allow_single_source_high: bool,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Persist outbound alert filter preferences (creates table on first write if missing)."""
    bind = session.get_bind()
    if bind is not None:
        NotificationPreference.__table__.create(bind=bind, checkfirst=True)

    norm_channel = normalize_preference_channel(channel_id)
    clean_scope = (scope or "all").strip().lower()
    if clean_scope not in ("all", "korea_impact", "global"):
        clean_scope = "all"
    clean_sev = (min_severity or "caution").strip().lower()
    if clean_sev not in ("critical", "high", "caution"):
        clean_sev = "caution"
    clean_domains = list(dict.fromkeys(str(d).strip() for d in allowed_domains if str(d).strip()))
    clean_keywords = list(dict.fromkeys(str(k).strip() for k in muted_keywords if str(k).strip()))
    ts = ensure_utc(now) if now else utc_now()
    assert ts is not None

    row = session.get(NotificationPreference, norm_channel)
    if row is None:
        row = NotificationPreference(
            id=norm_channel,
            enabled=bool(enabled),
            scope=clean_scope,
            min_severity=clean_sev,
            allowed_domains=clean_domains,
            muted_keywords=clean_keywords,
            allow_single_source_high=bool(allow_single_source_high),
            updated_at=ts,
        )
        session.add(row)
    else:
        row.enabled = bool(enabled)
        row.scope = clean_scope
        row.min_severity = clean_sev
        row.allowed_domains = clean_domains
        row.muted_keywords = clean_keywords
        row.allow_single_source_high = bool(allow_single_source_high)
        row.updated_at = ts

    session.flush()
    return _normalize_notification_preferences_row(row)


def matches_notification_preferences(
    prefs: Mapping[str, Any],
    *,
    severity: SeverityLevel | str,
    risk_domain: str | None = None,
    incident_type: str | None = None,
    theater: str | None = None,
    region: str | None = None,
    title: str = "",
    summary: str | None = None,
    source_ids: Sequence[str] = (),
) -> tuple[bool, str | None]:
    """Evaluate whether an outbound alert passes operator notification filter preferences."""
    if not bool(prefs.get("enabled", True)):
        return False, "notifications_disabled"

    sev_str = severity.value if isinstance(severity, SeverityLevel) else str(severity or "info").strip().lower()
    try:
        sev_enum = SeverityLevel(sev_str)
    except ValueError:
        sev_enum = SeverityLevel.INFO

    min_sev_str = str(prefs.get("min_severity") or "caution").strip().lower()
    try:
        min_sev_enum = SeverityLevel(min_sev_str)
    except ValueError:
        min_sev_enum = SeverityLevel.CAUTION

    if _INCIDENT_SEVERITY_RANK.get(sev_enum, 1) < _INCIDENT_SEVERITY_RANK.get(min_sev_enum, 3):
        return False, f"below_min_severity:{sev_enum.value}<{min_sev_enum.value}"

    pref_scope = str(prefs.get("scope") or "all").strip().lower()
    if pref_scope in ("korea_impact", "global"):
        eff_theater = _resolve_effective_incident_theater(
            theater,
            region,
            title=title,
            summary=summary,
            source_ids=source_ids,
        )
        if not _matches_scope(eff_theater, region, pref_scope):
            return False, f"out_of_preferred_scope:{pref_scope}"

    allowed_domains = [str(d).strip() for d in (prefs.get("allowed_domains") or []) if str(d).strip()]
    if allowed_domains:
        from war_alarm.web.router import classify_risk_domain

        dom_meta = classify_risk_domain(
            incident_type,
            title,
            summary,
            ai_risk_domain=risk_domain,
        )
        dom_key = dom_meta.get("key")
        if dom_key not in allowed_domains:
            return False, f"domain_filtered:{dom_key}"

    muted_keywords = [str(k).strip().lower() for k in (prefs.get("muted_keywords") or []) if str(k).strip()]
    if muted_keywords:
        haystack = f"{title or ''}\n{summary or ''}".lower()
        for kw in muted_keywords:
            if kw in haystack:
                return False, f"muted_keyword:{kw}"

    return True, None


# =============================================================================
# T17: Telemetry Time-Series Persistence & Anomaly Processing
# =============================================================================

_TELEMETRY_WINDOW_HOURS: dict[str, int] = {
    "24h": 24,
    "48h": 48,
    "7d": 24 * 7,
    "30d": 24 * 30,
}
_TELEMETRY_BUCKET_MINUTES: dict[str, int] = {
    "24h": 30,
    "48h": 60,
    "7d": 360,
    "30d": 1440,
}


def _normalize_telemetry_scope(scope: str | None) -> str:
    clean = (scope or "korea_impact").strip().lower()
    return "global" if clean in ("global", "all") else "korea_impact"


def _extract_telemetry_snapshot_fields(
    payload: Mapping[str, Any],
    *,
    scope: str,
) -> dict[str, Any]:
    kt = payload.get("korea_telemetry") if isinstance(payload.get("korea_telemetry"), Mapping) else {}
    vessels = kt.get("vessels") if isinstance(kt.get("vessels"), Mapping) else {}
    signals = payload.get("signals") if isinstance(payload.get("signals"), Sequence) else ()

    sig_nums: dict[str, float] = {}
    for sig in signals:
        if not isinstance(sig, Mapping):
            continue
        k = str(sig.get("key") or "")
        nv = sig.get("numeric_value")
        if k and isinstance(nv, (int, float)):
            sig_nums[k] = float(nv)

    eff_scope = _normalize_telemetry_scope(scope)
    if eff_scope == "global":
        mil_raw = kt.get("military_global_total")
        mil_cnt = int(mil_raw) if isinstance(mil_raw, (int, float)) else int(kt.get("military_korea_count") or 0)
    else:
        mil_cnt = int(kt.get("military_korea_count") or 0)

    civ_raw = kt.get("civilian_total")
    civ_cnt = int(civ_raw) if isinstance(civ_raw, (int, float)) else None

    coastal_raw = vessels.get("coastal_ais_count")
    coastal_cnt = int(coastal_raw) if isinstance(coastal_raw, (int, float)) else None

    gfw_hrs_raw = vessels.get("gfw_1d_chn_fishing_hours") or vessels.get("gfw_chn_fishing_hours")
    gfw_hrs = float(gfw_hrs_raw) if isinstance(gfw_hrs_raw, (int, float)) and bool(vessels.get("gfw_configured")) else None

    gfw_sar_raw = vessels.get("gfw_1d_sar_dark_detections")
    if gfw_sar_raw is None:
        gfw_sar_raw = vessels.get("gfw_sar_dark_detections")
    gfw_sar = int(gfw_sar_raw) if isinstance(gfw_sar_raw, (int, float)) and bool(vessels.get("gfw_configured")) else None

    gfw_pres_raw = vessels.get("gfw_presence_1d_cell_count") or vessels.get("gfw_presence_cell_count")
    gfw_pres = int(gfw_pres_raw) if isinstance(gfw_pres_raw, (int, float)) and bool(vessels.get("gfw_configured")) else None

    earthquakes = kt.get("earthquakes")
    eq_cnt = len(earthquakes) if isinstance(earthquakes, Sequence) else 0

    metrics_json: dict[str, Any] = {
        "overall_level": str(payload.get("overall_level") or "normal"),
        "gfw_presence_1d_hours": vessels.get("gfw_presence_1d_hours"),
        "faa_ground_stops": kt.get("faa_ground_stops", 0),
    }
    if eff_scope == "global":
        from war_alarm.monitoring.telemetry_signals import count_chokepoint_vessels

        live = vessels.get("live_vessels")
        if isinstance(live, Sequence) and live:
            per_point = count_chokepoint_vessels([v for v in live if isinstance(v, Mapping)])
            metrics_json["chokepoint_tankers"] = {k: v["tankers"] for k, v in per_point.items()}
            metrics_json["chokepoint_vessels"] = {k: v["vessels"] for k, v in per_point.items()}

    return {
        "scope": eff_scope,
        "military_count": max(0, mil_cnt),
        "civilian_count": civ_cnt,
        "gps_low_nacp_count": max(0, int(kt.get("gps_low_nacp_count") or 0)),
        "gps_checked_count": max(0, int(kt.get("gps_checked_count") or 0)),
        "coastal_ais_count": coastal_cnt,
        "aisstream_sample_count": max(0, int(vessels.get("aisstream_sample_count") or 0)),
        "tanker_count": max(0, int(vessels.get("tanker_count") or 0)),
        "korea_tanker_count": max(0, int(vessels.get("korea_tanker_count") or 0)),
        "warship_count": max(0, int(vessels.get("warship_count") or 0)),
        "gfw_chn_fishing_hours": round(gfw_hrs, 1) if gfw_hrs is not None else None,
        "gfw_sar_dark_detections": gfw_sar,
        "gfw_presence_cells": gfw_pres,
        "earthquake_count": eq_cnt,
        "space_weather_kp": sig_nums.get("noaa_space_weather"),
        "brent_crude": sig_nums.get("brent_crude"),
        "usd_krw": sig_nums.get("usd_krw"),
        "kospi": sig_nums.get("kospi"),
        "elevated_count": max(0, int(payload.get("elevated_count") or 0)),
        "metrics_json": metrics_json,
    }


def record_telemetry_snapshot_if_due(
    session: Session,
    *,
    scope: str,
    payload: Mapping[str, Any],
    min_interval_sec: int = 600,
    retention_days: int = 90,
    now: datetime | None = None,
) -> TelemetrySnapshot | None:
    """Persist a quantitative telemetry snapshot if `min_interval_sec` elapsed since the last sample."""
    eff_scope = _normalize_telemetry_scope(scope)
    ts = ensure_utc(now, field_name="now") or utc_now()
    fields = _extract_telemetry_snapshot_fields(payload, scope=eff_scope)

    latest_snap = session.scalar(
        select(TelemetrySnapshot)
        .where(TelemetrySnapshot.scope == eff_scope)
        .order_by(TelemetrySnapshot.recorded_at.desc())
        .limit(1)
    )
    latest_utc: datetime | None = None
    if latest_snap is not None and latest_snap.recorded_at is not None:
        latest_utc = ensure_utc(latest_snap.recorded_at, field_name="latest_at")
        if latest_utc is not None and (ts - latest_utc).total_seconds() < max(0, int(min_interval_sec)):
            # If the recent snapshot was recorded without AISStream (0 vessels) and this caller has live vessels, upgrade it in-place
            if (
                int(latest_snap.aisstream_sample_count or 0) == 0
                and int(fields.get("aisstream_sample_count") or 0) > 0
            ):
                latest_snap.aisstream_sample_count = int(fields["aisstream_sample_count"])
                latest_snap.tanker_count = int(fields.get("tanker_count") or 0)
                latest_snap.korea_tanker_count = int(fields.get("korea_tanker_count") or 0)
                latest_snap.warship_count = int(fields.get("warship_count") or 0)
                session.flush()
            return None

    # Prevent unconfigured/cold-start AISStream callers (e.g. background worker without AISStream socket)
    # from injecting false 0-vessel drops when a recent snapshot within 2h had active vessel counts.
    if (
        int(fields.get("aisstream_sample_count") or 0) == 0
        and latest_snap is not None
        and latest_utc is not None
        and (ts - latest_utc).total_seconds() <= 7200
        and int(latest_snap.aisstream_sample_count or 0) > 0
    ):
        fields["aisstream_sample_count"] = int(latest_snap.aisstream_sample_count or 0)
        fields["tanker_count"] = int(latest_snap.tanker_count or 0)
        fields["korea_tanker_count"] = int(latest_snap.korea_tanker_count or 0)
        fields["warship_count"] = int(latest_snap.warship_count or 0)

    snap = TelemetrySnapshot(
        recorded_at=ts,
        **fields,
    )
    session.add(snap)

    if retention_days > 0:
        cutoff = ts - timedelta(days=int(retention_days))
        session.execute(
            delete(TelemetrySnapshot).where(
                TelemetrySnapshot.scope == eff_scope,
                TelemetrySnapshot.recorded_at < cutoff,
            )
        )
    session.flush()
    return snap


def _compute_metric_summary(
    values: Sequence[float | None],
    *,
    min_abs_pct_for_anomaly: float | None = None,
) -> dict[str, Any]:
    clean = [float(v) for v in values if v is not None]
    if not clean:
        return {
            "current": None,
            "baseline_avg": None,
            "min_val": None,
            "max_val": None,
            "delta_pct": None,
            "z_score": None,
            "anomaly_level": "normal",
            "sample_count": 0,
        }
    current = clean[-1]
    hist = clean[:-1] if len(clean) >= 2 else clean
    baseline_avg = sum(hist) / len(hist)
    min_val = min(clean)
    max_val = max(clean)

    delta_pct: float | None = None
    if baseline_avg > 0:
        delta_pct = round(((current - baseline_avg) / baseline_avg) * 100.0, 1)

    z_score: float | None = None
    if len(hist) >= 3:
        variance = sum((x - baseline_avg) ** 2 for x in hist) / len(hist)
        std = math.sqrt(variance)
        if std > 1e-6:
            z_score = round((current - baseline_avg) / std, 2)

    anomaly_level = "normal"
    if min_abs_pct_for_anomaly is not None:
        abs_pct = abs(delta_pct) if delta_pct is not None else 0.0
        abs_z = abs(z_score) if z_score is not None else 0.0
        if abs_pct >= (min_abs_pct_for_anomaly * 2.0) or (abs_pct >= min_abs_pct_for_anomaly and abs_z >= 2.2):
            anomaly_level = "spike"
        elif abs_pct >= min_abs_pct_for_anomaly:
            anomaly_level = "elevated"
    else:
        if (z_score is not None and z_score >= 2.0) or (
            delta_pct is not None and delta_pct >= 80.0 and current >= 2.0
        ):
            anomaly_level = "spike"
        elif (z_score is not None and z_score >= 1.2) or (
            delta_pct is not None and delta_pct >= 35.0 and current >= 2.0
        ):
            anomaly_level = "elevated"

    return {
        "current": round(current, 4 if current < 20.0 else 2),
        "baseline_avg": round(baseline_avg, 4 if baseline_avg < 20.0 else 2),
        "min_val": round(min_val, 4 if min_val < 20.0 else 2),
        "max_val": round(max_val, 4 if max_val < 20.0 else 2),
        "delta_pct": delta_pct,
        "z_score": z_score,
        "anomaly_level": anomaly_level,
        "sample_count": len(clean),
    }


def _avg_or_none(vals: list[float]) -> float | None:
    if not vals:
        return None
    return round(sum(vals) / len(vals), 2)


def query_telemetry_timeseries(
    session: Session,
    *,
    scope: str = "korea_impact",
    window: str = "24h",
    now: datetime | None = None,
    gfw_daily_series: Sequence[Mapping[str, Any]] | None = None,
    market_history_30d: Mapping[str, Mapping[str, float]] | None = None,
) -> dict[str, Any]:
    """Return bucketed telemetry history, GFW/market historical curves, and baseline anomaly summaries."""
    eff_scope = _normalize_telemetry_scope(scope)
    eff_window = window if window in _TELEMETRY_WINDOW_HOURS else "24h"
    hours = _TELEMETRY_WINDOW_HOURS[eff_window]
    bucket_sec = _TELEMETRY_BUCKET_MINUTES[eff_window] * 60
    ts = ensure_utc(now, field_name="now") or utc_now()
    cutoff = ts - timedelta(hours=hours)

    rows = list(
        session.scalars(
            select(TelemetrySnapshot)
            .where(
                TelemetrySnapshot.scope == eff_scope,
                TelemetrySnapshot.recorded_at >= cutoff,
            )
            .order_by(TelemetrySnapshot.recorded_at.asc())
        )
    )

    buckets: dict[int, list[TelemetrySnapshot]] = {}
    for r in rows:
        rec_dt = ensure_utc(r.recorded_at, field_name="recorded_at")
        if rec_dt is None:
            continue
        b_idx = int(rec_dt.timestamp() // bucket_sec)
        buckets.setdefault(b_idx, []).append(r)

    def _collect_num(items: list[TelemetrySnapshot], attr: str) -> list[float]:
        out: list[float] = []
        for item in items:
            val = getattr(item, attr, None)
            if val is not None:
                out.append(float(val))
        return out

    points: list[dict[str, Any]] = []
    for b_idx in sorted(buckets.keys()):
        group = buckets[b_idx]
        rep_dt = datetime.fromtimestamp(b_idx * bucket_sec, tz=timezone.utc)
        kst_dt = rep_dt.astimezone(timezone(timedelta(hours=9)))
        label = kst_dt.strftime("%m/%d %H:%M") if eff_window in ("24h", "48h") else kst_dt.strftime("%m/%d")
        if eff_window == "7d":
            label = kst_dt.strftime("%m/%d %H시")

        points.append(
            {
                "timestamp": rep_dt.isoformat().replace("+00:00", "Z"),
                "label": label,
                "military_count": max((float(x.military_count) for x in group), default=None),
                "civilian_count": _avg_or_none(_collect_num(group, "civilian_count")),
                "gps_low_nacp_count": max((int(x.gps_low_nacp_count) for x in group), default=0),
                "coastal_ais_count": _avg_or_none(_collect_num(group, "coastal_ais_count")),
                "aisstream_sample_count": _avg_or_none(_collect_num(group, "aisstream_sample_count")),
                "tanker_count": max((int(x.tanker_count) for x in group), default=0),
                "korea_tanker_count": max((int(x.korea_tanker_count) for x in group), default=0),
                "warship_count": max((int(x.warship_count) for x in group), default=0),
                "gfw_chn_fishing_hours": _avg_or_none(_collect_num(group, "gfw_chn_fishing_hours")),
                "gfw_sar_dark_detections": max(
                    (int(x.gfw_sar_dark_detections) for x in group if x.gfw_sar_dark_detections is not None),
                    default=None,
                ),
                "gfw_presence_cells": _avg_or_none(_collect_num(group, "gfw_presence_cells")),
                "earthquake_count": max((int(x.earthquake_count) for x in group), default=0),
                "space_weather_kp": max(
                    (float(x.space_weather_kp) for x in group if x.space_weather_kp is not None),
                    default=None,
                ),
                "brent_crude": _avg_or_none(_collect_num(group, "brent_crude")),
                "usd_krw": _avg_or_none(_collect_num(group, "usd_krw")),
                "kospi": _avg_or_none(_collect_num(group, "kospi")),
            }
        )

    gfw_days_limit = 30 if eff_window == "30d" else 7
    gfw_series = [
        {
            "date": str(item.get("date") or ""),
            "label": str(item.get("date") or "")[5:].replace("-", "/"),
            "chn_fishing_hours": item.get("chn_fishing_hours"),
            "chn_cell_count": item.get("chn_cell_count"),
            "sar_dark_detections": item.get("sar_dark_detections"),
            "presence_hours": item.get("presence_hours"),
            "presence_cell_count": item.get("presence_cell_count"),
        }
        for item in (gfw_daily_series or [])[-gfw_days_limit:]
        if item.get("date")
    ]

    sorted_mkt_keys = sorted(market_history_30d.keys()) if market_history_30d else []
    has_hourly_mkt = any(len(str(k)) > 10 for k in sorted_mkt_keys)
    if eff_window == "30d":
        selected_mkt_keys = sorted_mkt_keys[-30:]
    elif eff_window == "7d":
        selected_mkt_keys = sorted_mkt_keys[-7:]
    elif has_hourly_mkt:
        target_hours = 24 if eff_window == "24h" else 48
        kst_cutoff_str = (
            (ts - timedelta(hours=target_hours))
            .astimezone(timezone(timedelta(hours=9)))
            .strftime("%Y-%m-%d %H:%M")
        )
        within_cutoff = [k for k in sorted_mkt_keys if str(k) >= kst_cutoff_str]
        min_expected = 12 if eff_window == "24h" else 24
        if len(within_cutoff) >= min_expected:
            selected_mkt_keys = within_cutoff[-target_hours:]
        else:
            selected_mkt_keys = sorted_mkt_keys[-target_hours:]
    else:
        selected_mkt_keys = sorted_mkt_keys[-5:]

    market_series: list[dict[str, Any]] = []
    if market_history_30d:
        for d_str in selected_mkt_keys:
            vals = market_history_30d[d_str]
            market_series.append(
                {
                    "date": d_str,
                    "label": d_str[5:].replace("-", "/"),
                    "brent_crude": vals.get("brent_crude"),
                    "lng_ng": vals.get("lng_ng"),
                    "heating_oil": vals.get("heating_oil"),
                    "usd_krw": vals.get("usd_krw"),
                    "kospi": vals.get("kospi"),
                    "dxy": vals.get("dxy"),
                    "eur_usd": vals.get("eur_usd"),
                    "usd_jpy": vals.get("usd_jpy"),
                    "usd_cny": vals.get("usd_cny"),
                    "gbp_usd": vals.get("gbp_usd"),
                    "usd_rub": vals.get("usd_rub"),
                    "usd_chf": vals.get("usd_chf"),
                    "usd_cad": vals.get("usd_cad"),
                    "aud_usd": vals.get("aud_usd"),
                }
            )

    raw_or_pts_for_summary = (
        points
        if len(points) >= 3
        else [
            {
                "military_count": float(r.military_count),
                "gps_low_nacp_count": int(r.gps_low_nacp_count),
                "tanker_count": int(r.tanker_count),
                "korea_tanker_count": int(r.korea_tanker_count),
                "warship_count": int(r.warship_count),
                "coastal_ais_count": float(r.coastal_ais_count) if r.coastal_ais_count is not None else None,
                "aisstream_sample_count": float(r.aisstream_sample_count),
                "earthquake_count": int(r.earthquake_count),
                "gfw_chn_fishing_hours": float(r.gfw_chn_fishing_hours) if r.gfw_chn_fishing_hours is not None else None,
                "gfw_sar_dark_detections": int(r.gfw_sar_dark_detections) if r.gfw_sar_dark_detections is not None else None,
                "gfw_presence_cells": float(r.gfw_presence_cells) if r.gfw_presence_cells is not None else None,
                "brent_crude": float(r.brent_crude) if r.brent_crude is not None else None,
                "usd_krw": float(r.usd_krw) if r.usd_krw is not None else None,
                "kospi": float(r.kospi) if r.kospi is not None else None,
            }
            for r in rows
        ]
    )

    summaries: dict[str, dict[str, Any]] = {
        "military_count": _compute_metric_summary([p["military_count"] for p in raw_or_pts_for_summary]),
        "gps_low_nacp_count": _compute_metric_summary([p["gps_low_nacp_count"] for p in raw_or_pts_for_summary]),
        "tanker_count": _compute_metric_summary([p["tanker_count"] for p in raw_or_pts_for_summary]),
        "korea_tanker_count": _compute_metric_summary([p["korea_tanker_count"] for p in raw_or_pts_for_summary]),
        "warship_count": _compute_metric_summary([p["warship_count"] for p in raw_or_pts_for_summary]),
        "coastal_ais_count": _compute_metric_summary([p["coastal_ais_count"] for p in raw_or_pts_for_summary]),
        "aisstream_sample_count": _compute_metric_summary([p["aisstream_sample_count"] for p in raw_or_pts_for_summary]),
        "earthquake_count": _compute_metric_summary([p["earthquake_count"] for p in raw_or_pts_for_summary]),
        "brent_crude": _compute_metric_summary(
            [m.get("brent_crude") for m in market_series]
            if len([m for m in market_series if m.get("brent_crude") is not None]) >= 2
            else [p["brent_crude"] for p in raw_or_pts_for_summary],
            min_abs_pct_for_anomaly=3.0,
        ),
        "lng_ng": _compute_metric_summary([m.get("lng_ng") for m in market_series], min_abs_pct_for_anomaly=4.5),
        "heating_oil": _compute_metric_summary([m.get("heating_oil") for m in market_series], min_abs_pct_for_anomaly=3.5),
        "usd_krw": _compute_metric_summary(
            [m.get("usd_krw") for m in market_series]
            if len([m for m in market_series if m.get("usd_krw") is not None]) >= 2
            else [p["usd_krw"] for p in raw_or_pts_for_summary],
            min_abs_pct_for_anomaly=1.5,
        ),
        "kospi": _compute_metric_summary(
            [m.get("kospi") for m in market_series]
            if len([m for m in market_series if m.get("kospi") is not None]) >= 2
            else [p["kospi"] for p in raw_or_pts_for_summary],
            min_abs_pct_for_anomaly=2.5,
        ),
        "dxy": _compute_metric_summary([m.get("dxy") for m in market_series], min_abs_pct_for_anomaly=1.5),
        "eur_usd": _compute_metric_summary([m.get("eur_usd") for m in market_series], min_abs_pct_for_anomaly=1.5),
        "usd_jpy": _compute_metric_summary([m.get("usd_jpy") for m in market_series], min_abs_pct_for_anomaly=1.5),
        "usd_cny": _compute_metric_summary([m.get("usd_cny") for m in market_series], min_abs_pct_for_anomaly=1.2),
        "gbp_usd": _compute_metric_summary([m.get("gbp_usd") for m in market_series], min_abs_pct_for_anomaly=1.5),
        "usd_rub": _compute_metric_summary([m.get("usd_rub") for m in market_series], min_abs_pct_for_anomaly=3.0),
        "usd_chf": _compute_metric_summary([m.get("usd_chf") for m in market_series], min_abs_pct_for_anomaly=1.5),
        "usd_cad": _compute_metric_summary([m.get("usd_cad") for m in market_series], min_abs_pct_for_anomaly=1.5),
        "aud_usd": _compute_metric_summary([m.get("aud_usd") for m in market_series], min_abs_pct_for_anomaly=2.0),
    }

    if gfw_series:
        summaries["gfw_chn_fishing_hours"] = _compute_metric_summary(
            [g.get("chn_fishing_hours") for g in gfw_series]
        )
        summaries["gfw_sar_dark_detections"] = _compute_metric_summary(
            [g.get("sar_dark_detections") for g in gfw_series]
        )
        summaries["gfw_presence_hours"] = _compute_metric_summary(
            [g.get("presence_hours") for g in gfw_series]
        )
    else:
        summaries["gfw_chn_fishing_hours"] = _compute_metric_summary(
            [p["gfw_chn_fishing_hours"] for p in raw_or_pts_for_summary]
        )
        summaries["gfw_sar_dark_detections"] = _compute_metric_summary(
            [p["gfw_sar_dark_detections"] for p in raw_or_pts_for_summary]
        )
        summaries["gfw_presence_hours"] = _compute_metric_summary(
            [p["gfw_presence_cells"] for p in raw_or_pts_for_summary]
        )

    return {
        "scope": eff_scope,
        "window": eff_window,
        "sample_count": len(rows),
        "bucket_minutes": _TELEMETRY_BUCKET_MINUTES[eff_window],
        "points": points,
        "gfw_series": gfw_series,
        "market_series": market_series,
        "summaries": summaries,
        "updated_at": ts.isoformat().replace("+00:00", "Z"),
    }



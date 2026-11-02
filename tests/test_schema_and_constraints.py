"""PostgreSQL schema, constraints, checkpoint atomicity, and `FOR UPDATE SKIP LOCKED` tests (T01)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import Engine, inspect, select
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.orm import Session, sessionmaker

from war_alarm.db.models import (
    AlertDelivery,
    AlertOutbox,
    EventAssessment,
    Incident,
    IncidentSource,
    Source,
    SourceRecord,
    SourceState,
)
from war_alarm.db.repositories import (
    claim_alert_outbox_batch,
    claim_source_records_for_processing,
    complete_alert_delivery,
    persist_records_and_advance_checkpoint,
    record_assessment_and_enqueue_alerts,
    record_collection_failure,
)
from war_alarm.db.session import session_scope
from war_alarm.domain.enums import (
    AlertDeliveryResult,
    AlertOutboxStatus,
    AssessmentAction,
    ParserType,
    RecordProcessingStatus,
    SeverityLevel,
    SourceHealthStatus,
    SourceType,
    VerificationStatus,
)
from war_alarm.domain.keys import compute_dedupe_key
from war_alarm.domain.models import (
    AlertOutboxItemInput,
    AssessmentDecision,
    RawRecordCandidate,
)

pytestmark = pytest.mark.postgres

EXPECTED_TABLES = {
    "sources",
    "source_state",
    "source_records",
    "incidents",
    "incident_sources",
    "event_assessments",
    "alert_outbox",
    "alert_deliveries",
    "collection_runs",
    "pipeline_stage_heartbeats",
}


def _seed_source(session: Session, source_id: str = "mofa_notices") -> Source:
    source = Source(
        id=source_id,
        name="MOFA Travel Safety Notices",
        url="https://www.0404.go.kr/rss/notices.xml",
        source_type=SourceType.OFFICIAL_FEED,
        parser_type=ParserType.OFFICIAL,
        poll_interval_seconds=180,
        is_enabled=True,
        is_official=True,
    )
    session.add(source)
    session.flush()
    return source


def test_alembic_upgrade_downgrade_and_nine_tables_present(
    pg_engine: Engine,
    alembic_config: AlembicConfig,
) -> None:
    inspector = inspect(pg_engine)
    existing_tables = set(inspector.get_table_names())
    assert EXPECTED_TABLES.issubset(existing_tables)

    # Verify downgrade to base and upgrade back to head cleanly
    command.downgrade(alembic_config, "base")
    after_downgrade = set(inspect(pg_engine).get_table_names())
    assert EXPECTED_TABLES.isdisjoint(after_downgrade)

    command.upgrade(alembic_config, "head")
    after_upgrade = set(inspect(pg_engine).get_table_names())
    assert EXPECTED_TABLES.issubset(after_upgrade)


def test_utc_timestamp_columns_reject_naive_and_preserve_three_distinct_times(
    pg_session_factory: sessionmaker[Session],
) -> None:
    kst = timezone(timedelta(hours=9))
    pub_dt = datetime(2026, 10, 29, 18, 0, tzinfo=kst)
    obs_dt = datetime(2026, 10, 29, 18, 10, tzinfo=kst)
    evt_dt = datetime(2026, 10, 29, 17, 30, tzinfo=kst)

    with session_scope(pg_session_factory) as session:
        _seed_source(session, "utc_test_src")
        rec = SourceRecord(
            source_id="utc_test_src",
            external_id="utc-1",
            title="Official shelter advisory",
            published_at=pub_dt,
            observed_at=obs_dt,
            event_time=evt_dt,
            dedupe_key=compute_dedupe_key(source_id="utc_test_src", external_id="utc-1"),
        )
        session.add(rec)

    with session_scope(pg_session_factory) as session:
        loaded = session.scalar(
            select(SourceRecord).where(SourceRecord.external_id == "utc-1")
        )
        assert loaded is not None
        assert loaded.published_at == datetime(2026, 10, 29, 9, 0, tzinfo=timezone.utc)
        assert loaded.observed_at == datetime(2026, 10, 29, 9, 10, tzinfo=timezone.utc)
        assert loaded.event_time == datetime(2026, 10, 29, 8, 30, tzinfo=timezone.utc)

    # Naive datetime must be rejected by UTCDateTime TypeDecorator
    with pytest.raises((StatementError, ValueError)):
        with session_scope(pg_session_factory) as session:
            bad = SourceRecord(
                source_id="utc_test_src",
                external_id="utc-naive",
                title="Naive timestamp record",
                observed_at=datetime(2026, 10, 29, 12, 0, 0),  # naive!
                dedupe_key="ext:naive",
            )
            session.add(bad)


def test_source_records_unique_constraints_block_duplicates_with_and_without_external_id(
    pg_session_factory: sessionmaker[Session],
) -> None:
    now = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)

    with session_scope(pg_session_factory) as session:
        _seed_source(session, "dup_src")
        session.add(
            SourceRecord(
                source_id="dup_src",
                external_id="EXT-100",
                url="https://example.gov/a",
                title="First record",
                observed_at=now,
                dedupe_key="ext:custom-key-1",
            )
        )

    # 1. Same (source_id, external_id) even with different dedupe_key must fail via partial unique index
    with pytest.raises(IntegrityError):
        with session_scope(pg_session_factory) as session:
            session.add(
                SourceRecord(
                    source_id="dup_src",
                    external_id="EXT-100",
                    url="https://example.gov/b",
                    title="Duplicate external_id record",
                    observed_at=now,
                    dedupe_key="ext:custom-key-2",
                )
            )

    # 2. Source without external_id (external_id=None): duplicate (source_id, dedupe_key) must fail
    no_ext_key = compute_dedupe_key(
        source_id="dup_src",
        external_id=None,
        url="https://example.gov/notice/55?utm_source=rss",
        title="Notice 55",
    )
    with session_scope(pg_session_factory) as session:
        session.add(
            SourceRecord(
                source_id="dup_src",
                external_id=None,
                url="https://example.gov/notice/55?utm_source=rss",
                title="Notice 55",
                observed_at=now,
                dedupe_key=no_ext_key,
            )
        )

    with pytest.raises(IntegrityError):
        with session_scope(pg_session_factory) as session:
            session.add(
                SourceRecord(
                    source_id="dup_src",
                    external_id=None,
                    url="https://example.gov/notice/55",
                    title="Notice 55 re-fetched",
                    observed_at=now,
                    dedupe_key=no_ext_key,
                )
            )


def test_checkpoint_advancement_atomicity_pagination_and_reprocessing_idempotency(
    pg_session_factory: sessionmaker[Session],
) -> None:
    t0 = datetime(2026, 10, 29, 10, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 10, 29, 10, 5, tzinfo=timezone.utc)

    with session_scope(pg_session_factory) as session:
        _seed_source(session, "rss_src")

    batch_page_1 = [
        RawRecordCandidate(
            source_id="rss_src",
            external_id="item-1",
            url="https://example.gov/1",
            title="Advisory 1",
            published_at=t0,
            observed_at=t0,
        ),
        RawRecordCandidate(
            source_id="rss_src",
            external_id="item-2",
            url="https://example.gov/2",
            title="Advisory 2",
            published_at=t1,
            observed_at=t1,
        ),
    ]

    # Step 1: Pagination in progress (has_more=True) -> checkpoint must NOT finalize, only pagination_cursor updates
    with session_scope(pg_session_factory) as session:
        inserted = persist_records_and_advance_checkpoint(
            session,
            source_id="rss_src",
            records=batch_page_1,
            next_checkpoint="ckpt-final-should-not-set-yet",
            pagination_cursor="page-2-token",
            has_more=True,
            attempted_at=t1,
        )
        assert inserted == 2

    with session_scope(pg_session_factory) as session:
        state = session.get(SourceState, "rss_src")
        assert state is not None
        assert state.checkpoint is None
        assert state.pagination_cursor == "page-2-token"

    # Step 2: Final page with overlap (item-2 repeated + item-3 new, has_more=False) -> checkpoint finalizes
    batch_page_2 = [
        batch_page_1[1],  # overlapping duplicate item-2
        RawRecordCandidate(
            source_id="rss_src",
            external_id="item-3",
            url="https://example.gov/3",
            title="Advisory 3",
            published_at=t1,
            observed_at=t1,
        ),
    ]
    with session_scope(pg_session_factory) as session:
        inserted = persist_records_and_advance_checkpoint(
            session,
            source_id="rss_src",
            records=batch_page_2,
            next_checkpoint="ckpt-2026-10-29T10:05:00Z",
            has_more=False,
            etag='"etag-v1"',
            attempted_at=t1,
        )
        assert inserted == 1  # only item-3 is newly inserted

    # Step 3: Simulate failure/rollback mid-transaction -> previous checkpoint must remain intact
    with pytest.raises(RuntimeError, match="Simulated crash before commit"):
        with session_scope(pg_session_factory) as session:
            persist_records_and_advance_checkpoint(
                session,
                source_id="rss_src",
                records=[
                    RawRecordCandidate(
                        source_id="rss_src",
                        external_id="item-4",
                        title="Advisory 4",
                        observed_at=t1,
                    )
                ],
                next_checkpoint="ckpt-UNCOMMITTED",
                has_more=False,
                attempted_at=t1,
            )
            raise RuntimeError("Simulated crash before commit")

    with session_scope(pg_session_factory) as session:
        state = session.get(SourceState, "rss_src")
        assert state is not None
        assert state.checkpoint == "ckpt-2026-10-29T10:05:00Z"
        assert state.pagination_cursor is None
        total_records = session.query(SourceRecord).filter_by(source_id="rss_src").count()
        assert total_records == 3

        # Step 4: Collection failure updates failure counters without touching checkpoint
        record_collection_failure(
            session,
            source_id="rss_src",
            error_message="HTTP 503 Service Unavailable",
            next_retry_at=t1 + timedelta(seconds=15),
            health_status=SourceHealthStatus.DEGRADED,
            attempted_at=t1 + timedelta(seconds=10),
        )
        assert state.checkpoint == "ckpt-2026-10-29T10:05:00Z"
        assert state.consecutive_failures == 1


def test_assessment_and_alert_outbox_same_transaction_and_idempotency(
    pg_session_factory: sessionmaker[Session],
) -> None:
    now = datetime(2026, 10, 29, 14, 0, tzinfo=timezone.utc)

    with session_scope(pg_session_factory) as session:
        _seed_source(session, "official_src")
        rec = SourceRecord(
            source_id="official_src",
            external_id="evac-1",
            title="Official Evacuation Directive",
            observed_at=now,
            dedupe_key="ext:evac-1",
        )
        inc = Incident(
            representative_title="Official Evacuation Directive",
            incident_type="evacuation_order",
            region="Region-A",
            first_observed_at=now,
            last_observed_at=now,
        )
        session.add_all([rec, inc])
        session.flush()
        session.add(
            IncidentSource(
                incident_id=inc.id,
                source_record_id=rec.id,
                link_reason="primary_official_record",
                linked_at=now,
            )
        )
        incident_id = inc.id

    decision = AssessmentDecision(
        incident_id=incident_id,
        rule_id="R001",
        rule_version="1.0.0",
        verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
        severity=SeverityLevel.CRITICAL,
        action=AssessmentAction.URGENT_ALERT,
        decision_reason="Active official evacuation directive",
        matched_conditions={"official": True, "type": "evacuation_order"},
        assessed_at=now,
    )
    alert_item = AlertOutboxItemInput(
        incident_id=incident_id,
        channel="telegram",
        action=AssessmentAction.URGENT_ALERT,
        policy_version="R001:1.0.0",
        change_identifier="initial",
        payload={"title": "Official Evacuation Directive"},
    )

    with session_scope(pg_session_factory) as session:
        _, created = record_assessment_and_enqueue_alerts(
            session,
            decision=decision,
            alert_inputs=[alert_item],
        )
        assert len(created) == 1

    # Re-evaluating the same incident with the same alert idempotency key must suppress duplicate outbox rows
    with session_scope(pg_session_factory) as session:
        _, created_again = record_assessment_and_enqueue_alerts(
            session,
            decision=decision,
            alert_inputs=[alert_item],
        )
        assert len(created_again) == 0
        total_outbox = session.query(AlertOutbox).filter_by(incident_id=incident_id).count()
        assert total_outbox == 1


def test_for_update_skip_locked_and_lock_expiry_recovery_across_concurrent_sessions(
    pg_session_factory: sessionmaker[Session],
) -> None:
    base_time = datetime(2026, 10, 29, 15, 0, tzinfo=timezone.utc)

    with session_scope(pg_session_factory) as session:
        _seed_source(session, "lock_src")
        inc = Incident(
            representative_title="Travel Warning Upgraded",
            incident_type="travel_alert",
            first_observed_at=base_time,
            last_observed_at=base_time,
        )
        session.add(inc)
        session.flush()

        # Enqueue 2 pending alerts and 1 stuck 'processing' alert whose lock has expired
        job1 = AlertOutbox(
            incident_id=inc.id,
            channel="telegram",
            idempotency_key="alert:1:telegram:urgent:v1:init",
            status=AlertOutboxStatus.PENDING,
            next_attempt_at=base_time,
            payload={"seq": 1},
            created_at=base_time,
            updated_at=base_time,
        )
        job2 = AlertOutbox(
            incident_id=inc.id,
            channel="slack",
            idempotency_key="alert:1:slack:urgent:v1:init",
            status=AlertOutboxStatus.PENDING,
            next_attempt_at=base_time + timedelta(seconds=1),
            payload={"seq": 2},
            created_at=base_time,
            updated_at=base_time,
        )
        job3_expired_lock = AlertOutbox(
            incident_id=inc.id,
            channel="webhook",
            idempotency_key="alert:1:webhook:urgent:v1:init",
            status=AlertOutboxStatus.PROCESSING,
            attempt_count=1,
            next_attempt_at=base_time - timedelta(minutes=5),
            locked_until=base_time - timedelta(seconds=10),  # expired!
            payload={"seq": 3},
            created_at=base_time,
            updated_at=base_time,
        )
        session.add_all([job1, job2, job3_expired_lock])
        session.flush()
        job1_id, job2_id, job3_id = job1.id, job2.id, job3_expired_lock.id

    # Open two concurrent PostgreSQL sessions to verify FOR UPDATE SKIP LOCKED
    worker_a = pg_session_factory()
    worker_b = pg_session_factory()
    try:
        claimed_a = claim_alert_outbox_batch(
            worker_a,
            batch_size=2,
            lock_duration_seconds=120,
            now=base_time + timedelta(seconds=5),
        )
        claimed_a_ids = [j.id for j in claimed_a]
        # Worker A claims job3 (oldest next_attempt_at with expired lock) and job1
        assert claimed_a_ids == [job3_id, job1_id]

        # Before Worker A commits, Worker B claims with SKIP LOCKED -> must only get job2!
        claimed_b = claim_alert_outbox_batch(
            worker_b,
            batch_size=2,
            lock_duration_seconds=120,
            now=base_time + timedelta(seconds=5),
        )
        claimed_b_ids = [j.id for j in claimed_b]
        assert claimed_b_ids == [job2_id]

        worker_a.commit()
        worker_b.commit()
    finally:
        worker_a.close()
        worker_b.close()

    # Complete deliveries in short post-HTTP transactions:
    # - job1 succeeds -> SENT
    # - job2 fails transiently (attempt 1 of 2) -> RETRY_WAIT
    # - job3 fails transiently on final attempt (attempt 2 of 2) -> DEAD_LETTER
    with session_scope(pg_session_factory) as session:
        done1 = complete_alert_delivery(
            session,
            outbox_id=job1_id,
            result=AlertDeliveryResult.SUCCESS,
            max_attempts=2,
            external_message_id="tg-msg-999",
            attempted_at=base_time + timedelta(seconds=10),
        )
        assert done1.status == AlertOutboxStatus.SENT
        assert done1.sent_at == base_time + timedelta(seconds=10)
        assert done1.locked_until is None

        done2 = complete_alert_delivery(
            session,
            outbox_id=job2_id,
            result=AlertDeliveryResult.TRANSIENT_FAILURE,
            max_attempts=2,
            next_retry_at=base_time + timedelta(seconds=60),
            error_message="HTTP 502 Bad Gateway",
            attempted_at=base_time + timedelta(seconds=10),
        )
        assert done2.status == AlertOutboxStatus.RETRY_WAIT
        assert done2.attempt_count == 1

        done3 = complete_alert_delivery(
            session,
            outbox_id=job3_id,
            result=AlertDeliveryResult.TRANSIENT_FAILURE,
            max_attempts=2,
            error_message="Connection reset by peer",
            attempted_at=base_time + timedelta(seconds=10),
        )
        assert done3.status == AlertOutboxStatus.DEAD_LETTER
        assert done3.attempt_count == 2

        deliveries = session.scalars(select(AlertDelivery)).all()
        assert len(deliveries) == 3


def test_source_records_persistent_queue_skip_locked_and_lock_expiry(
    pg_session_factory: sessionmaker[Session],
) -> None:
    t0 = datetime(2026, 10, 29, 16, 0, tzinfo=timezone.utc)

    with session_scope(pg_session_factory) as session:
        _seed_source(session, "queue_src")
        r1 = SourceRecord(
            source_id="queue_src",
            external_id="q-1",
            title="Item 1",
            observed_at=t0,
            processing_status=RecordProcessingStatus.PENDING,
            dedupe_key="ext:q-1",
        )
        r2_expired = SourceRecord(
            source_id="queue_src",
            external_id="q-2",
            title="Item 2 (expired lock)",
            observed_at=t0 - timedelta(minutes=1),
            processing_status=RecordProcessingStatus.PROCESSING,
            locked_until=t0 - timedelta(seconds=1),
            dedupe_key="ext:q-2",
        )
        session.add_all([r1, r2_expired])
        session.flush()
        r1_id, r2_id = r1.id, r2_expired.id

    s1 = pg_session_factory()
    s2 = pg_session_factory()
    try:
        claimed_1 = claim_source_records_for_processing(s1, batch_size=1, now=t0)
        assert [r.id for r in claimed_1] == [r2_id]

        claimed_2 = claim_source_records_for_processing(s2, batch_size=1, now=t0)
        assert [r.id for r in claimed_2] == [r1_id]

        s1.commit()
        s2.commit()
    finally:
        s1.close()
        s2.close()

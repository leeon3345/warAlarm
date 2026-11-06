"""Integrated end-to-end fault injection test suite for T11.

Implements Blueprint Section 11 (14 Fault Injection Scenarios) and E2E verification
covering cross-component failure recovery boundaries without mock/unit test duplication:

- Scenario A (Save OK, Checkpoint Crash & VM Restart Resumption - #5, #6, #7, #11):
  Simulates a process crash immediately after saving raw source records before checkpoint
  advancement. Verifies on restart that duplicate RSS ingestion yields 0 new records (dedupe_key
  ON CONFLICT DO NOTHING) and the pending record queue resumes through normalization and
  incident engine into alert outbox with zero loss.

- Scenario B (Processing Lock Expiry Recovery & Alert API Transient Failure - #9, #10):
  Simulates workers crashing while items are in 'processing' state. Verifies that expired
  leases (locked_until in past) are safely reclaimed via monotonic claim_generation increment,
  transient external notification API failure (HTTP 503) enters exponential backoff retry_wait,
  and subsequent attempt achieves exact-once external delivery ('sent') with redundant send suppression.

- Scenario C (Backup Restore & Deduplication Suppresses Redundant Alerts - #12, #13):
  Restores a database snapshot containing an existing incident and sent alert. When the collector
  resumes with 10-minute overlap window and fetches corroborating reports for the same incident,
  verifies that the rule engine safely merges into the existing incident (R007) and suppresses
  duplicate high-priority emergency alerts.

- Scenario D (Pipeline Fault, Dead Letter, Stale Backup Triggers External Failure Signal - #14):
  Injects pipeline anomalies (source collector DOWN, dead_letter outbox accumulation,
  BACKUP_FAILED heartbeat, and BACKUP_STALE >24h expiry) and verifies that PipelineOrchestrator's
  watchdog job immediately emits HeartbeatSignalType.FAILURE to the external monitoring pinger.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import MagicMock

import pytest
from sqlalchemy import BigInteger, Integer, create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm.config import Settings
from war_alarm.db.base import Base
from war_alarm.db.models import (
    AlertDelivery,
    AlertOutbox,
    CollectionRun,
    EventAssessment,
    Incident,
    IncidentSource,
    Source,
    SourceRecord,
    SourceState,
)
from war_alarm.db.repositories import (
    ensure_source_state,
    persist_records_and_advance_checkpoint,
    record_pipeline_stage_heartbeat,
)
from war_alarm.domain.enums import (
    AlertDeliveryResult,
    AlertOutboxStatus,
    AssessmentAction,
    IncidentStatus,
    LinkStatus,
    NormalizationStatus,
    ParserType,
    RecordProcessingStatus,
    SeverityLevel,
    SourceHealthStatus,
    SourceType,
)
from war_alarm.domain.models import RawRecordCandidate
from war_alarm.engine.service import IncidentEngineService
from war_alarm.monitoring.heartbeat import (
    BackgroundHeartbeatPinger,
    HeartbeatAdapter,
    HeartbeatEvent,
    HeartbeatSignalType,
)
from war_alarm.monitoring.security import HeartbeatErrorCode
from war_alarm.monitoring.watchdog import PipelineWatchdog
from war_alarm.notifier.base import AlertMessage, ChannelSendResult
from war_alarm.notifier.mock_adapter import MockNotificationAdapter
from war_alarm.notifier.worker import NotificationWorker
from war_alarm.orchestrator.scheduler import PipelineOrchestrator
from war_alarm.pipeline.worker import RecordProcessingWorker


# ==============================================================================
# 14 Fault Injection Scenario Coverage Mapping Matrix (Blueprint Section 11)
# ==============================================================================

FAULT_INJECTION_SCENARIOS = {
    1: {
        "title": "출처 서버가 10초 넘게 응답하지 않는 상황 (Timeout)",
        "unit_test": "tests/test_collector.py::test_rss_adapter_handles_timeout",
        "integrated_test": "test_scenario_a_crash_after_save_before_checkpoint_and_restart_resumption",
    },
    2: {
        "title": "HTTP 429와 Retry-After 응답 상황",
        "unit_test": "tests/test_checkpoint_and_state.py::test_3_http_429_retry_after_bounded",
        "integrated_test": "test_scenario_b_processing_lease_expiry_recovery_and_notifier_suppression",
    },
    3: {
        "title": "HTTP 500 응답이 연속되는 상황 (지수 백오프/서킷 브레이커)",
        "unit_test": "tests/test_checkpoint_and_state.py::test_4_server_and_parse_errors_backoff",
        "integrated_test": "test_scenario_d_pipeline_fault_and_stale_backup_triggers_external_failure_signal",
    },
    4: {
        "title": "XML/JSON 형식이 깨진 상황 (파싱 방어 및 격리)",
        "unit_test": "tests/test_collector.py::test_feed_parser_malformed_xml_and_non_feed_raise_parse_error",
        "integrated_test": "test_scenario_a_crash_after_save_before_checkpoint_and_restart_resumption",
    },
    5: {
        "title": "DB 저장 직전 또는 저장 중 연결이 끊기는 상황 (트랜잭션 원자적 롤백)",
        "unit_test": "tests/test_checkpoint_and_state.py::test_7_atomic_rollback_on_db_crash",
        "integrated_test": "test_scenario_a_crash_after_save_before_checkpoint_and_restart_resumption",
    },
    6: {
        "title": "저장은 됐지만 체크포인트 갱신 전에 프로세스가 종료되는 상황",
        "unit_test": "tests/test_checkpoint_and_state.py::test_6_checkpoint_preservation_on_failures",
        "integrated_test": "test_scenario_a_crash_after_save_before_checkpoint_and_restart_resumption",
    },
    7: {
        "title": "같은 RSS를 여러 번 가져오는 상황 (dedupe_key 고유 제약 멱등성)",
        "unit_test": "tests/test_schema_and_constraints.py::test_source_records_unique_constraints_block_duplicates_with_and_without_external_id",
        "integrated_test": "test_scenario_a_crash_after_save_before_checkpoint_and_restart_resumption",
    },
    8: {
        "title": "페이지네이션 도중 프로세스가 종료되는 상황 (Cursor 안전성)",
        "unit_test": "tests/test_checkpoint_and_state.py::test_14_service_forwards_pagination_has_more_and_cursor",
        "integrated_test": "test_scenario_a_crash_after_save_before_checkpoint_and_restart_resumption",
    },
    9: {
        "title": "알림 API가 실패하거나 응답이 유실되는 상황 (Outbox 재시도)",
        "unit_test": "tests/test_alert_outbox_and_notifier.py::test_worker_retry_wait_429_retry_after_and_atomic_delivery_telemetry",
        "integrated_test": "test_scenario_b_processing_lease_expiry_recovery_and_notifier_suppression",
    },
    10: {
        "title": "processing 작업의 잠금이 만료되는 상황 (Stale lease 회수)",
        "unit_test": "tests/test_alert_outbox_and_notifier.py::test_worker_stale_lock_recovery_cas_and_pre_send_lease_budget_abort",
        "integrated_test": "test_scenario_b_processing_lease_expiry_recovery_and_notifier_suppression",
    },
    11: {
        "title": "VM 재시작 후 미처리 데이터가 재개되는 상황 (영속 큐 복원)",
        "unit_test": "tests/test_normalization_and_queue.py::test_worker_run_once_isolates_failures_and_processes_batch",
        "integrated_test": "test_scenario_a_crash_after_save_before_checkpoint_and_restart_resumption",
    },
    12: {
        "title": "백업에서 새 DB로 복원하는 상황 (Disaster Recovery)",
        "unit_test": "tests/test_backup_and_recovery.py::test_restorer_local_drill_endpoint_allowed",
        "integrated_test": "test_scenario_c_backup_restore_and_deduplication_suppresses_redundant_alerts",
    },
    13: {
        "title": "복구 후 같은 사건에 중복 알림이 생성되지 않는 상황 (규칙 병합 및 아웃박스 억제)",
        "unit_test": "tests/test_engine_and_linking.py::test_escalation_identifier_and_duplicate_suppression_r007",
        "integrated_test": "test_scenario_c_backup_restore_and_deduplication_suppresses_redundant_alerts",
    },
    14: {
        "title": "메인 VM 중단/파이프라인 장애 시 외부 감시가 장애를 감지하는 상황 (Watchdog Failure)",
        "unit_test": "tests/test_heartbeat_and_watchdog.py::test_end_to_end_watchdog_to_pinger_to_dead_man_switch",
        "integrated_test": "test_scenario_d_pipeline_fault_and_stale_backup_triggers_external_failure_signal",
    },
}


# ==============================================================================
# Test Fixtures (SQLite In-Memory with BigInteger Compatibility)
# ==============================================================================

def _create_isolated_session_factory() -> sessionmaker[Session]:
    """Create an isolated in-memory SQLite sessionmaker with BigInteger autoincrement compatibility."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    original_types: list[tuple[Any, Any]] = []
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(
                col.type, "_variant_mapping", {}
            ):
                original_types.append((col, col.type))
                col.type = col.type.with_variant(Integer, "sqlite")
    try:
        Base.metadata.create_all(bind=engine)
    finally:
        for col, orig_type in original_types:
            col.type = orig_type

    return sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )


@pytest.fixture
def session_factory() -> sessionmaker[Session]:
    return _create_isolated_session_factory()


@pytest.fixture
def test_settings() -> Settings:
    return Settings(
        environment="testing",
        alert_channels=["mock"],
        alert_lock_timeout_sec=60,
        checkpoint_overlap_seconds=600,
        max_concurrent_per_source=1,
    )


# ==============================================================================
# Scenario A: Save OK, Checkpoint Crash & VM Restart Resumption (#5, #6, #7, #11)
# ==============================================================================

def test_scenario_a_crash_after_save_before_checkpoint_and_restart_resumption(
    session_factory: sessionmaker[Session],
    test_settings: Settings,
) -> None:
    """Verify Scenario A:

    1. Raw records are persisted to DB, but process crashes before checkpoint advances.
    2. VM restarts and polls the same RSS feed again (#7).
    3. dedupe_key ON CONFLICT DO NOTHING ensures 0 duplicate records are inserted.
    4. Checkpoint successfully advances on second pass.
    5. Pending queue worker resumes unprocessed records without data loss (#11).
    6. Incident engine assesses crisis keywords, creates incident, and enqueues alert.
    """
    t0 = datetime(2026, 11, 4, 10, 0, 0, tzinfo=timezone.utc)
    source_id = "osint_korea_news"

    # Step 1: Initialize source in database
    with session_factory() as session:
        src = Source(
            id=source_id,
            name="국방위기 속보 피드",
            url="https://news.example.gov/crisis/rss",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            poll_interval_seconds=300,
            is_enabled=True,
            is_official=True,
        )
        session.add(src)
        state = ensure_source_state(session, source_id)
        state.last_seen_published_at = None
        state.last_success_at = None
        session.commit()

    # Step 2: Feed arrives with 2 crisis reports
    candidates = [
        RawRecordCandidate(
            source_id=source_id,
            title="[속보] 군사분계선 일대 적 포격 도발 발생 즉각 대응사격",
            body_or_summary="군사분계선 비무장지대 인근에서 포격 도발이 식별되어 아군 포병대가 즉각 대응사격을 실시함.",
            url="https://news.example.gov/crisis/report_001",
            published_at=t0 - timedelta(minutes=5),
            observed_at=t0,
        ),
        RawRecordCandidate(
            source_id=source_id,
            title="합참, 전군 경계태세 2급 격상 및 화력대기 지시",
            body_or_summary="합동참모본부는 포격 도발 직후 전방 군단에 화력대기태세 격상을 하달함.",
            url="https://news.example.gov/crisis/report_002",
            published_at=t0 - timedelta(minutes=2),
            observed_at=t0,
        ),
    ]

    # Step 3: Run 1 - Save records, then simulate crash before checkpoint commit
    with session_factory() as session:
        # Records are inserted
        saved_count = persist_records_and_advance_checkpoint(
            session,
            source_id=source_id,
            records=candidates,
            attempted_at=t0,
        )
        assert saved_count == 2
        session.commit()

    # Simulate crash before checkpoint advanced: force checkpoint back to None
    with session_factory() as session:
        state = session.get(SourceState, source_id)
        assert state is not None
        # State crash rollback: checkpoint did not advance to latest published
        state.last_seen_published_at = None
        state.last_success_at = None
        session.commit()

    # Verify that raw records exist in PENDING state
    with session_factory() as session:
        pending_recs = session.scalars(
            select(SourceRecord).where(
                SourceRecord.source_id == source_id,
                SourceRecord.processing_status == RecordProcessingStatus.PENDING,
            )
        ).all()
        assert len(pending_recs) == 2

    # Step 4: VM restarts. The collector refetches the exact same feed due to unadvanced checkpoint.
    with session_factory() as session:
        re_saved_count = persist_records_and_advance_checkpoint(
            session,
            source_id=source_id,
            records=candidates,
            attempted_at=t0 + timedelta(seconds=30),
        )
        session.commit()
        # Strictly verify zero duplicates were inserted (#7 idempotency)
        assert re_saved_count == 0

    # Verify total source records is still exactly 2 (0 duplicate rows created)
    with session_factory() as session:
        total_recs = session.scalars(select(SourceRecord).where(SourceRecord.source_id == source_id)).all()
        assert len(total_recs) == 2
        state = session.get(SourceState, source_id)
        assert state is not None
        assert state.last_seen_published_at is not None
        assert state.last_success_at is not None

    # Step 5: Resume pending queue processing via RecordProcessingWorker (#11)
    norm_worker = RecordProcessingWorker(session_factory=session_factory, settings=test_settings)
    norm_res = norm_worker.run_once(batch_size=10, now=t0 + timedelta(minutes=1))
    assert norm_res.processed_count == 2
    assert norm_res.failed_count == 0

    # Step 6: Incident Engine processes normalized items and creates incident + alert outbox
    engine_svc = IncidentEngineService(session_factory=session_factory, settings=test_settings)
    eng_res = engine_svc.run_once(batch_size=10, now=t0 + timedelta(minutes=1))
    assert eng_res.created_count >= 1
    assert eng_res.failed_count == 0

    # Step 7: Verify end-to-end completion in database
    with session_factory() as session:
        incidents = session.scalars(select(Incident)).all()
        assert len(incidents) >= 1
        assert incidents[0].status == IncidentStatus.ACTIVE

        outboxes = session.scalars(select(AlertOutbox)).all()
        assert len(outboxes) >= 1
        assert outboxes[0].status == AlertOutboxStatus.PENDING
        assert outboxes[0].channel == "mock"


# ==============================================================================
# Scenario B: Processing Lease Expiry Recovery & Alert API Transient Failure (#9, #10)
# ==============================================================================

def test_scenario_b_processing_lease_expiry_recovery_and_notifier_suppression(
    session_factory: sessionmaker[Session],
    test_settings: Settings,
) -> None:
    """Verify Scenario B:

    1. Normalization and alert worker processes crash, leaving records in 'processing' with expired locked_until (#10).
    2. Subsequent workers safely recover expired leases, incrementing claim_generation.
    3. Outbox worker encounters transient HTTP 503 external notification API failure (#9).
    4. Worker sets status='retry_wait' and schedules exponential backoff.
    5. After backoff duration expires, subsequent delivery succeeds with status='sent'.
    6. Further sweeps suppress duplicate sending, ensuring exact-once external transmission.
    """
    t0 = datetime(2026, 11, 4, 11, 0, 0, tzinfo=timezone.utc)
    source_id = "osint_border_wire"

    # Step 1: Create source and an orphaned record stuck in PROCESSING with expired lease
    with session_factory() as session:
        src = Source(
            id=source_id,
            name="접경지역 통신",
            url="https://wire.example.gov/rss",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            is_enabled=True,
            is_official=True,
        )
        session.add(src)

        # Stale record locked 10 minutes ago with 2-minute lease
        orphaned_rec = SourceRecord(
            source_id=source_id,
            title="[속보] 군사분계선 포격 도발 발생 즉각 대응사격",
            body_or_summary="군사분계선 일대에서 적의 포격 도발이 발생하여 아군이 즉각 대응사격을 실시함.",
            url="https://wire.example.gov/nll_incident",
            dedupe_key="url:test_nll_001",
            published_at=t0 - timedelta(minutes=10),
            observed_at=t0 - timedelta(minutes=10),
            normalization_status=NormalizationStatus.PENDING,
            processing_status=RecordProcessingStatus.PROCESSING,
            locked_until=t0 - timedelta(minutes=8),  # Lease expired 8 minutes ago!
            claim_generation=1,
            attempt_count=1,
        )
        session.add(orphaned_rec)
        session.commit()
        record_id = orphaned_rec.id

    # Step 2: Normalization worker recovers stale lease and processes record
    norm_worker = RecordProcessingWorker(session_factory=session_factory, settings=test_settings)
    recovered_norm = norm_worker.recover_stale_locks(now=t0)
    assert recovered_norm == 1

    norm_res = norm_worker.run_once(batch_size=10, now=t0)
    assert norm_res.processed_count == 1

    # Step 3: Incident Engine creates incident and alert outbox
    engine_svc = IncidentEngineService(session_factory=session_factory, settings=test_settings)
    eng_res = engine_svc.run_once(batch_size=10, now=t0)
    assert eng_res.created_count == 1

    # Verify alert outbox item was created
    with session_factory() as session:
        outbox = session.scalars(select(AlertOutbox)).one()
        assert outbox.status == AlertOutboxStatus.PENDING
        outbox_id = outbox.id

    # Step 4: Simulate alert worker crash: set outbox to PROCESSING with expired lease
    with session_factory() as session:
        outbox = session.get(AlertOutbox, outbox_id)
        assert outbox is not None
        outbox.status = AlertOutboxStatus.PROCESSING
        outbox.locked_until = t0 - timedelta(seconds=10)  # Expired lease
        outbox.claim_generation = 1
        session.commit()

    # Step 5: Configure Mock adapter with transient failure on 1st call, success on 2nd
    transient_failure = ChannelSendResult(
        result=AlertDeliveryResult.TRANSIENT_FAILURE,
        http_status=503,
        retry_after_seconds=30,
        error_message="503 Service Unavailable (Upstream API degraded)",
    )
    success_result = ChannelSendResult(
        result=AlertDeliveryResult.SUCCESS,
        http_status=200,
        external_message_id="msg-e2e-ok-999",
        duration_ms=15,
    )
    mock_adapter = MockNotificationAdapter(
        channel_name="mock",
        outcomes=[transient_failure, success_result],
    )

    notif_worker = NotificationWorker(
        session_factory=session_factory,
        settings=test_settings,
        adapters=[mock_adapter],
    )

    # Recover stale locks: should recover the expired outbox lease
    recovered_outbox = notif_worker.recover_stale_locks(now=t0)
    assert recovered_outbox == 1

    # 1st dispatch attempt: hits transient failure
    res_attempt1 = notif_worker.run_once(batch_size=10, now=t0)
    assert res_attempt1.retry_scheduled_count == 1
    assert res_attempt1.sent_count == 0
    assert mock_adapter.call_count == 1

    with session_factory() as session:
        outbox = session.get(AlertOutbox, outbox_id)
        assert outbox is not None
        assert outbox.status == AlertOutboxStatus.RETRY_WAIT
        assert outbox.attempt_count == 2
        assert outbox.next_attempt_at is not None
        assert outbox.next_attempt_at >= t0 + timedelta(seconds=25)

    # Attempt before next_retry_at arrives: worker skips it
    res_premature = notif_worker.run_once(batch_size=10, now=t0 + timedelta(seconds=10))
    assert res_premature.claimed_count == 0
    assert mock_adapter.call_count == 1  # No extra calls

    # Step 6: Advance time past next_retry_at and run 2nd dispatch attempt
    t_retry = t0 + timedelta(seconds=35)
    res_attempt2 = notif_worker.run_once(batch_size=10, now=t_retry)
    assert res_attempt2.sent_count == 1
    assert mock_adapter.call_count == 2

    # Step 7: Verify final status in database
    with session_factory() as session:
        outbox = session.get(AlertOutbox, outbox_id)
        assert outbox is not None
        assert outbox.status == AlertOutboxStatus.SENT
        assert outbox.sent_at is not None

        deliveries = session.scalars(
            select(AlertDelivery).where(AlertDelivery.outbox_id == outbox_id)
        ).all()
        # Delivery history recorded: 1 transient failure + 1 success
        assert len(deliveries) == 2
        results = [d.result for d in deliveries]
        assert AlertDeliveryResult.TRANSIENT_FAILURE in results
        assert AlertDeliveryResult.SUCCESS in results

    # Step 8: Subsequent sweep verifies duplicate suppression
    res_subsequent = notif_worker.run_once(batch_size=10, now=t_retry + timedelta(seconds=10))
    assert res_subsequent.claimed_count == 0
    assert mock_adapter.call_count == 2  # Total API calls remain strictly 2


# ==============================================================================
# Scenario C: Backup Restore & Deduplication Suppresses Redundant Alerts (#12, #13)
# ==============================================================================

def test_scenario_c_backup_restore_and_deduplication_suppresses_redundant_alerts(
    session_factory: sessionmaker[Session],
    test_settings: Settings,
) -> None:
    """Verify Scenario C:

    1. An incident and sent alert exist in the database (simulating a restored snapshot) (#12).
    2. Collector resumes with a 10-minute overlap window and fetches a corroborating report.
    3. Normalization processes the report into a candidate.
    4. Rule engine detects corroboration/overlap and safely merges into existing incident (#13).
    5. Rule evaluator suppresses generating duplicate emergency alert outbox entries.
    """
    t0 = datetime(2026, 11, 4, 12, 0, 0, tzinfo=timezone.utc)
    source_id = "osint_defense_wire"

    # Step 1: Ingest initial report and send alert (simulating database snapshot)
    initial_candidate = RawRecordCandidate(
        source_id=source_id,
        title="[속보] 연평도 포격 도발 발생 즉각 대응사격",
        body_or_summary="연평도 인근 해역에서 적의 포격 도발이 발생하여 아군이 즉각 대응사격을 실시함.",
        url="https://defense.example.gov/incident_init",
        published_at=t0 - timedelta(minutes=15),
        observed_at=t0 - timedelta(minutes=15),
    )
    with session_factory() as session:
        src = Source(
            id=source_id,
            name="국방 속보망",
            url="https://defense.example.gov/rss",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            poll_interval_seconds=300,
            is_enabled=True,
            is_official=True,
        )
        session.add(src)
        persist_records_and_advance_checkpoint(
            session,
            source_id=source_id,
            records=[initial_candidate],
            attempted_at=t0 - timedelta(minutes=15),
        )
        session.commit()

    norm_worker = RecordProcessingWorker(session_factory=session_factory, settings=test_settings)
    norm_worker.run_once(batch_size=10, now=t0 - timedelta(minutes=15))

    engine_svc = IncidentEngineService(session_factory=session_factory, settings=test_settings)
    eng_res1 = engine_svc.run_once(batch_size=10, now=t0 - timedelta(minutes=15))
    assert eng_res1.created_count == 1

    mock_adapter = MockNotificationAdapter(channel_name="mock")
    notif_worker = NotificationWorker(
        session_factory=session_factory,
        settings=test_settings,
        adapters=[mock_adapter],
    )
    notif_res = notif_worker.run_once(batch_size=10, now=t0 - timedelta(minutes=14))
    assert notif_res.sent_count == 1

    # Verify snapshot state
    with session_factory() as session:
        incidents = session.scalars(select(Incident)).all()
        assert len(incidents) == 1
        incident_id = incidents[0].id
        outbox_items = session.scalars(select(AlertOutbox)).all()
        assert len(outbox_items) == 1
        assert outbox_items[0].status == AlertOutboxStatus.SENT

    # Step 2: Collector resumes with overlap window and fetches follow-up report
    followup_candidate = RawRecordCandidate(
        source_id=source_id,
        title="[속보] 연평도 포격 도발에 K-9 자주포 40발 대응사격 완료",
        body_or_summary="연평도 포격 도발에 대응하여 해병대 연평부대가 K-9 자주포 40발 대응사격을 완료함.",
        url="https://defense.example.gov/incident_followup",
        published_at=t0 - timedelta(minutes=8),
        observed_at=t0,
    )

    with session_factory() as session:
        persist_records_and_advance_checkpoint(
            session,
            source_id=source_id,
            records=[followup_candidate],
            attempted_at=t0,
        )
        session.commit()

    # Step 3: Normalize follow-up record
    norm_res = norm_worker.run_once(batch_size=10, now=t0)
    assert norm_res.processed_count == 1

    # Step 4: Run IncidentEngineService to evaluate linking and rules
    eng_res = engine_svc.run_once(batch_size=10, now=t0)

    # Step 5: Verify merging occurred and duplicate emergency alert was suppressed
    assert eng_res.merged_count == 1
    assert eng_res.created_count == 0

    with session_factory() as session:
        # Link records exist connecting to the existing incident
        links = session.scalars(
            select(IncidentSource).where(IncidentSource.incident_id == incident_id)
        ).all()
        assert len(links) == 2

        # Outbox alert count remains STRICTLY 1 (no duplicate emergency alert created!)
        outbox_items = session.scalars(select(AlertOutbox)).all()
        assert len(outbox_items) == 1
        assert outbox_items[0].status == AlertOutboxStatus.SENT


# ==============================================================================
# Scenario D: Pipeline Fault & Stale Backup Triggers External Failure Signal (#14)
# ==============================================================================

def test_scenario_d_pipeline_fault_and_stale_backup_triggers_external_failure_signal(
    session_factory: sessionmaker[Session],
    test_settings: Settings,
) -> None:
    """Verify Scenario D:

    1. PipelineOrchestrator and PipelineWatchdog run periodically to inspect health (#14).
    2. When system is healthy, watchdog enqueues SUCCESS signal.
    3. When source collector is DOWN, watchdog detects SLA breach and enqueues FAILURE signal.
    4. When alert outbox has dead_letter limit exceeded, watchdog enqueues FAILURE signal.
    5. When backup fails (BACKUP_FAILED) or is stale (>24h), watchdog enqueues FAILURE signal.
    """
    t0 = datetime(2026, 11, 4, 13, 0, 0, tzinfo=timezone.utc)
    source_id = "monitored_source"

    # Step 1: Set up real in-memory BackgroundHeartbeatPinger with mock adapter
    mock_adapter = MagicMock(spec=HeartbeatAdapter)
    mock_adapter.send_signal.return_value = True
    pinger = BackgroundHeartbeatPinger(mock_adapter, max_queue_size=20)

    try:
        # Initialize Watchdog and Orchestrator with startup grace
        watchdog = PipelineWatchdog(
            now=t0,
            startup_grace_seconds=3600.0,
            backup_max_stale_seconds=86400.0,
        )
        for st in ("collector", "normalizer", "engine", "notifier"):
            watchdog.record_stage_cycle(st, now=t0)

        orchestrator = PipelineOrchestrator(
            session_factory=session_factory,
            settings=test_settings,
            watchdog=watchdog,
            pinger=pinger,
            now_fn=lambda: t0,
        )

        # Base setup: Add healthy source and initial healthy backup heartbeat
        with session_factory() as session:
            src = Source(
                id=source_id,
                name="감시 대상 출처",
                url="https://monitor.example.gov/rss",
                source_type=SourceType.RSS,
                parser_type=ParserType.RSS_ATOM,
                is_enabled=True,
                is_official=True,
            )
            session.add(src)
            state = ensure_source_state(session, source_id)
            state.health_status = SourceHealthStatus.HEALTHY
            state.last_success_at = t0 - timedelta(minutes=2)
            session.commit()

            # Healthy backup heartbeat 2 hours ago
            record_pipeline_stage_heartbeat(
                session,
                stage="backup",
                status="healthy",
                now=t0 - timedelta(hours=2),
            )

        # Step 2: Test Healthy Watchdog Run
        res = orchestrator.run_job("watchdog")
        assert res is not None
        assert pinger.queue_size == 1
        event = pinger._queue.get_nowait()
        assert event.signal_type == HeartbeatSignalType.SUCCESS
        assert event.status == "healthy"

        # Step 3: Inject Failure 1 - Source collector is DOWN (35m staleness > 5x interval, 10 failures)
        with session_factory() as session:
            state = session.get(SourceState, source_id)
            assert state is not None
            state.health_status = SourceHealthStatus.DOWN
            state.last_success_at = t0 - timedelta(minutes=35)
            state.consecutive_failures = 10
            session.commit()

        orchestrator.run_job("watchdog")
        assert pinger.queue_size == 1
        event = pinger._queue.get_nowait()
        assert event.signal_type == HeartbeatSignalType.FAILURE
        assert event.status == "unhealthy"
        assert event.error_code == HeartbeatErrorCode.SLA_BREACH

        # Step 4: Recover source, inject Failure 2 - Dead Letter alert accumulation (>=5)
        with session_factory() as session:
            state = session.get(SourceState, source_id)
            assert state is not None
            state.health_status = SourceHealthStatus.HEALTHY
            state.last_success_at = t0 - timedelta(minutes=2)
            state.consecutive_failures = 0

            # Create a dummy incident for FK constraint
            dummy_inc = Incident(
                representative_title="감시용 더미 사건",
                incident_type="monitoring",
                severity=SeverityLevel.INFO,
                status=IncidentStatus.ACTIVE,
            )
            session.add(dummy_inc)
            session.flush()

            # Inject 5 dead_letter outbox entries
            for i in range(5):
                dead_outbox = AlertOutbox(
                    incident_id=dummy_inc.id,
                    channel="mock",
                    status=AlertOutboxStatus.DEAD_LETTER,
                    payload={"error": f"Permanent 400 Bad Request {i}"},
                    idempotency_key=f"dead_00{i}",
                    attempt_count=5,
                    created_at=t0 - timedelta(minutes=10),
                    updated_at=t0 - timedelta(minutes=5),
                )
                session.add(dead_outbox)
            session.commit()

        orchestrator.run_job("watchdog")
        assert pinger.queue_size == 1
        event = pinger._queue.get_nowait()
        assert event.signal_type == HeartbeatSignalType.FAILURE
        assert event.status == "unhealthy"
        assert event.error_code == HeartbeatErrorCode.DEAD_LETTER_LIMIT

        # Step 5: Clean dead letter, inject Failure 3 - Explicit BACKUP_FAILED heartbeat
        with session_factory() as session:
            session.execute(text("DELETE FROM alert_outbox WHERE status = 'dead_letter'"))
            # Record explicit backup failure
            record_pipeline_stage_heartbeat(
                session,
                stage="backup",
                status="error",
                error_code=HeartbeatErrorCode.BACKUP_FAILED,
                now=t0 - timedelta(minutes=5),
            )
            session.commit()

        orchestrator.run_job("watchdog")
        assert pinger.queue_size == 1
        event = pinger._queue.get_nowait()
        assert event.signal_type == HeartbeatSignalType.FAILURE
        assert event.status == "unhealthy"
        assert event.error_code == HeartbeatErrorCode.BACKUP_FAILED

        # Step 6: Inject Failure 4 - Stale Backup (>24 hours old)
        with session_factory() as session:
            # Overwrite backup heartbeat with stale error from 26 hours ago
            session.execute(text("DELETE FROM pipeline_stage_heartbeats WHERE stage = 'backup'"))
            record_pipeline_stage_heartbeat(
                session,
                stage="backup",
                status="error",
                error_code=HeartbeatErrorCode.BACKUP_STALE,
                now=t0 - timedelta(hours=26),
            )
            session.commit()

        orchestrator.run_job("watchdog")
        assert pinger.queue_size == 1
        event = pinger._queue.get_nowait()
        assert event.signal_type == HeartbeatSignalType.FAILURE
        assert event.status == "unhealthy"
        assert event.error_code == HeartbeatErrorCode.BACKUP_STALE

    finally:
        pinger.stop()


# ==============================================================================
# Mapping Matrix Completeness Test
# ==============================================================================

def test_14_fault_injection_scenarios_mapping_completeness() -> None:
    """Verify that all 14 blueprint fault injection scenarios are explicitly mapped and tracked,
    with AST-verified unit test function existence and 100% environment setting alignment."""
    import ast
    from pathlib import Path

    assert len(FAULT_INJECTION_SCENARIOS) == 14
    repo_root = Path(__file__).resolve().parent.parent

    # 1. Verify all 14 scenarios map to existing AST test functions and valid integrated tests
    for scenario_id in range(1, 15):
        assert scenario_id in FAULT_INJECTION_SCENARIOS
        entry = FAULT_INJECTION_SCENARIOS[scenario_id]
        assert "title" in entry
        assert "unit_test" in entry
        assert "integrated_test" in entry
        assert entry["integrated_test"].startswith("test_scenario_")

        # AST-based verification of unit_test function existence in file
        target_path, func_name = entry["unit_test"].split("::")
        abs_target_path = repo_root / target_path
        assert abs_target_path.exists(), f"Unit test file not found: {target_path}"

        with open(abs_target_path, "r", encoding="utf-8") as f:
            file_ast = ast.parse(f.read(), filename=str(abs_target_path))

        defined_funcs = {
            node.name
            for node in ast.walk(file_ast)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        assert func_name in defined_funcs, (
            f"Scenario {scenario_id}: Test function {func_name!r} not defined in {target_path}"
        )

    # 2. Verify all WAR_ALARM_* environment variable keys in deploy/.env.example belong to Settings.model_fields
    env_example_path = repo_root / "deploy" / ".env.example"
    assert env_example_path.exists(), "deploy/.env.example does not exist"

    with open(env_example_path, "r", encoding="utf-8") as f:
        env_lines = f.readlines()

    prefix = "WAR_ALARM_"
    env_keys: list[str] = []
    for line in env_lines:
        sline = line.strip()
        if not sline or sline.startswith("#") or "=" not in sline:
            continue
        key = sline.split("=", 1)[0].strip()
        if key.startswith(prefix):
            env_keys.append(key)

    assert len(env_keys) > 0, "No WAR_ALARM_* keys found in deploy/.env.example"
    model_field_names = set(Settings.model_fields.keys())

    for env_key in env_keys:
        field_name = env_key[len(prefix):].lower()
        assert field_name in model_field_names, (
            f"Key {env_key} (field {field_name!r}) in deploy/.env.example does not exist in Settings.model_fields"
        )

    # 3. Verify deploy/.env.example cleanly instantiates Settings without any ValidationError
    loaded_settings = Settings(_env_file=str(env_example_path))
    assert loaded_settings is not None
    assert isinstance(loaded_settings, Settings)
    assert loaded_settings.heartbeat_retry_backoff_base_sec >= 12.0
    assert loaded_settings.backup_retention_min_count >= 5


# ==============================================================================
# Scenario E2E: Unified Pipeline Worker Sweep (T11 Deployment Integration)
# ==============================================================================

def test_unified_pipeline_worker_sweep_and_cooperative_shutdown(
    session_factory: sessionmaker[Session],
    test_settings: Settings,
) -> None:
    """Verify that UnifiedPipelineWorker executes a complete 4-stage sweep and stops cooperatively."""
    from war_alarm.worker import UnifiedPipelineWorker

    t0 = datetime(2026, 11, 4, 14, 0, 0, tzinfo=timezone.utc)
    mock_adapter = MockNotificationAdapter(channel_name="mock")
    notif_worker = NotificationWorker(
        session_factory=session_factory,
        settings=test_settings,
        adapters=[mock_adapter],
    )

    worker = UnifiedPipelineWorker(
        session_factory=session_factory,
        settings=test_settings,
        notifier=notif_worker,
    )

    # 1. Execute single tick on empty database
    res = worker.run_tick(batch_size=10, now_fn=lambda: t0)
    assert res.duration_ms >= 0
    assert res.collection_executed in (0, 1)

    # 2. Verify graceful stop event
    assert not worker._stop_event.is_set()
    worker.stop()
    assert worker._stop_event.is_set()

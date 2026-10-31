"""Comprehensive tests for T03: checkpoints, retries, source state, and scheduling.

Validates all 12 scenarios required by user instructions and Blueprint Section 3.3, 4.1, 4.2:
1. Successful collection and checkpoint advancement
2. Legitimate empty feed and 304 Not Modified handling
3. HTTP 429 and Retry-After bounding
4. 5xx, timeout, and parsing error backoff
5. Access error (401/403) rapid retry suppression
6. Checkpoint preservation on failures
7. Atomic rollback of records and checkpoint on DB crash
8. In-batch and across-run record deduplication
9. Out-of-order and missing published_at handling (monotonicity)
10. Mutual exclusion / concurrency lease locking
11. Startup recovery of expired locks and pending sources
12. Full Jitter mathematical bounds and 15-minute cap
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from war_alarm.collector.base import CollectorTarget, HTTPResponsePayload
from war_alarm.collector.http_client import SafeHTTPFetcher
from war_alarm.collector.retry import (
    DEFAULT_BASE_DELAY_SEC,
    DEFAULT_MAX_DELAY_SEC,
    MAX_ALLOWED_RETRY_AFTER_SEC,
    calculate_backoff_delay,
    classify_retry_decision,
)
from war_alarm.collector.rss_adapter import RSSCollectorAdapter
from war_alarm.collector.scheduler import CollectionScheduler
from war_alarm.collector.service import SourceCollectionService
from war_alarm.db.models import CollectionRun, Source, SourceRecord, SourceState
from war_alarm.db.repositories import (
    ensure_source_state,
    persist_records_and_advance_checkpoint,
)
from war_alarm.db.session import session_scope
from war_alarm.domain.enums import (
    CollectionFailureType,
    ParserType,
    SourceHealthStatus,
    SourceType,
)
from war_alarm.domain.models import FetchResult, RawRecordCandidate

pytestmark = pytest.mark.postgres

SAMPLE_FEED_A = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Crisis Feed A</title>
    <link>https://example.gov/feed</link>
    <item>
      <title>Notice 1</title>
      <guid>GUID-001</guid>
      <link>https://example.gov/1</link>
      <pubDate>Thu, 29 Oct 2026 10:00:00 +0000</pubDate>
    </item>
    <item>
      <title>Notice 2</title>
      <guid>GUID-002</guid>
      <link>https://example.gov/2</link>
      <pubDate>Thu, 29 Oct 2026 10:30:00 +0000</pubDate>
    </item>
  </channel>
</rss>
"""

SAMPLE_FEED_EMPTY = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Empty Feed</title>
    <link>https://example.gov/feed</link>
  </channel>
</rss>
"""


def _create_source(
    session: Session,
    source_id: str = "src_test",
    url: str = "https://example.gov/feed",
    poll_interval: int = 180,
) -> Source:
    src = Source(
        id=source_id,
        name="Test Feed Source",
        url=url,
        source_type=SourceType.OFFICIAL_FEED,
        parser_type=ParserType.OFFICIAL,
        poll_interval_seconds=poll_interval,
        is_enabled=True,
        is_official=True,
    )
    session.add(src)
    ensure_source_state(session, source_id)
    session.flush()
    return src


# 1. Successful collection and checkpoint advancement
def test_1_successful_collection_and_checkpoint_advancement(
    pg_session_factory: sessionmaker[Session],
) -> None:
    t0 = datetime(2026, 10, 29, 11, 0, tzinfo=timezone.utc)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code=200, content=SAMPLE_FEED_A)

    fetcher = SafeHTTPFetcher(transport=httpx.MockTransport(handler))
    adapter = RSSCollectorAdapter(http_fetcher=fetcher)
    service = SourceCollectionService(adapter=adapter)

    with session_scope(pg_session_factory) as session:
        _create_source(session, "src_success", poll_interval=300)
        res = service.execute_collection(session, "src_success", now=t0)

        assert res.ok is True
        assert res.fetched_count == 2
        assert res.new_records_count == 2
        assert res.failure_type == CollectionFailureType.NONE
        assert res.next_poll_at == t0 + timedelta(seconds=300)

        state = session.get(SourceState, "src_success")
        assert state is not None
        assert state.consecutive_empty_count == 0
        assert state.consecutive_failures == 0
        assert state.last_success_at == t0
        assert state.last_non_empty_at == t0
        assert state.last_seen_published_at == datetime(2026, 10, 29, 10, 30, tzinfo=timezone.utc)
        assert state.checkpoint == "2026-10-29T10:30:00+00:00"
        assert state.locked_until is None

        runs = session.scalars(select(CollectionRun).where(CollectionRun.source_id == "src_success")).all()
        assert len(runs) == 1
        assert runs[0].fetched_count == 2
        assert runs[0].new_records_count == 2


# 2. Legitimate empty feed and 304 Not Modified
def test_2_legitimate_empty_feed_and_304_not_modified(
    pg_session_factory: sessionmaker[Session],
) -> None:
    t0 = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)

    # Sub-case A: Empty feed XML (200 OK with valid empty channel)
    def empty_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code=200, content=SAMPLE_FEED_EMPTY)

    adapter_empty = RSSCollectorAdapter(http_fetcher=SafeHTTPFetcher(transport=httpx.MockTransport(empty_handler)))
    service_empty = SourceCollectionService(adapter=adapter_empty)

    with session_scope(pg_session_factory) as session:
        _create_source(session, "src_empty", poll_interval=180)
        res1 = service_empty.execute_collection(session, "src_empty", now=t0)

        assert res1.ok is True
        assert res1.fetched_count == 0
        assert res1.new_records_count == 0

        state = session.get(SourceState, "src_empty")
        assert state is not None
        assert state.consecutive_empty_count == 1
        assert state.last_success_at == t0
        assert state.consecutive_failures == 0
        assert state.last_non_empty_at is None

    # Sub-case B: 304 Not Modified
    t1 = t0 + timedelta(minutes=3)

    def handler_304(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code=304, headers={"ETag": '"v1"'})

    adapter_304 = RSSCollectorAdapter(http_fetcher=SafeHTTPFetcher(transport=httpx.MockTransport(handler_304)))
    service_304 = SourceCollectionService(adapter=adapter_304)

    with session_scope(pg_session_factory) as session:
        res2 = service_304.execute_collection(session, "src_empty", now=t1)
        assert res2.ok is True
        assert res2.fetched_count == 0

        state2 = session.get(SourceState, "src_empty")
        assert state2 is not None
        assert state2.consecutive_empty_count == 2
        assert state2.consecutive_failures == 0
        assert state2.last_success_at == t1


# 3. HTTP 429 and Retry-After bounding
def test_3_http_429_retry_after_bounded() -> None:
    now = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)

    # Valid within bounds
    d1 = classify_retry_decision(
        CollectionFailureType.HTTP_429,
        consecutive_failures=0,
        retry_after_seconds=60,
        now=now,
    )
    assert d1.delay_seconds == 60.0
    assert d1.next_retry_at == now + timedelta(seconds=60)
    assert d1.should_suppress_rapid is True

    # Extreme value (24 hours) capped to MAX_ALLOWED_RETRY_AFTER_SEC (900s)
    d2 = classify_retry_decision(
        CollectionFailureType.HTTP_429,
        consecutive_failures=2,
        retry_after_seconds=86400,
        now=now,
    )
    assert d2.delay_seconds == float(MAX_ALLOWED_RETRY_AFTER_SEC)
    assert d2.next_retry_at == now + timedelta(seconds=MAX_ALLOWED_RETRY_AFTER_SEC)


# 4. 5xx, timeout, and parsing error backoff
def test_4_server_and_parse_errors_backoff() -> None:
    now = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)
    mock_rng = lambda low, high: high  # Max jitter for deterministic testing

    d_5xx = classify_retry_decision(
        CollectionFailureType.HTTP_5XX,
        consecutive_failures=2,  # attempt 3 -> delay_cap = 5 * 2^2 = 20s
        now=now,
        rng=mock_rng,
    )
    assert d_5xx.is_retryable is True
    assert d_5xx.delay_seconds == 20.0
    assert d_5xx.health_status == SourceHealthStatus.DEGRADED

    d_parse = classify_retry_decision(
        CollectionFailureType.PARSE_ERROR,
        consecutive_failures=0,  # attempt 1 -> delay_cap = 5 * 2^0 = 5s
        now=now,
        rng=mock_rng,
    )
    assert d_parse.delay_seconds == 5.0
    assert "frozen" in d_parse.reason.lower()


# 5. Access error (401/403) rapid retry suppression
def test_5_access_error_suppresses_rapid_retries() -> None:
    now = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)

    d_auth = classify_retry_decision(
        CollectionFailureType.HTTP_401_403,
        consecutive_failures=0,
        now=now,
    )
    assert d_auth.is_retryable is False
    assert d_auth.should_suppress_rapid is True
    assert d_auth.delay_seconds >= 900.0
    assert d_auth.health_status == SourceHealthStatus.DEGRADED


# 6. Checkpoint preservation on failures
def test_6_checkpoint_preservation_on_failures(
    pg_session_factory: sessionmaker[Session],
) -> None:
    t0 = datetime(2026, 10, 29, 10, 0, tzinfo=timezone.utc)

    def fail_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code=500, content=b"Internal Server Error")

    adapter = RSSCollectorAdapter(http_fetcher=SafeHTTPFetcher(transport=httpx.MockTransport(fail_handler)))
    service = SourceCollectionService(adapter=adapter)

    with session_scope(pg_session_factory) as session:
        _create_source(session, "src_fail")
        st = session.get(SourceState, "src_fail")
        assert st is not None
        st.checkpoint = "initial-safe-checkpoint"
        session.flush()

        res = service.execute_collection(session, "src_fail", now=t0)
        assert res.ok is False
        assert res.failure_type == CollectionFailureType.HTTP_5XX

        st_after = session.get(SourceState, "src_fail")
        assert st_after is not None
        assert st_after.checkpoint == "initial-safe-checkpoint"
        assert st_after.consecutive_failures == 1
        assert st_after.health_status == SourceHealthStatus.DEGRADED


# 7. Atomic rollback of records and checkpoint on DB crash
def test_7_atomic_rollback_on_db_crash(
    pg_session_factory: sessionmaker[Session],
) -> None:
    t0 = datetime(2026, 10, 29, 10, 0, tzinfo=timezone.utc)

    with session_scope(pg_session_factory) as session:
        _create_source(session, "src_rollback")
        st = session.get(SourceState, "src_rollback")
        assert st is not None
        st.checkpoint = "ckpt-unaltered"
        session.flush()

    with pytest.raises(RuntimeError, match="Simulated crash before commit"):
        with session_scope(pg_session_factory) as session:
            persist_records_and_advance_checkpoint(
                session,
                source_id="src_rollback",
                records=[
                    RawRecordCandidate(
                        source_id="src_rollback",
                        external_id="uncommitted-1",
                        title="Will be rolled back",
                    )
                ],
                next_checkpoint="ckpt-SHOULD-NOT-EXIST",
                attempted_at=t0,
            )
            raise RuntimeError("Simulated crash before commit")

    with session_scope(pg_session_factory) as session:
        st = session.get(SourceState, "src_rollback")
        assert st is not None
        assert st.checkpoint == "ckpt-unaltered"
        rec = session.scalar(select(SourceRecord).where(SourceRecord.source_id == "src_rollback"))
        assert rec is None


# 8. In-batch and across-run record deduplication
def test_8_record_deduplication_across_runs(
    pg_session_factory: sessionmaker[Session],
) -> None:
    t0 = datetime(2026, 10, 29, 10, 0, tzinfo=timezone.utc)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code=200, content=SAMPLE_FEED_A)

    adapter = RSSCollectorAdapter(http_fetcher=SafeHTTPFetcher(transport=httpx.MockTransport(handler)))
    service = SourceCollectionService(adapter=adapter)

    with session_scope(pg_session_factory) as session:
        _create_source(session, "src_dedupe")
        # Run 1: 2 new records
        r1 = service.execute_collection(session, "src_dedupe", now=t0)
        assert r1.new_records_count == 2

        # Run 2 with identical feed content: 0 new records, no error
        r2 = service.execute_collection(session, "src_dedupe", now=t0 + timedelta(minutes=5))
        assert r2.ok is True
        assert r2.fetched_count == 2
        assert r2.new_records_count == 0

        total = session.query(SourceRecord).filter_by(source_id="src_dedupe").count()
        assert total == 2


# 9. Out-of-order and missing published_at handling (monotonicity)
def test_9_out_of_order_and_missing_published_at_monotonicity(
    pg_session_factory: sessionmaker[Session],
) -> None:
    t_new = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)
    t_old = datetime(2026, 10, 29, 8, 0, tzinfo=timezone.utc)

    with session_scope(pg_session_factory) as session:
        _create_source(session, "src_monotonic")

        # Step A: Insert record with newer published_at
        rec_new = RawRecordCandidate(
            source_id="src_monotonic",
            external_id="item-new",
            title="New Item",
            published_at=t_new,
        )
        persist_records_and_advance_checkpoint(
            session,
            source_id="src_monotonic",
            records=[rec_new],
            next_checkpoint=t_new.isoformat(),
            attempted_at=t_new,
        )
        st = session.get(SourceState, "src_monotonic")
        assert st is not None
        assert st.last_seen_published_at == t_new

        # Step B: Insert older/delayed item (t_old < t_new) -> last_seen_published_at must NOT regress
        rec_old = RawRecordCandidate(
            source_id="src_monotonic",
            external_id="item-old",
            title="Late-arriving older item",
            published_at=t_old,
        )
        persist_records_and_advance_checkpoint(
            session,
            source_id="src_monotonic",
            records=[rec_old],
            next_checkpoint=t_new.isoformat(),
            attempted_at=t_new + timedelta(minutes=5),
        )
        assert st.last_seen_published_at == t_new

        # Step C: Insert item with published_at=None -> must preserve existing last_seen_published_at and checkpoint
        rec_none = RawRecordCandidate(
            source_id="src_monotonic",
            external_id="item-no-pub",
            title="Undated notice",
            published_at=None,
        )
        persist_records_and_advance_checkpoint(
            session,
            source_id="src_monotonic",
            records=[rec_none],
            next_checkpoint=t_old.isoformat(),  # attempt to advance with an older checkpoint!
            attempted_at=t_new + timedelta(minutes=10),
        )
        assert st.last_seen_published_at == t_new
        # Checkpoint must strictly NOT regress to t_old!
        assert st.checkpoint == t_new.isoformat()


# 9-B. Direct unit test for should_advance_checkpoint function
def test_should_advance_checkpoint_logic() -> None:
    from war_alarm.db.repositories import should_advance_checkpoint

    # 1. Initial checkpoint setup & empty candidate rejection
    assert should_advance_checkpoint(None, "2026-10-29T10:00:00+00:00") is True
    assert should_advance_checkpoint("", "2026-10-29T10:00:00+00:00") is True
    assert should_advance_checkpoint("2026-10-29T10:00:00+00:00", None) is False
    assert should_advance_checkpoint("2026-10-29T10:00:00+00:00", "") is False
    assert should_advance_checkpoint("2026-10-29T10:00:00+00:00", "   ") is False

    # 2. ISO Datetimes: strictly monotonic evaluation (advance only if candidate_dt > current_dt)
    current = "2026-10-29T12:00:00+00:00"
    newer = "2026-10-29T12:05:00+00:00"
    older = "2026-10-29T11:55:00+00:00"
    same = "2026-10-29T12:00:00+00:00"
    zulu = "2026-10-29T12:05:00Z"

    assert should_advance_checkpoint(current, newer) is True
    assert should_advance_checkpoint(current, zulu) is True
    assert should_advance_checkpoint(current, older) is False
    assert should_advance_checkpoint(current, same) is False

    # 3. Type mismatch protection:
    # A valid time-based checkpoint cannot be degraded or overwritten by an opaque token!
    assert should_advance_checkpoint(current, "cursor_v1") is False
    assert should_advance_checkpoint(current, "offset:100") is False

    # Upgrading from an opaque token to a strict ISO datetime is accepted
    assert should_advance_checkpoint("cursor_v1", newer) is True

    # 4. Opaque non-datetime tokens:
    # NOTE: Opaque tokens lack intrinsic chronological ordering semantics.
    # We do NOT claim monotonic increase for opaque tokens; distinct token updates are accepted.
    assert should_advance_checkpoint("cursor_v1", "cursor_v2") is True
    assert should_advance_checkpoint("cursor_v1", "cursor_v1") is False


# 10. Mutual exclusion / concurrency lease locking and live SKIP LOCKED race
def test_10_mutual_exclusion_concurrency_locking(
    pg_session_factory: sessionmaker[Session],
) -> None:
    now = datetime(2026, 10, 29, 14, 0, tzinfo=timezone.utc)
    scheduler = CollectionScheduler(session_factory=pg_session_factory)

    with session_scope(pg_session_factory) as session:
        _create_source(session, "src_lock_a")
        _create_source(session, "src_lock_b")
        st_a = session.get(SourceState, "src_lock_a")
        st_b = session.get(SourceState, "src_lock_b")
        assert st_a and st_b
        st_a.next_poll_at = now
        st_b.next_poll_at = now

    # Part A: Live uncommitted SKIP LOCKED race on single source
    s1 = pg_session_factory()
    s2 = pg_session_factory()
    try:
        # Worker 1 acquires row lock on src_lock_a, BUT KEEPS TRANSACTION OPEN (UNCOMMITTED)
        claimed_1 = scheduler.claim_next_due_source(s1, now=now, lock_timeout_sec=60)
        assert claimed_1 in ("src_lock_a", "src_lock_b")

        # Worker 2 simultaneously queries while Worker 1 is still uncommitted.
        # SKIP LOCKED must NOT block/hang waiting for s1, but immediately skip the locked row!
        claimed_2 = scheduler.claim_next_due_source(s2, now=now, lock_timeout_sec=60)
        assert claimed_2 in ("src_lock_a", "src_lock_b")
        # Both workers must have acquired distinct sources concurrently without collision
        assert claimed_1 != claimed_2

        # A third simultaneous query when all due rows are locked must return None immediately without blocking
        s3 = pg_session_factory()
        try:
            claimed_3 = scheduler.claim_next_due_source(s3, now=now, lock_timeout_sec=60)
            assert claimed_3 is None
        finally:
            s3.close()

        s1.commit()
        s2.commit()
    finally:
        s1.close()
        s2.close()

    # Part B: Once committed, lease lock (`locked_until > now`) continues to protect rows from re-acquisition
    with session_scope(pg_session_factory) as session:
        re_claim = scheduler.claim_next_due_source(session, now=now, lock_timeout_sec=60)
        assert re_claim is None


# 11. Startup recovery of expired locks and pending sources
def test_11_startup_recovery_of_expired_locks(
    pg_session_factory: sessionmaker[Session],
) -> None:
    now = datetime(2026, 10, 29, 15, 0, tzinfo=timezone.utc)
    scheduler = CollectionScheduler(session_factory=pg_session_factory)

    with session_scope(pg_session_factory) as session:
        _create_source(session, "src_crashed")
        st = session.get(SourceState, "src_crashed")
        assert st is not None
        st.locked_until = now - timedelta(seconds=10)  # Expired lease
        st.next_poll_at = now - timedelta(minutes=1)

    recovered = scheduler.recover_stale_locks(now=now)
    assert recovered == 1

    with session_scope(pg_session_factory) as session:
        st = session.get(SourceState, "src_crashed")
        assert st is not None
        assert st.locked_until is None

        # Next poll claim succeeds immediately
        claimed = scheduler.claim_next_due_source(session, now=now)
        assert claimed == "src_crashed"


# 12. Full Jitter mathematical bounds and 15-minute cap
def test_12_full_jitter_mathematical_bounds_and_cap() -> None:
    base = DEFAULT_BASE_DELAY_SEC  # 5.0
    cap = DEFAULT_MAX_DELAY_SEC    # 900.0 (15 minutes)

    # Attempt 1: delay_cap = 5.0 * 2^0 = 5.0
    for _ in range(50):
        d1 = calculate_backoff_delay(attempt=1, base_delay=base, max_delay=cap)
        assert 0.0 <= d1 <= 5.0

    # Attempt 3: delay_cap = 5.0 * 2^2 = 20.0
    for _ in range(50):
        d3 = calculate_backoff_delay(attempt=3, base_delay=base, max_delay=cap)
        assert 0.0 <= d3 <= 20.0

    # Large attempt number (e.g. attempt 20): must be capped to max_delay (900.0)
    for _ in range(50):
        d_large = calculate_backoff_delay(attempt=20, base_delay=base, max_delay=cap)
        assert 0.0 <= d_large <= 900.0


# 13. Scheduler sweep does not repeat failing source and does not starve other sources
def test_13_scheduler_sweep_does_not_repeat_failing_source_and_does_not_starve_other_sources(
    pg_session_factory: sessionmaker[Session],
) -> None:
    now = datetime(2026, 10, 29, 16, 0, tzinfo=timezone.utc)

    class CustomFaultyAdapter(RSSCollectorAdapter):
        def collect(self, target: CollectorTarget) -> FetchResult:
            if target.source_id == "src_failing":
                raise RuntimeError("Hardware connection failure")
            return FetchResult(
                ok=True,
                failure_type=CollectionFailureType.NONE,
                records=[
                    RawRecordCandidate(
                        source_id=target.source_id,
                        external_id="ok-item-1",
                        title="Healthy notice",
                    )
                ],
            )

    service = SourceCollectionService(adapter=CustomFaultyAdapter())
    scheduler = CollectionScheduler(session_factory=pg_session_factory, service=service)

    with session_scope(pg_session_factory) as session:
        _create_source(session, "src_failing", poll_interval=180)
        _create_source(session, "src_healthy", poll_interval=180)
        st_fail = session.get(SourceState, "src_failing")
        st_ok = session.get(SourceState, "src_healthy")
        assert st_fail and st_ok
        st_fail.next_poll_at = now
        st_ok.next_poll_at = now

    # Run one sweep with max_sources=10
    processed = scheduler.run_once(now=now, max_sources=10, rng=lambda low, high: high)

    # Exactly 2 sources attempted: src_failing attempted once, src_healthy attempted once
    assert processed == 2

    with session_scope(pg_session_factory) as session:
        st_fail = session.get(SourceState, "src_failing")
        st_ok = session.get(SourceState, "src_healthy")
        assert st_fail and st_ok

        # src_failing has consistent error state, backoff retry time, and lease lock is released
        assert st_fail.consecutive_failures == 1
        assert "Hardware connection failure" in (st_fail.last_error or "")
        assert st_fail.locked_until is None
        assert st_fail.next_poll_at is not None and st_fail.next_poll_at > now

        # src_healthy was processed without starvation
        assert st_ok.consecutive_failures == 0
        assert st_ok.last_success_at == now
        ok_rec = session.scalar(select(SourceRecord).where(SourceRecord.source_id == "src_healthy"))
        assert ok_rec is not None

    # Immediate second sweep: neither source is due now, so 0 sources processed
    second_sweep_processed = scheduler.run_once(now=now, max_sources=10)
    assert second_sweep_processed == 0


# 14. Service forwards pagination has_more and cursor properly
def test_14_service_forwards_pagination_has_more_and_cursor(
    pg_session_factory: sessionmaker[Session],
) -> None:
    now = datetime(2026, 10, 29, 17, 0, tzinfo=timezone.utc)
    received_targets: list[CollectorTarget] = []

    class PagedAdapter(RSSCollectorAdapter):
        def collect(self, target: CollectorTarget) -> FetchResult:
            received_targets.append(target)
            if target.pagination_cursor is None:
                # Page 1: returns items and points to page 2
                return FetchResult(
                    ok=True,
                    failure_type=CollectionFailureType.NONE,
                    records=[
                        RawRecordCandidate(
                            source_id=target.source_id,
                            external_id="p1-item-1",
                            title="Page 1 Notice",
                        )
                    ],
                    has_more=True,
                    pagination_cursor="cursor_page_2",
                    next_checkpoint="provisional-ckpt-page-1",
                )
            else:
                # Final Page 2: no more pages, final checkpoint
                return FetchResult(
                    ok=True,
                    failure_type=CollectionFailureType.NONE,
                    records=[
                        RawRecordCandidate(
                            source_id=target.source_id,
                            external_id="p2-item-1",
                            title="Page 2 Notice",
                        )
                    ],
                    has_more=False,
                    pagination_cursor=None,
                    next_checkpoint="final-ckpt-page-2",
                )

    service = SourceCollectionService(adapter=PagedAdapter())

    with session_scope(pg_session_factory) as session:
        _create_source(session, "src_paged", poll_interval=300)

        # Execution 1 (Page 1)
        res1 = service.execute_collection(session, "src_paged", now=now)
        assert res1.ok is True
        assert res1.fetched_count == 1
        assert res1.new_records_count == 1

        st1 = session.get(SourceState, "src_paged")
        assert st1 is not None
        # Incomplete pagination: cursor stored, checkpoint NOT finalized
        assert st1.pagination_cursor == "cursor_page_2"
        assert st1.checkpoint is None
        # Next poll scheduled immediately for next page
        assert st1.next_poll_at == now

        # Execution 2 (Page 2 - Final)
        res2 = service.execute_collection(session, "src_paged", now=now)
        assert res2.ok is True
        assert res2.fetched_count == 1
        assert res2.new_records_count == 1

        st2 = session.get(SourceState, "src_paged")
        assert st2 is not None
        # Pagination complete: cursor cleared, checkpoint finalized
        assert st2.pagination_cursor is None
        assert st2.checkpoint == "final-ckpt-page-2"
        # Standard interval restored
        assert st2.next_poll_at == now + timedelta(seconds=300)

    # Verify adapter received pagination_cursor in target
    assert len(received_targets) == 2
    assert received_targets[0].pagination_cursor is None
    assert received_targets[1].pagination_cursor == "cursor_page_2"


# 15. Scheduler E2E loop multi-sweep pagination and exception isolation
def test_15_scheduler_e2e_pagination_and_exception_isolation(
    pg_session_factory: sessionmaker[Session],
) -> None:
    now = datetime(2026, 10, 29, 18, 0, tzinfo=timezone.utc)

    class MultiSweepAdapter(RSSCollectorAdapter):
        def collect(self, target: CollectorTarget) -> FetchResult:
            if target.source_id == "src_e2e_crash":
                raise RuntimeError("Uncaught transport timeout")

            if target.source_id == "src_e2e_paged":
                if target.pagination_cursor is None:
                    # Page 1
                    return FetchResult(
                        ok=True,
                        failure_type=CollectionFailureType.NONE,
                        records=[RawRecordCandidate(source_id=target.source_id, external_id="e2e-p1", title="Page 1 Notice")],
                        has_more=True,
                        pagination_cursor="p2_token",
                        next_checkpoint="provisional-ckpt-1",
                    )
                else:
                    # Page 2 (Final)
                    return FetchResult(
                        ok=True,
                        failure_type=CollectionFailureType.NONE,
                        records=[RawRecordCandidate(source_id=target.source_id, external_id="e2e-p2", title="Page 2 Notice")],
                        has_more=False,
                        pagination_cursor=None,
                        next_checkpoint="2026-10-29T18:00:00+00:00",
                    )
            return FetchResult(ok=True, failure_type=CollectionFailureType.NONE, records=[])

    service = SourceCollectionService(adapter=MultiSweepAdapter())
    scheduler = CollectionScheduler(session_factory=pg_session_factory, service=service)

    with session_scope(pg_session_factory) as session:
        _create_source(session, "src_e2e_crash", poll_interval=180)
        _create_source(session, "src_e2e_paged", poll_interval=300)
        st_c = session.get(SourceState, "src_e2e_crash")
        st_p = session.get(SourceState, "src_e2e_paged")
        assert st_c and st_p
        st_c.next_poll_at = now
        st_p.next_poll_at = now

    # Sweep 1: Both are due. src_e2e_crash fails (and gets backoff), src_e2e_paged fetches Page 1.
    sweep_1_processed = scheduler.run_once(now=now, rng=lambda low, high: high)
    assert sweep_1_processed == 2

    with session_scope(pg_session_factory) as session:
        st_c = session.get(SourceState, "src_e2e_crash")
        st_p = session.get(SourceState, "src_e2e_paged")
        assert st_c and st_p

        # Crash source is recorded with error and backoff
        assert st_c.consecutive_failures == 1
        assert "Uncaught transport timeout" in (st_c.last_error or "")
        assert st_c.next_poll_at > now

        # Paged source has cursor stored and checkpoint is NOT finalized yet
        assert st_p.pagination_cursor == "p2_token"
        assert st_p.checkpoint is None
        # next_poll_at is set to now so Sweep 2 can immediately collect Page 2
        assert st_p.next_poll_at == now

    # Sweep 2: Crash source is still in backoff (skipped), paged source immediately claims Page 2.
    sweep_2_processed = scheduler.run_once(now=now)
    assert sweep_2_processed == 1

    with session_scope(pg_session_factory) as session:
        st_p = session.get(SourceState, "src_e2e_paged")
        assert st_p is not None
        # Page 2 complete: cursor cleared, final checkpoint committed!
        assert st_p.pagination_cursor is None
        assert st_p.checkpoint == "2026-10-29T18:00:00+00:00"
        # Standard polling interval restored
        assert st_p.next_poll_at == now + timedelta(seconds=300)

    # Sweep 3: Both are now waiting for their future poll times -> 0 processed
    sweep_3_processed = scheduler.run_once(now=now)
    assert sweep_3_processed == 0



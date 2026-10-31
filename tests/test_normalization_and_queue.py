"""Comprehensive tests for T04: persistent queue, state transitions, and normalization.

Tests verify:
1. Deterministic text cleaning: <script> and <style> content purging, HTML entities,
   Unicode NFC, control characters, zero-width spaces, and whitespace collapsing.
2. Rule-based crisis keywords, incident types, and regional entity extraction.
3. Source reliability bounds strictly grounded in Source configuration.
4. Permanent error quarantine (normalization_status='failed', processing_status='failed')
   on empty title/body or corrupted items.
5. Transient error retry (processing_status='pending', backoff delay, next_retry_at).
6. Stale lease lock recovery for crashed worker processes.
7. Queue claiming semantics with next_retry_at and SKIP LOCKED.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from war_alarm.collector.retry import calculate_backoff_delay
from war_alarm.db.models import Source, SourceRecord
from war_alarm.db.repositories import (
    claim_source_records_for_processing,
    complete_source_record_processing,
    fail_source_record_processing,
    recover_stale_record_locks,
    retry_source_record_processing,
)
from war_alarm.db.session import session_scope
from war_alarm.domain.enums import (
    NormalizationStatus,
    ParserType,
    RecordProcessingStatus,
    SourceType,
)
from war_alarm.domain.keys import utc_now
from war_alarm.pipeline.base import (
    NormalizedIncidentCandidate,
    PermanentRecordError,
)
from war_alarm.pipeline.normalizer import (
    RecordNormalizer,
    clean_and_normalize_text,
)
from war_alarm.pipeline.worker import RecordProcessingWorker


# ==============================================================================
# 1. Deterministic Text Cleaning Unit Tests
# ==============================================================================

def test_clean_and_normalize_text_purges_script_and_style_completely() -> None:
    raw = (
        "<div><script type=\"text/javascript\">alert('xss');\nvar a = 1;</script>"
        "<p>Emergency Alert: Shelling detected!</p>"
        "<style>body { background: red; } p { color: black; }</style></div>"
    )
    cleaned = clean_and_normalize_text(raw)
    assert "alert" not in cleaned
    assert "background" not in cleaned
    assert cleaned == "Emergency Alert: Shelling detected!"


def test_clean_and_normalize_text_unescapes_entities_and_nfc_normalization() -> None:
    # NFC normalization: decomposed hangul 'ㅎ' + 'ㅏ' + 'ㄴ' should compose to '한'
    decomposed_hangul = "\u1112\u1161\u11ab\u1100\u116e\u11a8"  # 한국 decomposed
    raw = f"<p>&quot;위기&amp;경보&quot; &lt;Sector 1&gt; &#39;주의&#39; {decomposed_hangul}</p>"
    cleaned = clean_and_normalize_text(raw)
    assert cleaned == '"위기&경보" <Sector 1> \'주의\' 한국'


def test_clean_and_normalize_text_removes_zero_width_and_control_chars() -> None:
    # Zero width spaces \u200b, non-breaking space \u00a0, control chars \x00, \x07 (bell)
    raw = "Alert\u200b \x00Text\x07 with\u00a0special\u3000spaces"
    cleaned = clean_and_normalize_text(raw)
    assert "\u200b" not in cleaned
    assert "\x00" not in cleaned
    assert "\x07" not in cleaned
    assert cleaned == "Alert Text with special spaces"


def test_clean_and_normalize_text_empty_and_whitespace_only() -> None:
    assert clean_and_normalize_text(None) == ""
    assert clean_and_normalize_text("") == ""
    assert clean_and_normalize_text("   \n\t   ") == ""
    assert clean_and_normalize_text("<script>only script</script>") == ""


# ==============================================================================
# 2. Record Normalizer Unit Tests (Keywords, Regions, Reliability, Time)
# ==============================================================================

def test_normalizer_raises_permanent_error_when_title_and_body_empty() -> None:
    normalizer = RecordNormalizer()
    record = MagicMock(spec=SourceRecord)
    record.id = 101
    record.source_id = "test_src"
    record.title = "<script>alert('bad');</script>"
    record.body_or_summary = "   "
    record.published_at = utc_now()
    record.observed_at = utc_now()
    record.event_time = None
    record.url = "https://example.com/empty"
    record.normalized_url = None

    with pytest.raises(PermanentRecordError) as exc_info:
        normalizer.normalize(record)
    assert "empty after normalization" in str(exc_info.value)
    assert exc_info.value.record_id == 101


def test_normalizer_derives_title_when_title_is_empty_but_body_exists() -> None:
    normalizer = RecordNormalizer()
    record = MagicMock(spec=SourceRecord)
    record.id = 102
    record.source_id = "test_src"
    record.title = "   "
    record.body_or_summary = "<p>서해5도 일대에 공습경보가 발령되었습니다. 주민들은 신속히 대피하세요.</p>"
    record.published_at = utc_now()
    record.observed_at = utc_now()
    record.event_time = None
    record.url = "https://example.com/derived"
    record.normalized_url = None

    candidate = normalizer.normalize(record)
    assert candidate.title.startswith("서해5도 일대에 공습경보가 발령되었습니다.")
    assert candidate.incident_type == "air_raid"
    assert "공습경보" in candidate.keywords
    assert candidate.primary_region == "서해5도"


def test_normalizer_source_reliability_bounds_without_invented_values() -> None:
    normalizer = RecordNormalizer()
    record = MagicMock(spec=SourceRecord)
    record.id = 103
    record.source_id = "gov_src"
    record.title = "긴급 재난 문자: 대피 안내"
    record.body_or_summary = "안전지대로 대피 바랍니다."
    record.published_at = utc_now()
    record.observed_at = utc_now()
    record.event_time = None
    record.url = None
    record.normalized_url = None

    # Case 1: Source with explicit config reliability
    source_with_cfg = MagicMock(spec=Source)
    source_with_cfg.is_official = True
    source_with_cfg.config_json = {"reliability": 0.95}
    source_with_cfg.default_region = "서울"

    cand1 = normalizer.normalize(record, source=source_with_cfg)
    assert cand1.is_official is True
    assert cand1.source_reliability == 0.95
    assert cand1.primary_region == "서울"

    # Case 2: Source without config reliability -> returns None (unconfirmed, no invented scores)
    source_no_cfg = MagicMock(spec=Source)
    source_no_cfg.is_official = True
    source_no_cfg.config_json = {}
    source_no_cfg.default_region = None

    cand2 = normalizer.normalize(record, source=source_no_cfg)
    assert cand2.is_official is True
    assert cand2.source_reliability is None

    # Case 3: Source without config_json -> returns None
    source_none_cfg = MagicMock(spec=Source)
    source_none_cfg.is_official = False
    source_none_cfg.config_json = None
    source_none_cfg.default_region = None

    cand3 = normalizer.normalize(record, source=source_none_cfg)
    assert cand3.is_official is False
    assert cand3.source_reliability is None

    # Case 4: Invalid or out-of-bounds reliability values
    source_invalid = MagicMock(spec=Source, is_official=False, default_region=None)
    source_invalid.config_json = {"reliability": "invalid_number"}
    assert normalizer.normalize(record, source=source_invalid).source_reliability is None

    source_over = MagicMock(spec=Source, is_official=False, default_region=None)
    source_over.config_json = {"reliability": 1.5}
    assert normalizer.normalize(record, source=source_over).source_reliability == 1.0

    source_under = MagicMock(spec=Source, is_official=False, default_region=None)
    source_under.config_json = {"reliability": -0.5}
    assert normalizer.normalize(record, source=source_under).source_reliability == 0.0


def test_normalizer_keyword_and_category_taxonomy() -> None:
    normalizer = RecordNormalizer()
    t0 = datetime(2026, 10, 31, 10, 0, tzinfo=timezone.utc)

    # 1. Missile
    r1 = MagicMock(spec=SourceRecord, id=1, source_id="s1", title="북한 탄도미사일 발사체 시험 발사 포격 도발", body_or_summary=None, published_at=t0, observed_at=t0, event_time=None, url=None, normalized_url=None)
    c1 = normalizer.normalize(r1)
    assert c1.incident_type == "missile"
    assert "탄도미사일" in c1.keywords
    assert "미사일" in c1.keywords
    assert "발사체" in c1.keywords
    assert "발사" in c1.keywords
    assert "포격" in c1.keywords

    # 2. Air raid & Evacuation
    r2 = MagicMock(spec=SourceRecord, id=2, source_id="s1", title="백령도 일대 공습경보 발령 및 대피령", body_or_summary=None, published_at=t0, observed_at=t0, event_time=None, url=None, normalized_url=None)
    c2 = normalizer.normalize(r2)
    assert c2.incident_type == "air_raid"  # air_raid has higher taxonomy priority
    assert "공습경보" in c2.keywords
    assert "대피령" in c2.keywords
    assert c2.primary_region == "백령도"

    # 3. Border clash / drone
    r3 = MagicMock(spec=SourceRecord, id=3, source_id="s1", title="군사분계선 무인기 침투 의심 비행", body_or_summary=None, published_at=t0, observed_at=t0, event_time=None, url=None, normalized_url=None)
    c3 = normalizer.normalize(r3)
    assert c3.incident_type == "border_clash"
    assert "무인기" in c3.keywords
    assert "침투" in c3.keywords


def test_normalizer_future_timestamp_sanity_check() -> None:
    normalizer = RecordNormalizer()
    now = datetime(2026, 10, 31, 12, 0, tzinfo=timezone.utc)
    # Published date is 3 days in the future
    future_published = now + timedelta(days=3)

    record = MagicMock(
        spec=SourceRecord,
        id=99,
        source_id="s1",
        title="긴급 상황 보고",
        body_or_summary="상황 점검 중",
        published_at=future_published,
        observed_at=now,
        event_time=None,
        url=None,
        normalized_url=None,
    )
    cand = normalizer.normalize(record, now=now)
    assert cand.published_at == future_published
    # event_time should be clamped to observed_at to prevent temporal paradoxes in correlation
    assert cand.event_time == now


# ==============================================================================
# 3. Repositories State Transitions & Stale Lock Recovery (Using Real SourceRecord)
# ==============================================================================

def _make_real_source_record(
    *,
    id: int = 1,
    source_id: str = "src1",
    title: str = "Raw Title",
    body_or_summary: str | None = "Raw Summary",
    attempt_count: int = 0,
    processing_status: RecordProcessingStatus = RecordProcessingStatus.PENDING,
    normalization_status: NormalizationStatus = NormalizationStatus.PENDING,
    locked_until: datetime | None = None,
    raw_payload: dict[str, Any] | None = None,
) -> SourceRecord:
    """Instantiate a real SQLAlchemy SourceRecord ORM instance with production schema fields."""
    return SourceRecord(
        id=id,
        source_id=source_id,
        external_id=f"ext:{id}",
        title=title,
        body_or_summary=body_or_summary,
        dedupe_key=f"dedupe:{id}",
        raw_payload=raw_payload or {"upstream_raw": "pristine_feed_data"},
        attempt_count=attempt_count,
        processing_status=processing_status,
        normalization_status=normalization_status,
        locked_until=locked_until,
    )


def test_complete_source_record_processing_updates_statuses_and_payload() -> None:
    original_raw = {"upstream_raw": "pristine_feed_data", "version": 1}
    record = _make_real_source_record(
        id=10,
        locked_until=utc_now() + timedelta(minutes=2),
        raw_payload=dict(original_raw),
    )
    session = MagicMock(spec=Session)
    session.get.return_value = record

    candidate = NormalizedIncidentCandidate(
        record_id=10,
        source_id="src1",
        title="Clean Title",
        summary="Clean Summary",
        content_text="Clean Title\n\nClean Summary",
        observed_at=utc_now(),
        normalized_url="https://alerts.gov/item/10",
        is_official=True,
    )

    res = complete_source_record_processing(session, record_id=10, candidate=candidate)
    assert res.normalization_status == NormalizationStatus.NORMALIZED
    assert res.processing_status == RecordProcessingStatus.PROCESSED
    assert res.locked_until is None
    assert res.normalized_url == "https://alerts.gov/item/10"
    assert res.normalized_payload is not None
    assert res.normalized_payload["title"] == "Clean Title"
    assert res.last_error is None

    # Crucial Contract: original raw_payload MUST be preserved untouched
    assert res.raw_payload == original_raw
    session.flush.assert_called_once()


def test_fail_source_record_processing_quarantines_record() -> None:
    record = _make_real_source_record(id=11, locked_until=utc_now() + timedelta(minutes=2))
    session = MagicMock(spec=Session)
    session.get.return_value = record

    res = fail_source_record_processing(
        session,
        record_id=11,
        error_message="Empty title and body after cleaning",
    )
    assert res.normalization_status == NormalizationStatus.FAILED
    assert res.processing_status == RecordProcessingStatus.FAILED
    assert res.locked_until is None
    assert res.last_error == "Empty title and body after cleaning"
    session.flush.assert_called_once()


def test_retry_source_record_processing_increments_attempts_and_sets_backoff() -> None:
    record = _make_real_source_record(
        id=12,
        processing_status=RecordProcessingStatus.PROCESSING,
        locked_until=utc_now() + timedelta(minutes=2),
        attempt_count=1,
    )
    session = MagicMock(spec=Session)
    session.get.return_value = record

    retry_time = utc_now() + timedelta(seconds=45)
    res = retry_source_record_processing(
        session,
        record_id=12,
        error_message="Database lock conflict",
        next_retry_at=retry_time,
    )
    assert res.processing_status == RecordProcessingStatus.PENDING
    assert res.locked_until is None
    assert res.attempt_count == 2
    assert res.next_retry_at == retry_time
    assert res.last_error == "Database lock conflict"
    session.flush.assert_called_once()


# ==============================================================================
# 4. Worker Batch Execution & Error Isolation Tests
# ==============================================================================

def test_worker_run_once_isolates_failures_and_processes_batch() -> None:
    t0 = datetime(2026, 10, 31, 14, 0, tzinfo=timezone.utc)
    rec_ok = _make_real_source_record(id=1, source_id="src1", title="정상 공습경보", body_or_summary="대피 요망")
    rec_bad = _make_real_source_record(id=2, source_id="src1", title="<script>alert(1)</script>", body_or_summary="   ")  # Permanent failure
    rec_transient = _make_real_source_record(id=3, source_id="src1", title="일시적 에러 발생", body_or_summary="테스트")

    db_records = {1: rec_ok, 2: rec_bad, 3: rec_transient}

    mock_session = MagicMock(spec=Session)

    def mock_get(model_cls: Any, key: Any, **kwargs: Any) -> Any:
        if model_cls is SourceRecord:
            return db_records.get(key)
        return None

    mock_session.get.side_effect = mock_get

    # Mock normalizer that raises a transient error specifically for record 3
    class MockFlakyNormalizer(RecordNormalizer):
        def normalize(self, record: Any, source: Any | None = None, *, now: datetime | None = None) -> NormalizedIncidentCandidate:
            if record.id == 3:
                raise RuntimeError("Simulated transient network timeout")
            return super().normalize(record, source=source, now=now)

    session_factory = MagicMock(spec=sessionmaker)
    session_factory.return_value = mock_session
    mock_session.__enter__.return_value = mock_session
    mock_session.__exit__.return_value = False

    worker = RecordProcessingWorker(
        session_factory=session_factory,
        normalizer=MockFlakyNormalizer(),
    )
    worker.claim_batch = MagicMock(return_value=[rec_ok, rec_bad, rec_transient])  # type: ignore

    res = worker.run_once(batch_size=10, now=t0)
    assert res.claimed_count == 3
    assert res.processed_count == 1
    assert res.failed_count == 1
    assert res.retry_count == 1

    # Verify rec_ok became PROCESSED / NORMALIZED with normalized_payload populated
    assert rec_ok.normalization_status == NormalizationStatus.NORMALIZED
    assert rec_ok.processing_status == RecordProcessingStatus.PROCESSED
    assert rec_ok.locked_until is None
    assert rec_ok.normalized_payload is not None
    assert rec_ok.normalized_payload["title"] == "정상 공습경보"

    # Verify rec_bad became FAILED / FAILED with error quarantined
    assert rec_bad.normalization_status == NormalizationStatus.FAILED
    assert rec_bad.processing_status == RecordProcessingStatus.FAILED
    assert rec_bad.locked_until is None
    assert "empty after normalization" in (rec_bad.last_error or "")

    # Verify rec_transient became PENDING with 1-based attempt and next_retry_at scheduled
    assert rec_transient.processing_status == RecordProcessingStatus.PENDING
    assert rec_transient.locked_until is None
    assert rec_transient.attempt_count == 1
    assert rec_transient.next_retry_at is not None
    assert rec_transient.next_retry_at > t0
    assert "Simulated transient network timeout" in (rec_transient.last_error or "")


def test_worker_backoff_delay_caps_increase_monotonically_across_consecutive_failures() -> None:
    """Verify stored attempt_count translates to 1-based backoff delay caps (5s, 10s, 20s)."""
    t0 = datetime(2026, 10, 31, 12, 0, tzinfo=timezone.utc)
    base_delay = 5.0
    max_delay = 900.0

    # Deterministic upper bound RNG (always returns max delay cap)
    max_rng = lambda low, high: high

    # Attempt 1 (initial failure, stored attempt_count was 0): delay_cap = 5.0 * 2^0 = 5.0
    d1 = calculate_backoff_delay(attempt=1, base_delay=base_delay, max_delay=max_delay, rng=max_rng)
    assert d1 == 5.0

    # Attempt 2 (second failure, stored attempt_count was 1): delay_cap = 5.0 * 2^1 = 10.0
    d2 = calculate_backoff_delay(attempt=2, base_delay=base_delay, max_delay=max_delay, rng=max_rng)
    assert d2 == 10.0

    # Attempt 3 (third failure, stored attempt_count was 2): delay_cap = 5.0 * 2^2 = 20.0
    d3 = calculate_backoff_delay(attempt=3, base_delay=base_delay, max_delay=max_delay, rng=max_rng)
    assert d3 == 20.0

    assert d1 < d2 < d3

    # Verify RecordProcessingWorker correctly passes (attempt_count + 1)
    mock_session = MagicMock(spec=Session)
    mock_session.__enter__.return_value = mock_session
    mock_session.__exit__.return_value = False

    session_factory = MagicMock(spec=sessionmaker)
    session_factory.return_value = mock_session

    class FailingNormalizer(RecordNormalizer):
        def normalize(self, record: Any, source: Any | None = None, *, now: datetime | None = None) -> NormalizedIncidentCandidate:
            raise RuntimeError("Transient network timeout")

    worker = RecordProcessingWorker(session_factory=session_factory, normalizer=FailingNormalizer())

    # Case A: 1st failure (attempt_count was 0) -> delay must be 5.0s
    rec_0 = _make_real_source_record(id=101, attempt_count=0)
    # Case B: 2nd failure (attempt_count was 1) -> delay must be 10.0s
    rec_1 = _make_real_source_record(id=102, attempt_count=1)
    # Case C: 3rd failure (attempt_count was 2) -> delay must be 20.0s
    rec_2 = _make_real_source_record(id=103, attempt_count=2)

    db_map = {101: rec_0, 102: rec_1, 103: rec_2}
    mock_session.get.side_effect = lambda cls, k, **kw: db_map.get(k) if cls is SourceRecord else None

    worker.claim_batch = MagicMock(return_value=[rec_0])  # type: ignore
    worker.run_once(batch_size=1, now=t0, rng=max_rng)
    assert rec_0.attempt_count == 1
    assert rec_0.next_retry_at == t0 + timedelta(seconds=5.0)

    worker.claim_batch = MagicMock(return_value=[rec_1])  # type: ignore
    worker.run_once(batch_size=1, now=t0, rng=max_rng)
    assert rec_1.attempt_count == 2
    assert rec_1.next_retry_at == t0 + timedelta(seconds=10.0)

    worker.claim_batch = MagicMock(return_value=[rec_2])  # type: ignore
    worker.run_once(batch_size=1, now=t0, rng=max_rng)
    assert rec_2.attempt_count == 3
    assert rec_2.next_retry_at == t0 + timedelta(seconds=20.0)


def test_orm_source_record_preserves_pristine_raw_payload_and_persists_candidate() -> None:
    """Verify end-to-end ORM SourceRecord field behavior on production schema."""
    t0 = datetime(2026, 10, 31, 15, 0, tzinfo=timezone.utc)
    raw_input = {"original_feed_id": 9999, "items": [{"sub": 1}]}

    record = _make_real_source_record(
        id=301,
        title="  <p>공습경보</p>  ",
        body_or_summary="<b>지하 대피소로 이동</b>",
        raw_payload=dict(raw_input),
    )
    mock_session = MagicMock(spec=Session)
    mock_session.get.return_value = record

    normalizer = RecordNormalizer()
    candidate = normalizer.normalize(record, now=t0)
    res = complete_source_record_processing(mock_session, record_id=301, candidate=candidate, now=t0)

    # Status updated
    assert res.normalization_status == NormalizationStatus.NORMALIZED
    assert res.processing_status == RecordProcessingStatus.PROCESSED
    assert res.locked_until is None

    # Normalized DTO safely persisted in normalized_payload
    assert res.normalized_payload is not None
    assert res.normalized_payload["title"] == "공습경보"
    assert res.normalized_payload["summary"] == "지하 대피소로 이동"
    assert res.normalized_payload["incident_type"] == "air_raid"

    # Upstream raw_payload MUST be preserved untouched
    assert res.raw_payload == raw_input


def test_claim_source_records_query_compilation_and_retry_filter() -> None:
    """Verify that claim_source_records_for_processing compiles query with next_retry_at clause."""
    t0 = datetime(2026, 10, 31, 16, 0, tzinfo=timezone.utc)
    mock_session = MagicMock(spec=Session)
    mock_scalars = MagicMock()
    mock_scalars.all.return_value = []
    mock_session.scalars.return_value = mock_scalars

    claim_source_records_for_processing(mock_session, batch_size=10, now=t0)

    called_stmt = mock_session.scalars.call_args[0][0]
    sql_str = str(called_stmt.compile(compile_kwargs={"literal_binds": False}))

    assert "source_records.next_retry_at" in sql_str
    assert "source_records.processing_status" in sql_str
    assert "FOR UPDATE" in sql_str.upper()


# ==============================================================================
# 5. PostgreSQL Concurrency & SKIP LOCKED Integration Tests
# ==============================================================================

@pytest.mark.postgres
def test_pg_source_records_skip_locked_and_retry_at_concurrency(
    pg_session_factory: sessionmaker[Session],
) -> None:
    """Verify SKIP LOCKED partitioning and next_retry_at exclusion in true PostgreSQL."""
    t0 = datetime(2026, 10, 31, 15, 0, tzinfo=timezone.utc)

    with session_scope(pg_session_factory) as session:
        src = Source(
            id="t04_pg_src",
            name="T04 Test Source",
            url="https://alerts.example.gov/feed",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            is_enabled=True,
            is_official=True,
        )
        session.merge(src)

        r1 = SourceRecord(
            source_id="t04_pg_src",
            external_id="t04-1",
            title="미사일 발사 경보",
            observed_at=t0,
            processing_status=RecordProcessingStatus.PENDING,
            dedupe_key="ext:t04-1",
        )
        r2 = SourceRecord(
            source_id="t04_pg_src",
            external_id="t04-2",
            title="공습경보 대피령",
            observed_at=t0 + timedelta(seconds=1),
            processing_status=RecordProcessingStatus.PENDING,
            dedupe_key="ext:t04-2",
        )
        session.add_all([r1, r2])
        session.flush()
        r1_id = r1.id
        r2_id = r2.id
        assert r1_id is not None and r2_id is not None
        assert r1_id != r2_id

    s1 = pg_session_factory()
    s2 = pg_session_factory()
    try:
        # Worker 1 claims 1 record
        claimed_1 = claim_source_records_for_processing(s1, batch_size=1, now=t0)
        assert len(claimed_1) == 1
        first_claimed_id = claimed_1[0].id

        # Worker 2 simultaneously claims 1 record: SKIP LOCKED must yield the other record
        claimed_2 = claim_source_records_for_processing(s2, batch_size=1, now=t0)
        assert len(claimed_2) == 1
        second_claimed_id = claimed_2[0].id

        assert first_claimed_id != second_claimed_id
        assert {first_claimed_id, second_claimed_id} == {r1_id, r2_id}

        s1.commit()
        s2.commit()
    finally:
        s1.close()
        s2.close()


@pytest.mark.postgres
def test_pg_source_records_retry_backoff_and_next_retry_at_exclusion(
    pg_session_factory: sessionmaker[Session],
) -> None:
    """Verify in true PostgreSQL that pending records in backoff are excluded from claiming."""
    t0 = datetime(2026, 10, 31, 16, 0, tzinfo=timezone.utc)

    with session_scope(pg_session_factory) as session:
        src = Source(
            id="t04_pg_src2",
            name="T04 Test Source 2",
            url="https://alerts.example.gov/feed2",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            is_enabled=True,
            is_official=True,
        )
        session.merge(src)

        # Record 1: in backoff (next_retry_at is 30 seconds into the future)
        r_unexpired = SourceRecord(
            source_id="t04_pg_src2",
            external_id="t04-unexpired",
            title="미사일 대피 (재시도 대기중)",
            observed_at=t0,
            processing_status=RecordProcessingStatus.PENDING,
            attempt_count=1,
            next_retry_at=t0 + timedelta(seconds=30),
            dedupe_key="ext:t04-unexpired",
        )
        # Record 2: retry delay has passed (next_retry_at was 1 second ago)
        r_due = SourceRecord(
            source_id="t04_pg_src2",
            external_id="t04-due",
            title="공습경보 (재시도 도래)",
            observed_at=t0,
            processing_status=RecordProcessingStatus.PENDING,
            attempt_count=1,
            next_retry_at=t0 - timedelta(seconds=1),
            dedupe_key="ext:t04-due",
        )
        # Record 3: initial pending item (next_retry_at IS NULL)
        r_fresh = SourceRecord(
            source_id="t04_pg_src2",
            external_id="t04-fresh",
            title="새로운 경보 (최초)",
            observed_at=t0 + timedelta(seconds=1),
            processing_status=RecordProcessingStatus.PENDING,
            attempt_count=0,
            next_retry_at=None,
            dedupe_key="ext:t04-fresh",
        )
        session.add_all([r_unexpired, r_due, r_fresh])
        session.flush()
        due_id, fresh_id = r_due.id, r_fresh.id

    with session_scope(pg_session_factory) as session:
        claimed = claim_source_records_for_processing(session, batch_size=10, now=t0)
        claimed_ids = [r.id for r in claimed]

        # r_unexpired MUST be excluded!
        assert due_id in claimed_ids
        assert fresh_id in claimed_ids
        assert r_unexpired.id not in claimed_ids


@pytest.mark.postgres
def test_pg_source_records_complete_fail_and_stale_recovery(
    pg_session_factory: sessionmaker[Session],
) -> None:
    """Verify complete, fail, and stale lock recovery in true PostgreSQL."""
    t0 = datetime(2026, 10, 31, 17, 0, tzinfo=timezone.utc)
    raw_payload_data = {"feed_guid": "guid-777", "origin": "rss_item"}

    with session_scope(pg_session_factory) as session:
        src = Source(
            id="t04_pg_src3",
            name="T04 Test Source 3",
            url="https://alerts.example.gov/feed3",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            is_enabled=True,
            is_official=True,
        )
        session.merge(src)

        r_normal = SourceRecord(
            source_id="t04_pg_src3",
            external_id="t04-norm",
            title="정상 레코드",
            body_or_summary="정상 본문",
            observed_at=t0,
            processing_status=RecordProcessingStatus.PROCESSING,
            locked_until=t0 + timedelta(minutes=2),
            raw_payload=raw_payload_data,
            dedupe_key="ext:t04-norm",
        )
        r_fail = SourceRecord(
            source_id="t04_pg_src3",
            external_id="t04-fail",
            title="파손 레코드",
            observed_at=t0,
            processing_status=RecordProcessingStatus.PROCESSING,
            locked_until=t0 + timedelta(minutes=2),
            dedupe_key="ext:t04-fail",
        )
        r_stale = SourceRecord(
            source_id="t04_pg_src3",
            external_id="t04-stale",
            title="크래시 레코드 (락 만료)",
            observed_at=t0 - timedelta(minutes=5),
            processing_status=RecordProcessingStatus.PROCESSING,
            locked_until=t0 - timedelta(seconds=1),  # Expired lock
            dedupe_key="ext:t04-stale",
        )
        session.add_all([r_normal, r_fail, r_stale])
        session.flush()
        norm_id, fail_id, stale_id = r_normal.id, r_fail.id, r_stale.id

    # 1. Complete processing
    candidate = NormalizedIncidentCandidate(
        record_id=norm_id,
        source_id="t04_pg_src3",
        title="정제된 정상 레코드",
        summary="정제된 본문",
        content_text="정제된 정상 레코드\n\n정제된 본문",
        observed_at=t0,
        normalized_url="https://alerts.example.gov/norm",
        incident_type="general_alert",
    )
    with session_scope(pg_session_factory) as session:
        complete_source_record_processing(session, record_id=norm_id, candidate=candidate, now=t0)
        fail_source_record_processing(session, record_id=fail_id, error_message="Corrupted XML schema", now=t0)
        recovered_count = recover_stale_record_locks(session, now=t0)
        assert recovered_count == 1

    # Verify directly from DB in a fresh transaction
    with session_scope(pg_session_factory) as session:
        rec_norm = session.get(SourceRecord, norm_id)
        assert rec_norm is not None
        assert rec_norm.normalization_status == NormalizationStatus.NORMALIZED
        assert rec_norm.processing_status == RecordProcessingStatus.PROCESSED
        assert rec_norm.locked_until is None
        assert rec_norm.normalized_payload is not None
        assert rec_norm.normalized_payload["title"] == "정제된 정상 레코드"
        # Raw payload remains untouched
        assert rec_norm.raw_payload == raw_payload_data

        rec_fail = session.get(SourceRecord, fail_id)
        assert rec_fail is not None
        assert rec_fail.normalization_status == NormalizationStatus.FAILED
        assert rec_fail.processing_status == RecordProcessingStatus.FAILED
        assert rec_fail.locked_until is None
        assert rec_fail.last_error == "Corrupted XML schema"

        rec_stale = session.get(SourceRecord, stale_id)
        assert rec_stale is not None
        assert rec_stale.processing_status == RecordProcessingStatus.PENDING
        assert rec_stale.locked_until is None

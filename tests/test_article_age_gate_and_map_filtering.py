"""Regression test suite for Article Age Gate and Map Event-Time Filtering (T13).

Covers:
1. Article Age Gate:
   - Within 72h window: map_eligible=True, map_exclusion_reason=None.
   - Older than 72h (73h): map_eligible=False, map_exclusion_reason='stale_article'.
   - Missing published_at & event_time: observed_at not conflated, map_eligible=False, map_exclusion_reason='published_at_missing'.
   - Body/raw extracted event_time honored: map_eligible=True when within 72h.
2. Map Query 7-day filter:
   - Filtered by `Incident.event_time >= cutoff_utc` (not `last_observed_at`).
   - Incidents with `event_time IS NULL` excluded.
   - Incidents with old event_time excluded even if last_observed_at is today.
3. Alerting Suppression:
   - Stale and missing publication articles do NOT enter R001~R008 alert rules.
   - Result in LOG_ONLY with STALE_ARTICLE or PUBLISHED_AT_MISSING rule_id.
   - Enqueue 0 alerts into AlertOutbox.
4. CLI Management Command:
   - `mark_stale_incidents`: dry-run identifies targets without mutating DB.
   - `apply=True`: marks stale and missing incidents.
   - Idempotent: repeated runs produce 0 updates.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import time
from types import SimpleNamespace
from typing import Any
import pytest
from sqlalchemy.orm import Session, sessionmaker

from war_alarm.cli import mark_stale_incidents
from war_alarm.collector.feed_parser import parse_date_string_to_utc, struct_time_to_utc
from war_alarm.db.base import Base
from war_alarm.db.models import Incident, IncidentSource, Source, SourceRecord
from war_alarm.db.repositories import query_clustered_map_incidents_and_unlocated
from war_alarm.domain.enums import (
    AssessmentAction,
    IncidentStatus,
    NormalizationStatus,
    ParserType,
    RecordProcessingStatus,
    SeverityLevel,
    SourceType,
    VerificationStatus,
)
from war_alarm.domain.keys import utc_now
from war_alarm.engine.evaluator import RuleEvaluator
from war_alarm.engine.service import build_alert_inputs
from war_alarm.pipeline.base import NormalizedIncidentCandidate
from war_alarm.pipeline.normalizer import RecordNormalizer, evaluate_map_eligibility
from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.pool import StaticPool


@pytest.fixture
def in_memory_engine():
    """In-memory SQLite engine with BigInteger mapped to Integer for autoincrement PKs."""
    modified_cols = []
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(col.type, "_variant_mapping", {}):
                original_type = col.type
                col.type = col.type.with_variant(Integer, "sqlite")
                modified_cols.append((col, original_type))

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()
        for col, orig in modified_cols:
            col.type = orig


@pytest.fixture
def session_factory(in_memory_engine) -> sessionmaker[Session]:
    return sessionmaker(bind=in_memory_engine, autocommit=False, autoflush=False)


# ---------------------------------------------------------------------------
# 1. Article Age Gate Normalizer Tests
# ---------------------------------------------------------------------------
def test_article_age_gate_within_72h_passes() -> None:
    """Articles published within max_article_age_hours (e.g. 71h ago) pass the map gate."""
    now = utc_now()
    published = now - timedelta(hours=71)
    observed = now

    record = SimpleNamespace(
        id=9001,
        source_id="kr-yonhap-nk-rss",
        title="북한, 평양 순안 일대에서 탄도미사일 발사",
        body_or_summary="합참은 북한이 동해상으로 미상 탄도미사일을 발사했다고 밝혔다.",
        published_at=published,
        observed_at=observed,
        event_time=None,
        url="https://example.com/missile-fresh",
    )

    normalizer = RecordNormalizer(max_article_age_hours=72)
    cand = normalizer.normalize(record, now=now)

    assert cand.event_time == published
    assert cand.map_eligible is True
    assert cand.map_exclusion_reason is None
    assert cand.primary_region == "순안"


def test_article_age_gate_older_than_72h_marked_stale() -> None:
    """Articles older than max_article_age_hours (e.g. 73h ago, 2022 article) are marked stale_article."""
    now = utc_now()
    published = now - timedelta(hours=73)
    observed = now

    record = SimpleNamespace(
        id=9002,
        source_id="us-osan-ab-news-rss",
        title="북한, 평양 순안 일대에서 탄도미사일 발사",
        body_or_summary="2022년 과거 훈련 및 미사일 발사 동향 아카이브 기사.",
        published_at=published,
        observed_at=observed,
        event_time=None,
        url="https://example.com/missile-stale-2022",
    )

    normalizer = RecordNormalizer(max_article_age_hours=72)
    cand = normalizer.normalize(record, now=now)

    assert cand.event_time == published
    assert cand.map_eligible is False
    assert cand.map_exclusion_reason == "stale_article"


def test_article_age_gate_missing_published_at_marked_missing() -> None:
    """When both published_at and event_time are missing, observed_at is NOT used as event_time,
    and map_exclusion_reason is 'published_at_missing'.
    """
    now = utc_now()
    observed = now

    record = SimpleNamespace(
        id=9003,
        source_id="kr-yonhap-nk-rss",
        title="북한, 평양 순안 일대에서 탄도미사일 발사",
        body_or_summary="발행 시각 메타데이터가 완전히 누락된 기사.",
        published_at=None,
        observed_at=observed,
        event_time=None,
        url="https://example.com/missile-no-pubdate",
    )

    normalizer = RecordNormalizer(max_article_age_hours=72)
    cand = normalizer.normalize(record, now=now)

    assert cand.event_time is None
    assert cand.map_eligible is False
    assert cand.map_exclusion_reason == "published_at_missing"


def test_article_age_gate_event_time_from_raw_record_honored() -> None:
    """If published_at is None but event_time was extracted from body (raw_event_time present),
    it is honored as reference time within the age gate.
    """
    now = utc_now()
    event_ts = now - timedelta(hours=12)

    record = SimpleNamespace(
        id=9004,
        source_id="kr-yonhap-nk-rss",
        title="북한, 평양 순안 일대에서 탄도미사일 발사",
        body_or_summary="12시간 전 발생한 미사일 시험 발사.",
        published_at=None,
        observed_at=now,
        event_time=event_ts,
        url="https://example.com/missile-body-event-time",
    )

    normalizer = RecordNormalizer(max_article_age_hours=72)
    cand = normalizer.normalize(record, now=now)

    assert cand.event_time == event_ts
    assert cand.map_eligible is True
    assert cand.map_exclusion_reason is None


# ---------------------------------------------------------------------------
# 2. Map Query Retention & Event-Time Filtering Tests
# ---------------------------------------------------------------------------
def test_map_query_enforces_event_time_retention_and_filters_missing(
    session_factory: sessionmaker[Session],
) -> None:
    """Map query (query_clustered_map_incidents_and_unlocated) must filter strictly by
    `Incident.event_time >= cutoff_utc`, excluding NULL event_time and old events collected today.
    """
    now = utc_now()

    with session_factory() as session:
        # Case A: Fresh event (event_time = 2 hours ago, observed today) -> Included
        inc_fresh = Incident(
            representative_title="동해상 북한 미사일 발사",
            summary="오늘 발생한 탄도미사일 발사",
            incident_type="missile",
            region="동해",
            severity=SeverityLevel.CRITICAL,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now,
            last_observed_at=now,
            event_time=now - timedelta(hours=2),
            created_at=now,
            updated_at=now,
        )

        # Case B: 2022 Archive article collected TODAY (last_observed_at = now, event_time = 2 years ago) -> Excluded
        inc_2022_archived = Incident(
            representative_title="2022년 과거 동해상 훈련",
            summary="과거 2022년 아카이브 기사",
            incident_type="missile",
            region="동해",
            severity=SeverityLevel.CRITICAL,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now,
            last_observed_at=now,
            event_time=now - timedelta(days=365 * 2),
            created_at=now,
            updated_at=now,
        )

        # Case C: Missing event_time collected today (last_observed_at = now, event_time = None) -> Excluded
        inc_missing_time = Incident(
            representative_title="발행일 미상 동해 훈련",
            summary="시간 정보가 누락된 기사",
            incident_type="missile",
            region="동해",
            severity=SeverityLevel.CRITICAL,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now,
            last_observed_at=now,
            event_time=None,
            created_at=now,
            updated_at=now,
        )

        session.add_all([inc_fresh, inc_2022_archived, inc_missing_time])
        session.commit()

        located, unlocated = query_clustered_map_incidents_and_unlocated(session, now=now)

        # Only the fresh incident should appear on map
        assert len(located) == 1
        assert located[0].representative_title == "동해상 북한 미사일 발사"
        assert located[0].incident_id == inc_fresh.id


# ---------------------------------------------------------------------------
# 3. Alert Suppression for Stale & Missing Published Articles
# ---------------------------------------------------------------------------
def test_alerts_suppressed_for_stale_and_missing_articles() -> None:
    """When an incident consists of stale or missing-published-date records,
    RuleEvaluator returns LOG_ONLY without evaluating R001~R008 matrix,
    and build_alert_inputs generates 0 alert items.
    """
    now = utc_now()
    evaluator = RuleEvaluator()
    dummy_sources: dict[str, Any] = {
        "us-indopacom-news-rss": SimpleNamespace(id="us-indopacom-news-rss", is_official=True, config_json={"reliability": 0.95})
    }

    # Stale candidate
    stale_cand = NormalizedIncidentCandidate(
        record_id=101,
        source_id="us-indopacom-news-rss",
        title="2022 Missile Launch Report",
        summary="Old article from 2022",
        content_text="2022 Missile Launch Report\nOld article from 2022",
        published_at=now - timedelta(days=500),
        observed_at=now,
        event_time=now - timedelta(days=500),
        is_official=True,
        incident_type="missile",
        primary_region="동해",
        report_kind="event",
        map_eligible=False,
        map_exclusion_reason="stale_article",
    )

    decision_stale = evaluator.evaluate(
        incident_id=1001,
        records=[stale_cand],
        sources=dummy_sources,
        now=now,
    )

    assert decision_stale.action == AssessmentAction.LOG_ONLY
    assert decision_stale.rule_id == "STALE_ARTICLE"
    assert "Article age gate excluded" in decision_stale.decision_reason

    # Build alert inputs must produce 0 alert items
    incident_obj = Incident(
        id=1001,
        representative_title=stale_cand.title,
        summary=stale_cand.summary,
        incident_type="missile",
        region="동해",
    )
    alerts = build_alert_inputs(
        decision=decision_stale,
        incident=incident_obj,
        escalation_token=None,
        alert_channels=["discord", "telegram"],
    )
    assert alerts == []

    # Missing published date candidate
    missing_cand = NormalizedIncidentCandidate(
        record_id=102,
        source_id="us-indopacom-news-rss",
        title="Undated Missile Launch",
        summary="Missing published date",
        content_text="Undated Missile Launch",
        published_at=None,
        observed_at=now,
        event_time=None,
        is_official=True,
        incident_type="missile",
        primary_region="동해",
        report_kind="event",
        map_eligible=False,
        map_exclusion_reason="published_at_missing",
    )

    decision_missing = evaluator.evaluate(
        incident_id=1002,
        records=[missing_cand],
        sources=dummy_sources,
        now=now,
    )

    assert decision_missing.action == AssessmentAction.LOG_ONLY
    assert decision_missing.rule_id == "PUBLISHED_AT_MISSING"
    assert "Article age gate excluded" in decision_missing.decision_reason


def test_stale_reaction_alone_suppresses_alerts_and_r008() -> None:
    """A-1: 2022 reaction article with CRITICAL keyword must be LOG_ONLY, never R008/OPERATOR_REVIEW."""
    now = utc_now()
    evaluator = RuleEvaluator()
    dummy_sources: dict[str, Any] = {
        "intl-bbc-asia-rss": SimpleNamespace(id="intl-bbc-asia-rss", is_official=False, config_json={"reliability": 0.8})
    }

    stale_reaction = NormalizedIncidentCandidate(
        record_id=201,
        source_id="intl-bbc-asia-rss",
        title="中, 北 핵실험 준비 완료 담화 비난",
        summary="중국 외교부는 비난 성명을 냈다.",
        content_text="中, 北 핵실험 준비 완료 담화 비난",
        published_at=now - timedelta(days=700),
        observed_at=now,
        event_time=now - timedelta(days=700),
        is_official=False,
        incident_type="nuclear_cbrn",
        primary_region="평양",
        report_kind="reaction",
        map_eligible=False,
        map_exclusion_reason="stale_article",
    )

    decision = evaluator.evaluate(
        incident_id=2001,
        records=[stale_reaction],
        sources=dummy_sources,
        now=now,
    )

    assert decision.action == AssessmentAction.LOG_ONLY
    assert decision.rule_id == "STALE_ARTICLE"
    assert "R008" not in decision.rule_id

    incident_obj = Incident(
        id=2001,
        representative_title=stale_reaction.title,
        summary=stale_reaction.summary,
        incident_type="nuclear_cbrn",
        region="평양",
    )
    alerts = build_alert_inputs(
        decision=decision,
        incident=incident_obj,
        escalation_token=None,
        alert_channels=["discord"],
    )
    assert len(alerts) == 0


def test_stale_analysis_alone_suppresses_alerts() -> None:
    """A-1: 2022 analysis article alone must be LOG_ONLY."""
    now = utc_now()
    evaluator = RuleEvaluator()
    dummy_sources: dict[str, Any] = {
        "intl-foxnews-politics-rss": SimpleNamespace(id="intl-foxnews-politics-rss", is_official=False, config_json={"reliability": 0.8})
    }

    stale_analysis = NormalizedIncidentCandidate(
        record_id=202,
        source_id="intl-foxnews-politics-rss",
        title="전문가, 北 미사일 위협 분석",
        summary="과거 분석 리포트",
        content_text="전문가, 北 미사일 위협 분석",
        published_at=now - timedelta(days=700),
        observed_at=now,
        event_time=now - timedelta(days=700),
        is_official=False,
        incident_type="missile",
        primary_region="동해",
        report_kind="analysis",
        map_eligible=False,
        map_exclusion_reason="stale_article",
    )

    decision = evaluator.evaluate(
        incident_id=2002,
        records=[stale_analysis],
        sources=dummy_sources,
        now=now,
    )

    assert decision.action == AssessmentAction.LOG_ONLY
    assert decision.rule_id == "STALE_ARTICLE"


def test_stale_record_mixed_with_fresh_not_counted_towards_multi_source() -> None:
    """A-1: When a fresh event is linked with a 2022 event from another source,
    the 2022 event is excluded from corroboration (does not escalate to MULTI_SOURCE_CONFIRMED).
    """
    now = utc_now()
    evaluator = RuleEvaluator()
    sources: dict[str, Any] = {
        "source_fresh": SimpleNamespace(id="source_fresh", is_official=False, config_json={"reliability": 0.8}),
        "source_stale_2022": SimpleNamespace(id="source_stale_2022", is_official=False, config_json={"reliability": 0.8}),
    }

    fresh_cand = NormalizedIncidentCandidate(
        record_id=301,
        source_id="source_fresh",
        title="北, 동해상으로 미사일 발사",
        summary="오늘 발생한 미사일 발사",
        content_text="北, 동해상으로 미사일 발사",
        published_at=now - timedelta(hours=1),
        observed_at=now,
        event_time=now - timedelta(hours=1),
        is_official=False,
        incident_type="missile",
        primary_region="동해",
        report_kind="event",
        map_eligible=True,
        map_exclusion_reason=None,
    )

    stale_cand = NormalizedIncidentCandidate(
        record_id=302,
        source_id="source_stale_2022",
        title="2022년 과거 북한 미사일 발사",
        summary="과거 미사일 발사",
        content_text="2022년 과거 북한 미사일 발사",
        published_at=now - timedelta(days=700),
        observed_at=now,
        event_time=now - timedelta(days=700),
        is_official=False,
        incident_type="missile",
        primary_region="동해",
        report_kind="event",
        map_eligible=False,
        map_exclusion_reason="stale_article",
    )

    decision = evaluator.evaluate(
        incident_id=3001,
        records=[fresh_cand, stale_cand],
        sources=sources,
        now=now,
    )

    # Must be SINGLE_SOURCE, not MULTI_SOURCE_CONFIRMED
    assert decision.verification_status == VerificationStatus.SINGLE_SOURCE


def test_feed_parser_epoch_zero_and_date_parsing_fallback() -> None:
    """A-2: Epoch 0 (<= 1970) returns None; unparseable returns None; valid date formats succeed."""
    # 1. Epoch 0 struct_time (1970-01-01 00:00:00)
    epoch_st = time.gmtime(0)
    assert struct_time_to_utc(epoch_st) is None
    assert struct_time_to_utc(None) is None

    # 2. Negative/pre-1970 or 1970
    st_1969 = time.struct_time((1969, 12, 31, 23, 59, 59, 2, 365, 0))
    assert struct_time_to_utc(st_1969) is None

    # 3. Unparseable string
    assert parse_date_string_to_utc(None) is None
    assert parse_date_string_to_utc("") is None
    assert parse_date_string_to_utc("   ") is None
    assert parse_date_string_to_utc("invalid-date-string-xyz") is None
    assert parse_date_string_to_utc("1970-01-01T00:00:00Z") is None
    assert parse_date_string_to_utc("Thu, 01 Jan 1970 00:00:00 GMT") is None

    # 4. Valid RFC 822 / 2822 format
    rfc_date = "Thu, 06 Nov 2026 14:09:50 GMT"
    parsed_rfc = parse_date_string_to_utc(rfc_date)
    assert parsed_rfc == datetime(2026, 11, 6, 14, 9, 50, tzinfo=timezone.utc)

    # 5. Valid ISO 8601 format
    iso_date = "2026-11-06T14:09:50Z"
    parsed_iso = parse_date_string_to_utc(iso_date)
    assert parsed_iso == datetime(2026, 11, 6, 14, 9, 50, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# 4. CLI Management Command (mark_stale_incidents) Tests
# ---------------------------------------------------------------------------
def test_cli_mark_stale_dry_run_and_apply_idempotent(
    session_factory: sessionmaker[Session],
) -> None:
    """Test `mark_stale_incidents`:
    1. Dry-run identifies targets without mutating DB.
    2. Apply mode persists updates to map_eligible and map_exclusion_reason.
    3. Re-running is idempotent and produces 0 updates.
    """
    now = utc_now()

    with session_factory() as session:
        # 1. Fresh incident: event_time 10h ago, map_eligible=True -> Should NOT be marked
        inc_fresh = Incident(
            representative_title="최신 10시간 전 미사일",
            summary="최신 정상 사건",
            incident_type="missile",
            region="동해",
            severity=SeverityLevel.CRITICAL,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now,
            last_observed_at=now,
            event_time=now - timedelta(hours=10),
            map_eligible=True,
            map_exclusion_reason=None,
            created_at=now,
            updated_at=now,
        )

        # 2. Stale incident: event_time 80h ago (exceeds 72h), map_eligible=True -> Mark as 'stale_article'
        inc_stale = Incident(
            representative_title="80시간 전 과거 미사일",
            summary="오래된 기사",
            incident_type="missile",
            region="동해",
            severity=SeverityLevel.CRITICAL,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now,
            last_observed_at=now,
            event_time=now - timedelta(hours=80),
            map_eligible=True,
            map_exclusion_reason=None,
            created_at=now,
            updated_at=now,
        )

        # 3. Missing pubdate incident: event_time is None, map_eligible=True -> Mark as 'published_at_missing'
        inc_missing = Incident(
            representative_title="발행일 누락 미사일",
            summary="시간 정보 누락",
            incident_type="missile",
            region="동해",
            severity=SeverityLevel.CRITICAL,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now,
            last_observed_at=now,
            event_time=None,
            map_eligible=True,
            map_exclusion_reason=None,
            created_at=now,
            updated_at=now,
        )

        session.add_all([inc_fresh, inc_stale, inc_missing])
        session.commit()

        # Phase 1: Dry Run
        res_dry = mark_stale_incidents(
            session,
            max_age_hours=72,
            apply=False,
            now=now,
        )
        assert res_dry["apply"] is False
        assert res_dry["total_targets"] == 2
        assert res_dry["stale_count"] == 1
        assert res_dry["missing_count"] == 1
        assert res_dry["updated_count"] == 0

        # DB must NOT be mutated in dry-run
        session.refresh(inc_stale)
        session.refresh(inc_missing)
        assert inc_stale.map_eligible is True
        assert inc_stale.map_exclusion_reason is None
        assert inc_missing.map_eligible is True
        assert inc_missing.map_exclusion_reason is None

        # Phase 2: Apply
        res_apply = mark_stale_incidents(
            session,
            max_age_hours=72,
            apply=True,
            now=now,
        )
        session.commit()

        assert res_apply["apply"] is True
        assert res_apply["total_targets"] == 2
        assert res_apply["updated_count"] == 2

        session.refresh(inc_fresh)
        session.refresh(inc_stale)
        session.refresh(inc_missing)

        assert inc_fresh.map_eligible is True
        assert inc_fresh.map_exclusion_reason is None

        assert inc_stale.map_eligible is False
        assert inc_stale.map_exclusion_reason == "stale_article"

        assert inc_missing.map_eligible is False
        assert inc_missing.map_exclusion_reason == "published_at_missing"

        # Phase 3: Idempotent Re-execution
        res_reapply = mark_stale_incidents(
            session,
            max_age_hours=72,
            apply=True,
            now=now,
        )
        session.commit()

        assert res_reapply["total_targets"] == 0
        assert res_reapply["updated_count"] == 0


def test_cli_recalculate_map_and_requeue_dead_letter(
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Task S-07: Verify `war-alarm incidents recalculate-map` and `war-alarm alerts requeue-dead-letter` CLI."""
    from types import SimpleNamespace
    import war_alarm.cli as cli_mod
    from war_alarm.db.models import AlertOutbox
    from war_alarm.domain.enums import AlertOutboxStatus

    now = utc_now()
    with session_factory() as session:
        inc = Incident(
            representative_title="북한, 평양 순안 일대에서 탄도미사일 발사",
            summary="합참은 평양 순안 일대 미사일 발사를 포착했다고 밝혔다.",
            incident_type="general_alert",
            region=None,
            severity=SeverityLevel.CRITICAL,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now,
            last_observed_at=now,
            event_time=now,
            map_eligible=False,
            map_exclusion_reason="no_location",
            created_at=now,
            updated_at=now,
        )
        session.add(inc)
        session.flush()

        dl1 = AlertOutbox(
            incident_id=inc.id,
            channel="telegram",
            idempotency_key="s07-dl-1",
            status=AlertOutboxStatus.DEAD_LETTER,
            attempt_count=5,
            next_attempt_at=now,
            created_at=now,
            updated_at=now,
        )
        dl2 = AlertOutbox(
            incident_id=inc.id,
            channel="discord",
            idempotency_key="s07-dl-2",
            status=AlertOutboxStatus.DEAD_LETTER,
            attempt_count=5,
            next_attempt_at=now,
            created_at=now,
            updated_at=now,
        )
        sent_item = AlertOutbox(
            incident_id=inc.id,
            channel="slack",
            idempotency_key="s07-sent-1",
            status=AlertOutboxStatus.SENT,
            attempt_count=1,
            next_attempt_at=now,
            sent_at=now,
            created_at=now,
            updated_at=now,
        )
        session.add_all([dl1, dl2, sent_item])
        session.commit()
        inc_id = inc.id
        dl1_id = dl1.id
        dl2_id = dl2.id
        sent_id = sent_item.id

    monkeypatch.setattr(cli_mod, "get_settings", lambda: SimpleNamespace(database_url="sqlite:///:memory:"))
    monkeypatch.setattr(cli_mod, "create_session_factory", lambda _url: session_factory)

    # 1. recalculate-map dry-run does not mutate DB
    rc_dry = cli_mod.main(["incidents", "recalculate-map"])
    assert rc_dry == 0
    out_dry = capsys.readouterr().out
    assert "[DRY-RUN]" in out_dry
    with session_factory() as session:
        row = session.get(Incident, inc_id)
        assert row is not None and row.map_eligible is False

    # 2. recalculate-map --apply persists updated region and map_eligible=True
    rc_apply = cli_mod.main(["incidents", "recalculate-map", "--apply"])
    assert rc_apply == 0
    out_apply = capsys.readouterr().out
    assert "[APPLIED]" in out_apply
    with session_factory() as session:
        row = session.get(Incident, inc_id)
        assert row is not None
        assert row.region == "순안"
        assert row.map_eligible is True

    # 3. alerts requeue-dead-letter --id single item
    rc_id = cli_mod.main(["alerts", "requeue-dead-letter", "--id", str(dl1_id)])
    assert rc_id == 0
    out_id = capsys.readouterr().out
    assert "[APPLIED] Requeued 1 dead-letter alert(s)" in out_id
    with session_factory() as session:
        a1 = session.get(AlertOutbox, dl1_id)
        a2 = session.get(AlertOutbox, dl2_id)
        assert a1 is not None and a1.status == AlertOutboxStatus.PENDING
        assert a2 is not None and a2.status == AlertOutboxStatus.DEAD_LETTER

    # 4. alerts requeue-dead-letter --all re-queues remaining dead_letter rows only
    rc_all = cli_mod.main(["alerts", "requeue-dead-letter", "--all"])
    assert rc_all == 0
    out_all = capsys.readouterr().out
    assert f"[{dl2_id}]" in out_all
    with session_factory() as session:
        a2 = session.get(AlertOutbox, dl2_id)
        s1 = session.get(AlertOutbox, sent_id)
        assert a2 is not None and a2.status == AlertOutboxStatus.PENDING
        assert s1 is not None and s1.status == AlertOutboxStatus.SENT

    # 5. alerts requeue-dead-letter --id on non-dead-letter row returns non-zero exit code
    rc_err = cli_mod.main(["alerts", "requeue-dead-letter", "--id", str(sent_id)])
    assert rc_err == 1
    assert "[ERROR]" in capsys.readouterr().err

    # 6. CLI help for requeue-dead-letter documents immediate PENDING/attempt_count=0 reset caution
    parser = cli_mod._build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["alerts", "requeue-dead-letter", "--help"])
    help_text = capsys.readouterr().out
    assert "CAUTION" in help_text
    assert "attempt_count=0" in help_text


def test_cli_gazetteer_audit_offline(capsys) -> None:
    """Task S-05: war-alarm gazetteer audit reports counts, provenance, and needs_review offline."""
    import json
    import war_alarm.cli as cli_mod
    from war_alarm.domain.coordinates import KOREA_THEATER_GAZETTEER

    full_report = cli_mod.audit_gazetteer_entries()
    assert full_report["total_entries"] == len(KOREA_THEATER_GAZETTEER)
    expected_needs_review = sum(1 for e in KOREA_THEATER_GAZETTEER.values() if e.needs_review)
    assert full_report["needs_review_count"] == expected_needs_review
    assert full_report["needs_review_count"] > 0
    assert full_report["verified_count"] == full_report["total_entries"] - expected_needs_review
    assert len(full_report["items"]) == full_report["total_entries"]
    assert full_report["by_precision"]["area"] >= 1
    assert full_report["by_source_kind"]["wikidata"] >= 1
    expected_unverified = sum(1 for e in KOREA_THEATER_GAZETTEER.values() if e.source == "unverified")
    assert full_report["by_source_kind"]["unverified"] == expected_unverified == 14
    assert full_report["needs_review_count"] == 15

    # Cross-check Wikidata report metadata enrichment for an audited entry
    dmz_item = next(item for item in full_report["items"] if item["name"] == "군사분계선")
    assert dmz_item["precision"] == "area"
    assert dmz_item["wikidata_verdict"] == "REVIEW"

    # CLI --needs-review-only --json filters strictly to needs_review or area entries
    rc_json = cli_mod.main(["gazetteer", "audit", "--needs-review-only", "--json"])
    assert rc_json == 0
    parsed = json.loads(capsys.readouterr().out)
    filtered_names = {item["name"] for item in parsed["items"]}
    assert "군사분계선" in filtered_names
    assert "신포" in filtered_names
    assert "서울" not in filtered_names
    for item in parsed["items"]:
        assert item["needs_review"] is True or item["precision"] == "area"

    # CLI human-readable output prints header and entries
    rc_text = cli_mod.main(["gazetteer", "audit", "--needs-review-only"])
    assert rc_text == 0
    text_out = capsys.readouterr().out
    assert "[GAZETTEER AUDIT]" in text_out
    assert "NEEDS_REVIEW" in text_out
    assert "신포" in text_out

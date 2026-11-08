"""Test suite for cross-source event clustering and multi-article map popups (T13 / Part B).

Covers:
1. Cross-Source Same-Event Clustering:
   - Yonhap + BBC, Donghae missile, 1h diff -> 1 cluster, articles 2, highest severity, multi_source_confirmed.
2. Official Source Upgrade:
   - Official source (e.g. US INDOPACOM) + media -> official_confirmed.
3. Time Window Split:
   - 4h diff (> 3h window) -> 2 separate clusters.
4. Weapon Conflict Split:
   - SRBM vs ICBM in Donghae -> 2 separate clusters.
5. Region Conflict Split:
   - Donghae vs West Sea -> 2 separate clusters.
6. Null Region Split:
   - Both region=None -> 2 separate clusters.
7. Age Gate Split:
   - Stale article (2022) + Fresh article -> separated, stale article not merged into fresh cluster.
8. Map API & Multi-Article DTO:
   - GET /api/v1/map/incidents returns `articles` array and `source_count >= 2`.
   - Articles sorted chronologically (published_at ASC).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
import pytest
from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm.db.base import Base
from war_alarm.db.models import Incident, IncidentSource, Source, SourceRecord
from war_alarm.db.repositories import query_clustered_map_incidents_and_unlocated
from war_alarm.domain.enums import (
    IncidentStatus,
    NormalizationStatus,
    ParserType,
    RecordProcessingStatus,
    SeverityLevel,
    SourceType,
    VerificationStatus,
)
from war_alarm.domain.keys import utc_now
from war_alarm.pipeline.clustering import (
    ClusterMember,
    EventClusterer,
    extract_event_title_bigrams,
    extract_weapon_categories,
)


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
        Base.metadata.drop_all(engine)
        for col, original_type in modified_cols:
            col.type = original_type


@pytest.fixture
def db_session(in_memory_engine) -> Session:
    SessionLocal = sessionmaker(bind=in_memory_engine)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.rollback()
        session.close()


def _make_member(
    item_id: int,
    title: str,
    source_id: str,
    ts: datetime,
    *,
    region: str | None = "동해",
    incident_type: str = "missile",
    report_kind: str = "event",
    severity: str = "caution",
    verification_status: str = "single_source",
    source_name: str | None = None,
    map_exclusion_reason: str | None = None,
) -> ClusterMember:
    s_name = source_name or source_id
    art_item = {
        "source_id": source_id,
        "source_name": s_name,
        "title": title,
        "url": f"https://news.example.com/{item_id}",
        "published_at": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "severity": severity,
        "report_kind": report_kind,
    }
    return ClusterMember(
        item_id=item_id,
        title=title,
        summary="Summary text for incident",
        incident_type=incident_type,
        region=region,
        dateline_location=None,
        report_kind=report_kind,
        is_digest=False,
        timestamp=ts,
        first_observed_at=ts,
        last_observed_at=ts,
        source_ids={source_id},
        article_count=1,
        article_url=f"https://news.example.com/{item_id}",
        severity=severity,
        verification_status=verification_status,
        bigrams=extract_event_title_bigrams(title),
        weapons=extract_weapon_categories(title),
        map_exclusion_reason=map_exclusion_reason,
        articles=[art_item],
    )


def test_cross_source_clustering_same_event_within_3h():
    """1. Yonhap + BBC, Donghae missile, 1h diff -> 1 cluster, 2 articles, highest severity, multi_source_confirmed."""
    clusterer = EventClusterer(cross_source_window_hours=3)
    t0 = datetime(2026, 11, 8, 10, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(hours=1)

    m1 = _make_member(
        1,
        "북한, 동해상으로 미상 탄도미사일 발사",
        "kr-yonhap-nk-rss",
        t0,
        severity="caution",
        verification_status="single_source",
    )
    m2 = _make_member(
        2,
        "North Korea fires ballistic missile into East Sea: reports",
        "intl-bbc-asia-rss",
        t1,
        severity="high",
        verification_status="single_source",
    )

    clusters = clusterer.cluster_members([m1, m2])
    assert len(clusters) == 1
    cl = clusters[0]
    assert cl.article_count == 2
    assert cl.source_count == 2
    assert cl.severity == "high"  # High-water severity between caution and high
    assert cl.verification_status == "multi_source_confirmed"
    assert len(cl.articles) == 2
    # Verify chronological sorting: m1 (10:00) before m2 (11:00)
    assert cl.articles[0]["source_id"] == "kr-yonhap-nk-rss"
    assert cl.articles[1]["source_id"] == "intl-bbc-asia-rss"


def test_cross_source_clustering_official_source_upgrade():
    """2. Official source present -> official_confirmed verification status."""
    clusterer = EventClusterer(cross_source_window_hours=3)
    t0 = datetime(2026, 11, 8, 10, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(minutes=45)

    m1 = _make_member(
        1,
        "북한, 동해상으로 탄도미사일 발사",
        "kr-yonhap-nk-rss",
        t0,
        severity="caution",
        verification_status="single_source",
    )
    m2 = _make_member(
        2,
        "USINDOPACOM Statement on DPRK Missile Launch in East Sea",
        "us-indopacom-news-rss",
        t1,
        severity="high",
        verification_status="official_confirmed",
    )

    clusters = clusterer.cluster_members([m1, m2])
    assert len(clusters) == 1
    assert clusters[0].verification_status == "official_confirmed"
    assert clusters[0].source_count == 2


def test_cross_source_clustering_window_exceeded_separated():
    """3. Yonhap + BBC, Donghae missile, 4h diff (> 3h window) -> 2 separate clusters."""
    clusterer = EventClusterer(cross_source_window_hours=3)
    t0 = datetime(2026, 11, 8, 10, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(hours=4)  # 4h > 3h

    m1 = _make_member(1, "북한, 동해상으로 미상 탄도미사일 발사", "kr-yonhap-nk-rss", t0)
    m2 = _make_member(2, "North Korea launches ballistic missile into East Sea", "intl-bbc-asia-rss", t1)

    clusters = clusterer.cluster_members([m1, m2])
    assert len(clusters) == 2
    assert {c.source_count for c in clusters} == {1}


def test_cross_source_clustering_weapon_conflict_separated():
    """4. Donghae SRBM + Donghae ICBM, different sources, 1h diff -> separated (weapon conflict)."""
    clusterer = EventClusterer(cross_source_window_hours=3)
    t0 = datetime(2026, 11, 8, 10, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(hours=1)

    m1 = _make_member(1, "북한, 동해상으로 단거리탄도미사일(SRBM) 발사", "kr-yonhap-nk-rss", t0)
    m2 = _make_member(2, "North Korea test-fires ICBM into Sea of Japan", "intl-foxnews-world-rss", t1)

    clusters = clusterer.cluster_members([m1, m2])
    assert len(clusters) == 2
    assert "srbm" in clusters[0].weapons or "srbm" in clusters[1].weapons
    assert "icbm" in clusters[0].weapons or "icbm" in clusters[1].weapons


def test_cross_source_clustering_region_conflict_separated():
    """5. Donghae ballistic + West Sea cruise, same time -> separated (region conflict)."""
    clusterer = EventClusterer(cross_source_window_hours=3)
    t0 = datetime(2026, 11, 8, 10, 0, 0, tzinfo=timezone.utc)

    m1 = _make_member(1, "북한, 동해상으로 탄도미사일 발사", "kr-yonhap-nk-rss", t0, region="동해")
    m2 = _make_member(2, "북한, 서해상으로 순항미사일 발사", "intl-bbc-asia-rss", t0, region="서해")

    clusters = clusterer.cluster_members([m1, m2])
    assert len(clusters) == 2
    regions = {c.region for c in clusters}
    assert regions == {"동해", "서해"}


def test_cross_source_clustering_null_region_separated():
    """6. Two articles with region=None, different sources -> separated."""
    clusterer = EventClusterer(cross_source_window_hours=3)
    t0 = datetime(2026, 11, 8, 10, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(minutes=30)

    m1 = _make_member(1, "북한, 미상 발사체 발사", "kr-yonhap-nk-rss", t0, region=None)
    m2 = _make_member(2, "North Korea launches unidentified projectile", "intl-bbc-asia-rss", t1, region=None)

    clusters = clusterer.cluster_members([m1, m2])
    assert len(clusters) == 2


def test_cross_source_clustering_stale_article_not_merged():
    """7. 2022 stale article + 2026 fresh article, same region -> separated by age gate."""
    clusterer = EventClusterer(cross_source_window_hours=3)
    t_stale = datetime(2022, 5, 4, 10, 0, 0, tzinfo=timezone.utc)
    t_fresh = datetime(2026, 11, 8, 10, 0, 0, tzinfo=timezone.utc)

    m_stale = _make_member(
        1,
        "북한, 동해상으로 탄도미사일 발사",
        "kr-yonhap-nk-rss",
        t_stale,
        map_exclusion_reason="stale_article",
    )
    m_fresh = _make_member(
        2,
        "North Korea fires ballistic missile into East Sea",
        "intl-bbc-asia-rss",
        t_fresh,
        map_exclusion_reason=None,
    )

    clusters = clusterer.cluster_members([m_stale, m_fresh])
    assert len(clusters) == 2
    fresh_cl = [c for c in clusters if c.map_exclusion_reason is None][0]
    stale_cl = [c for c in clusters if c.map_exclusion_reason == "stale_article"][0]
    assert fresh_cl.article_count == 1
    assert stale_cl.article_count == 1


def test_map_repository_populates_articles_and_source_count(db_session: Session):
    """8. Repository query_clustered_map_incidents_and_unlocated populates articles array and source_count."""
    now_utc = utc_now()

    src1 = Source(
        id="kr-yonhap-nk-rss",
        name="연합뉴스 북한",
        url="https://yonhap.example.com/rss",
        source_type=SourceType.RSS,
        parser_type=ParserType.RSS_ATOM,
        is_official=False,
        is_enabled=True,
    )
    src2 = Source(
        id="intl-bbc-asia-rss",
        name="BBC Asia",
        url="https://bbc.example.com/rss",
        source_type=SourceType.RSS,
        parser_type=ParserType.RSS_ATOM,
        is_official=False,
        is_enabled=True,
    )
    db_session.add_all([src1, src2])
    db_session.commit()

    sr1 = SourceRecord(
        source_id="kr-yonhap-nk-rss",
        external_id="yh-101",
        dedupe_key="yh-101",
        title="북, 동해상으로 미상 탄도미사일 발사",
        url="https://yonhap.example.com/101",
        published_at=now_utc - timedelta(hours=2),
        observed_at=now_utc - timedelta(hours=2),
        event_time=now_utc - timedelta(hours=2),
        normalization_status=NormalizationStatus.NORMALIZED,
        processing_status=RecordProcessingStatus.PROCESSED,
    )
    sr2 = SourceRecord(
        source_id="intl-bbc-asia-rss",
        external_id="bbc-202",
        dedupe_key="bbc-202",
        title="North Korea launches ballistic missile into East Sea",
        url="https://bbc.example.com/202",
        published_at=now_utc - timedelta(hours=1),
        observed_at=now_utc - timedelta(hours=1),
        event_time=now_utc - timedelta(hours=1),
        normalization_status=NormalizationStatus.NORMALIZED,
        processing_status=RecordProcessingStatus.PROCESSED,
    )
    db_session.add_all([sr1, sr2])
    db_session.commit()

    inc1 = Incident(
        representative_title="북, 동해상으로 미상 탄도미사일 발사",
        summary="합참 발표",
        incident_type="missile",
        region="동해",
        severity=SeverityLevel.CAUTION,
        verification_status=VerificationStatus.SINGLE_SOURCE,
        status=IncidentStatus.ACTIVE,
        first_observed_at=sr1.observed_at,
        last_observed_at=sr1.observed_at,
        event_time=sr1.event_time,
        map_eligible=True,
    )
    inc2 = Incident(
        representative_title="North Korea launches ballistic missile into East Sea",
        summary="BBC report",
        incident_type="missile",
        region="동해",
        severity=SeverityLevel.HIGH,
        verification_status=VerificationStatus.SINGLE_SOURCE,
        status=IncidentStatus.ACTIVE,
        first_observed_at=sr2.observed_at,
        last_observed_at=sr2.observed_at,
        event_time=sr2.event_time,
        map_eligible=True,
    )
    db_session.add_all([inc1, inc2])
    db_session.commit()

    link1 = IncidentSource(incident_id=inc1.id, source_record_id=sr1.id, link_reason="initial_event")
    link2 = IncidentSource(incident_id=inc2.id, source_record_id=sr2.id, link_reason="cross_source")
    db_session.add_all([link1, link2])
    db_session.commit()

    located, unlocated = query_clustered_map_incidents_and_unlocated(
        db_session,
        since_utc=now_utc - timedelta(days=7),
        severities=[SeverityLevel.CAUTION, SeverityLevel.HIGH, SeverityLevel.CRITICAL],
        now=now_utc,
    )

    assert len(located) == 1
    rec = located[0]
    assert rec.region == "동해"
    assert rec.severity == "high"
    assert rec.source_count == 2
    assert rec.verification_status == "multi_source_confirmed"
    assert "articles" in rec
    assert len(rec.articles) == 2
    assert rec.articles[0]["source_id"] == "kr-yonhap-nk-rss"
    assert rec.articles[0]["source_name"] == "연합뉴스 북한"
    assert rec.articles[1]["source_id"] == "intl-bbc-asia-rss"
    assert rec.articles[1]["source_name"] == "BBC Asia"


def test_dashboard_template_renders_multi_source_elements():
    """9. Dashboard template includes popup-multi-source-badge and popup-articles-list."""
    from pathlib import Path
    template_path = Path(__file__).resolve().parent.parent / "src" / "war_alarm" / "web" / "templates" / "dashboard.html"
    assert template_path.exists()
    content = template_path.read_text(encoding="utf-8")
    assert "popup-multi-source-badge" in content
    assert "popup-articles-list" in content
    assert "복수 출처" in content

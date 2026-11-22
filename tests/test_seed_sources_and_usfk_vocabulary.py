"""Default OSINT source seeding and U.S. military / international vocabulary tests.

All tests run fully offline against in-memory SQLite (no external network, no live PostgreSQL).
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm import worker as worker_module
from war_alarm.collector.scheduler import CollectionScheduler
from war_alarm.collector.seed import DEFAULT_OSINT_SOURCES, seed_default_sources
from war_alarm.db.base import Base
from war_alarm.db.models import Source, SourceState
from war_alarm.db.session import session_scope
from war_alarm.domain.enums import ParserType, SeverityLevel, SourceType
from war_alarm.engine.rules import evaluate_record_severity, resolve_canonical_root
from war_alarm.pipeline.normalizer import RecordNormalizer

NOW = datetime(2026, 11, 6, 12, 0, tzinfo=timezone.utc)


@pytest.fixture()
def sqlite_session_factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    yield factory
    engine.dispose()


def _make_record(title: str, body: str | None = None, source_id: str = "us-osan-ab-news-rss") -> Any:
    return SimpleNamespace(
        id=1,
        source_id=source_id,
        title=title,
        body_or_summary=body,
        url="https://www.osan.af.mil/News/Article/1",
        normalized_url=None,
        published_at=NOW - timedelta(minutes=5),
        observed_at=NOW,
        event_time=None,
    )


# 1. Idempotent seeding of sources + source_state and immediate scheduler claimability
def test_seed_default_sources_idempotent_and_immediately_claimable(
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    assert len(DEFAULT_OSINT_SOURCES) == 30
    expected_ids = [spec["id"] for spec in DEFAULT_OSINT_SOURCES]
    assert len(set(expected_ids)) == 30

    with session_scope(sqlite_session_factory) as session:
        first = seed_default_sources(session)
    with session_scope(sqlite_session_factory) as session:
        second = seed_default_sources(session)

    assert first == expected_ids
    assert second == expected_ids

    with session_scope(sqlite_session_factory) as session:
        assert session.scalar(select(func.count()).select_from(Source)) == 30
        assert session.scalar(select(func.count()).select_from(SourceState)) == 30

        for spec in DEFAULT_OSINT_SOURCES:
            src = session.get(Source, spec["id"])
            assert src is not None
            assert src.source_type == SourceType.RSS
            assert src.parser_type == ParserType.RSS_ATOM
            assert src.is_enabled is spec["is_enabled"]
            assert src.url == spec["url"]
            assert src.poll_interval_seconds == spec["poll_interval_seconds"]
            assert src.is_official == spec["is_official"]
            assert src.default_region == spec["default_region"]
            assert session.get(SourceState, spec["id"]) is not None

        assert session.get(Source, "us-osan-ab-news-rss").default_region == "경기"  # type: ignore[union-attr]

        # T13 보정 3: 상류가 404/서비스 종료/WAF 차단으로 폐기된 피드는 행을 남기고 비활성 상태로 시드된다.
        retired_ids = {spec["id"] for spec in DEFAULT_OSINT_SOURCES if spec["is_enabled"] is False}
        assert retired_ids == {
            "us-osan-ab-news-rss",
            "kr-korea-policy-briefing-rss",
            "intl-wef-agenda-rss",
        }

    # Every seeded source is reachable through the Source ⋈ SourceState INNER JOIN claim path
    scheduler = CollectionScheduler(session_factory=sqlite_session_factory)
    claim_time = datetime.now(timezone.utc) + timedelta(seconds=1)
    claimed: set[str] = set()
    with session_scope(sqlite_session_factory) as session:
        first_claim = scheduler.claim_next_due_source(session, now=claim_time)
        assert first_claim is not None
        claimed.add(first_claim)
        while True:
            nxt = scheduler.claim_next_due_source(session, now=claim_time, exclude_source_ids=claimed)
            if nxt is None:
                break
            claimed.add(nxt)
    # 비활성 폐기 피드는 폴링 대상에서 제외된다
    assert claimed == set(expected_ids) - retired_ids


def test_reseed_disables_retired_source_but_never_re_enables_operator_disabled_source(
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    """T13 보정 3: 폐기 플래그는 단방향(활성 -> 비활성)으로만 적용된다."""
    with session_scope(sqlite_session_factory) as session:
        seed_default_sources(session)

    # 기존 배포본처럼 폐기된 피드가 아직 활성 상태로 남아 있는 상황을 재현
    with session_scope(sqlite_session_factory) as session:
        retired = session.get(Source, "kr-korea-policy-briefing-rss")
        assert retired is not None
        retired.is_enabled = True
        # 운영자가 직접 끈 활성 출처
        operator_off = session.get(Source, "kr-yonhap-nk-rss")
        assert operator_off is not None
        operator_off.is_enabled = False

    with session_scope(sqlite_session_factory) as session:
        seed_default_sources(session)

    with session_scope(sqlite_session_factory) as session:
        retired = session.get(Source, "kr-korea-policy-briefing-rss")
        assert retired is not None
        assert retired.is_enabled is False, "폐기 피드는 재시드에서 비활성화돼야 한다"
        # 행 자체는 삭제하지 않는다
        assert session.get(SourceState, "kr-korea-policy-briefing-rss") is not None

        operator_off = session.get(Source, "kr-yonhap-nk-rss")
        assert operator_off is not None
        assert operator_off.is_enabled is False, "운영자가 끈 출처를 재시드가 다시 켜면 안 된다"


def test_reseed_preserves_operator_disabled_flag_and_refreshes_config(
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    with session_scope(sqlite_session_factory) as session:
        seed_default_sources(session)
    with session_scope(sqlite_session_factory) as session:
        src = session.get(Source, "intl-bbc-asia-rss")
        assert src is not None
        src.is_enabled = False
        src.url = "https://stale.example/rss.xml"

    with session_scope(sqlite_session_factory) as session:
        seed_default_sources(session)
    with session_scope(sqlite_session_factory) as session:
        src = session.get(Source, "intl-bbc-asia-rss")
        assert src is not None
        assert src.is_enabled is False
        assert src.url == "https://feeds.bbci.co.uk/news/world/asia/rss.xml"


def test_worker_cli_seed_only_seeds_and_exits_without_running_worker(
    sqlite_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worker_module, "get_settings", lambda: SimpleNamespace())
    monkeypatch.setattr(worker_module, "create_db_engine", lambda _settings: None)
    monkeypatch.setattr(worker_module, "create_session_factory", lambda _engine: sqlite_session_factory)

    def _fail_worker(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("UnifiedPipelineWorker must not start with --seed-only")

    monkeypatch.setattr(worker_module, "UnifiedPipelineWorker", _fail_worker)

    assert worker_module.main(["--seed-only"]) == 0

    with session_scope(sqlite_session_factory) as session:
        assert session.scalar(select(func.count()).select_from(Source)) == 30
        assert session.scalar(select(func.count()).select_from(SourceState)) == 30


# 2. English USFK base articles: region mapping and real-world vs. exercise severity
def test_camp_humphreys_real_world_shelter_in_place_is_critical_in_gyeonggi() -> None:
    record = _make_record("Camp Humphreys shelter in place order issued — real-world")
    cand = RecordNormalizer().normalize(record, source=None, now=NOW)

    assert cand.primary_region == "캠프 험프리스"
    assert "캠프 험프리스" in cand.regions
    assert resolve_canonical_root(cand.primary_region) == "경기"
    assert cand.incident_type == "evacuation"
    assert "shelter in place" in cand.keywords

    severity, terms, _reason = evaluate_record_severity(cand.content_text, base_incident_type=cand.incident_type)
    assert severity == SeverityLevel.CRITICAL
    assert "shelter in place" in terms


def test_osan_courageous_channel_neo_exercise_is_caution_in_gyeonggi() -> None:
    record = _make_record("Osan Air Base Courageous Channel noncombatant evacuation exercise")
    cand = RecordNormalizer().normalize(record, source=None, now=NOW)

    assert cand.primary_region == "오산 공군기지"
    assert resolve_canonical_root(cand.primary_region) == "경기"
    assert cand.incident_type == "evacuation"
    assert "noncombatant evacuation" in cand.keywords

    severity, terms, _reason = evaluate_record_severity(cand.content_text, base_incident_type=cand.incident_type)
    assert severity == SeverityLevel.CAUTION
    assert "noncombatant evacuation" in terms


@pytest.mark.parametrize(
    ("text", "expected_region", "expected_root"),
    [
        ("KUNSAN AIR BASE wing conducts readiness check", "군산 공군기지", "전북"),
        ("Camp Walker gate closure announced", "대구", "대구"),
        ("Camp Carroll logistics update in Waegwan", "캠프 캐롤", "경북"),
        ("Fleet Activities Chinhae port visit", "경남", "경남"),
        ("Pier 8 cargo operations resume", "부산", "부산"),
        ("Yongsan garrison relocation complete", "서울", "서울"),
        ("Baengnyeong island residents briefed", "백령도", "인천"),
        ("Cheorwon county farmers return", "철원", "강원"),
        ("Joint Security Area tours suspended", "판문점", "경기"),
    ],
)
def test_english_usfk_installation_region_mapping(text: str, expected_region: str, expected_root: str) -> None:
    primary, regions = RecordNormalizer._extract_regions(text)
    assert primary == expected_region
    assert expected_region in regions
    assert resolve_canonical_root(primary) == expected_root


def test_korean_frontier_region_priority_preserved_and_latin_word_boundaries() -> None:
    primary, regions = RecordNormalizer._extract_regions("파주 일대 및 Camp Humphreys 경계 태세 상향")
    assert primary == "파주"
    assert "캠프 험프리스" in regions
    assert resolve_canonical_root("캠프 험프리스") == "경기"

    # 'osan' embedded inside an unrelated word must not trigger a Gyeonggi match
    primary2, regions2 = RecordNormalizer._extract_regions("Mimosan festival announced")
    assert primary2 is None
    assert regions2 == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("North Korea fires ICBM toward East Sea", SeverityLevel.CRITICAL),
        ("USFK raises FPCON DELTA at all installations", SeverityLevel.CRITICAL),
        ("USFK raises FPCON CHARLIE after drone incursion", SeverityLevel.HIGH),
        ("Military provocation reported near border", SeverityLevel.HIGH),
        ("USFK installs move to FPCON BRAVO", SeverityLevel.CAUTION),
        ("Curfew imposed for service members", SeverityLevel.CAUTION),
        ("Ulchi Freedom Shield ballistic missile defense scenario", SeverityLevel.CAUTION),
        ("Freedom Shield cruise missile intercept scenario — real world launch", SeverityLevel.CRITICAL),
        ("Noncombatant evacuation underway, this is not a drill", SeverityLevel.CRITICAL),
    ],
)
def test_english_military_crisis_vocabulary_severity(text: str, expected: SeverityLevel) -> None:
    severity, _terms, _reason = evaluate_record_severity(text)
    assert severity == expected

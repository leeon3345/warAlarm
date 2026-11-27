"""Offline unit and ASGI integration tests for Korean Peninsula Crisis Map & 7-Day Geo-Intelligence (T13).

Verifies:
1. `KOREA_THEATER_COORDINATES` (30+ tactical/frontier/USFK/metropolitan locations) & `resolve_coordinates`.
2. Fallback coordinate inheritance + deterministic ±0.005° micro-jitter for unmapped localities.
3. `IncidentRepository.list_active_map_incidents` 7-day TTL, severity (CRITICAL/HIGH/CAUTION), and status filtering.
4. `GET /api/v1/map/incidents` response schema (`GeoIncidentFeature`), sub-50ms latency, and query validation.
5. Situation Room dashboard (`GET /`) Leaflet dark-map container (`#situation-map`), pulse CSS, and popup card template.
"""

from __future__ import annotations

from datetime import timedelta
import os
import time

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm.api.app import create_app
from war_alarm.api.routes import GeoIncidentFeature, MapIncidentsResponse
from war_alarm.config import Settings
from war_alarm.db.base import Base
from war_alarm.db.models import Incident, IncidentSource, Source, SourceRecord
from war_alarm.domain.coordinates import (
    DEFAULT_KOREA_COORDINATES,
    KOREA_THEATER_COORDINATES,
    MAX_JITTER_DEG,
    compute_coordinate_jitter,
    resolve_coordinates,
)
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
from war_alarm.pipeline.normalizer import SUMMARY_MAX_CHARS
from war_alarm.repositories import IncidentRepository, list_active_map_incidents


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
    return sessionmaker(
        bind=in_memory_engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )


@pytest.fixture
def test_app(in_memory_engine, session_factory):
    test_settings = Settings(
        environment="testing",
        database_url="sqlite:///main.db",
        test_database_url="sqlite:///test_war_alarm.db",
    )
    app = create_app(test_settings)
    app.state.engine = in_memory_engine
    app.state.session_factory = session_factory
    return app


@pytest.fixture
async def client(test_app):
    async with test_app.router.lifespan_context(test_app):
        transport = ASGITransport(app=test_app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            yield ac


# ---------------------------------------------------------------------------
# 1. Coordinate Registry & Deterministic Geo-Resolver Tests
# ---------------------------------------------------------------------------
def test_korea_theater_coordinates_has_at_least_30_strategic_locations() -> None:
    """KOREA_THEATER_COORDINATES must define >= 30 strategic Korean Peninsula locations within valid WGS84 bounds."""
    assert len(KOREA_THEATER_COORDINATES) >= 30

    required_locations = (
        # Seohae 5 islands & NLL
        "백령도", "대청도", "소청도", "연평도", "우도",
        # DMZ / MDL frontier localities & Ganghwa island
        "강화도", "김포", "파주", "판문점", "연천", "철원", "화천", "양구", "인제", "강원 고성", "경남 고성",
        # Major USFK installations & separated municipal cities
        "평택", "캠프 험프리스", "오산", "오산 공군기지", "군산", "군산 공군기지", "동두천", "캠프 케이시", "왜관", "캠프 캐롤",
        # Islands & seas
        "울릉도", "독도", "동해", "서해", "남해",
        # Metropolitan / provincial hubs
        "서울", "인천", "경기", "강원", "대전", "대구", "부산", "광주", "제주",
    )
    for loc in required_locations:
        assert loc in KOREA_THEATER_COORDINATES, f"Missing strategic location {loc!r}"
        lat, lon = KOREA_THEATER_COORDINATES[loc]
        assert 33.0 <= lat <= 39.0, f"Latitude out of Korean Peninsula bounds for {loc}: {lat}"
        assert 124.0 <= lon <= 132.0, f"Longitude out of Korean Peninsula bounds for {loc}: {lon}"


def test_resolve_coordinates_exact_and_alias_matches() -> None:
    """Direct keys and aliases ('강화군' -> '강화도', '파주시' -> '파주') must resolve to exact coordinates."""
    assert resolve_coordinates("강화") is None  # A-4: standalone '강화' removed from gazetteer/aliases
    assert resolve_coordinates("강화도") == (37.7464, 126.4879)
    assert resolve_coordinates("강화군") == (37.7464, 126.4879)
    assert resolve_coordinates("교동도") == (37.7464, 126.4879)
    assert resolve_coordinates("백령도") == (37.9692, 124.6304)
    assert resolve_coordinates("연평도") == (37.6653, 125.6968)
    assert resolve_coordinates("파주") == (37.7599, 126.7799)
    assert resolve_coordinates("파주시") == (37.7599, 126.7799)
    assert resolve_coordinates("평택") == (36.9921, 127.1129)
    assert resolve_coordinates("캠프 험프리스") == (36.9602, 127.0306)
    assert resolve_coordinates("오산") == (37.1498, 127.0772)
    assert resolve_coordinates("오산 공군기지") == (37.0906, 127.0304)


def test_resolve_coordinates_refines_broad_province_with_text_hint() -> None:
    """When region is broad ('경기'), text_hint mentioning Osan Air Base or Camp Humphreys refines coordinates."""
    lat, lon = resolve_coordinates(
        "경기",
        text_hint="USFK Statement on readiness exercise at Osan Air Base",
    )
    assert (lat, lon) == KOREA_THEATER_COORDINATES["오산 공군기지"]

    lat_pt, lon_pt = resolve_coordinates(
        "경기",
        text_hint="Eighth Army command update from Camp Humphreys in Pyeongtaek",
    )
    assert (lat_pt, lon_pt) == KOREA_THEATER_COORDINATES["캠프 험프리스"]


def test_resolve_coordinates_unmapped_subregion_inherits_parent_with_micro_jitter() -> None:
    """Unmapped counties/townships inherit upper metropolitan coordinates with deterministic ±0.005° jitter."""
    parent_gyeonggi = KOREA_THEATER_COORDINATES["경기"]
    lat_pocheon, lon_pocheon = resolve_coordinates("포천시")

    assert (lat_pocheon, lon_pocheon) != parent_gyeonggi
    assert abs(lat_pocheon - parent_gyeonggi[0]) <= MAX_JITTER_DEG
    assert abs(lon_pocheon - parent_gyeonggi[1]) <= MAX_JITTER_DEG

    # Deterministic across repeated calls
    assert resolve_coordinates("포천시") == (lat_pocheon, lon_pocheon)

    # Gangwon sub-locality fallback ("강원도 홍천군" -> "강원" + jitter)
    parent_gangwon = KOREA_THEATER_COORDINATES["강원"]
    lat_hc, lon_hc = resolve_coordinates("강원도 홍천군")
    assert (lat_hc, lon_hc) != parent_gangwon
    assert abs(lat_hc - parent_gangwon[0]) <= MAX_JITTER_DEG
    assert abs(lon_hc - parent_gangwon[1]) <= MAX_JITTER_DEG

    # A-1: Unassigned / None returns None by default (fallback_to_default=False)
    assert resolve_coordinates(None) is None
    # Explicit fallback_to_default=True -> DEFAULT_KOREA_COORDINATES + jitter
    lat_none, lon_none = resolve_coordinates(None, fallback_to_default=True)
    assert abs(lat_none - DEFAULT_KOREA_COORDINATES[0]) <= MAX_JITTER_DEG
    assert abs(lon_none - DEFAULT_KOREA_COORDINATES[1]) <= MAX_JITTER_DEG

    dlat, dlon = compute_coordinate_jitter("test-seed-key")
    assert 0.0 < abs(dlat) <= MAX_JITTER_DEG
    assert 0.0 < abs(dlon) <= MAX_JITTER_DEG


# ---------------------------------------------------------------------------
# 2. Repository 7-Day TTL, Severity, and Status Filtering Tests
# ---------------------------------------------------------------------------
def test_repository_list_active_map_incidents_7day_ttl_and_severity_filters(
    session_factory: sessionmaker[Session],
) -> None:
    """IncidentRepository.list_active_map_incidents must enforce 7-day TTL, exclude INFO, and exclude RESOLVED."""
    now = utc_now()
    long_summary = (
        "해병대 2사단은 강화도 해안가 일대에서 목함지뢰 추정 미상 폭발물이 발견됨에 따라 "
        "민간인 출입을 즉시 통제하고 폭발물처리반(EOD)을 긴급 투입하여 정밀 수색 작전을 진행하고 있다. "
    ) * 4

    with session_factory() as session:
        src = Source(
            id="kr-mnd-rss",
            name="국방부 브리핑",
            url="https://www.korea.kr/rss/dept_mnd.xml",
            source_type=SourceType.OFFICIAL_FEED,
            parser_type=ParserType.OFFICIAL,
            poll_interval_seconds=180,
            is_enabled=True,
            is_official=True,
            created_at=now,
        )
        session.add(src)

        rec_ganghwa = SourceRecord(
            source_id="kr-mnd-rss",
            external_id="MND-2026-001",
            url="https://www.korea.kr/briefing/ganghwa-mine-alert",
            title="강화도 해안 미상 지뢰 발견에 따른 민간 통제",
            body_or_summary=long_summary,
            published_at=now - timedelta(hours=3),
            observed_at=now - timedelta(hours=3),
            dedupe_key="dedupe-ganghwa-001",
            normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED,
        )
        session.add(rec_ganghwa)
        session.flush()

        # 1. Valid CRITICAL incident observed 2 hours ago in 강화도
        inc_critical = Incident(
            representative_title="강화도 미상 폭발물 발견 수색",
            summary=long_summary,
            incident_type="border_clash",
            region="강화도",
            severity=SeverityLevel.CRITICAL,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now - timedelta(hours=3),
            last_observed_at=now - timedelta(hours=2),
            event_time=now - timedelta(hours=2),
            created_at=now - timedelta(hours=3),
            updated_at=now - timedelta(hours=2),
        )
        # 2. Valid CAUTION incident observed 5 days ago in 백령도
        inc_caution = Incident(
            representative_title="백령도 인근 해상 경계 강화 및 대피 안내",
            summary="백령도 해안 일대 야간 이동 제한 및 경계 강화 조치가 발령되었습니다.",
            incident_type="evacuation",
            region="백령도",
            severity=SeverityLevel.CAUTION,
            verification_status=VerificationStatus.MULTI_SOURCE_CONFIRMED,
            status=IncidentStatus.UPDATED,
            first_observed_at=now - timedelta(days=5, hours=2),
            last_observed_at=now - timedelta(days=5),
            event_time=now - timedelta(days=5),
            created_at=now - timedelta(days=5),
            updated_at=now - timedelta(days=5),
        )
        # 3. Expired HIGH incident observed 8 days ago (must be excluded by 7-day TTL)
        inc_expired = Incident(
            representative_title="8일 전 철원 사격장 포성 관측",
            summary="보관 주기 7일이 경과한 과거 사건입니다.",
            incident_type="missile",
            region="철원",
            severity=SeverityLevel.HIGH,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now - timedelta(days=8, hours=1),
            last_observed_at=now - timedelta(days=8),
            event_time=now - timedelta(days=8),
            created_at=now - timedelta(days=8),
            updated_at=now - timedelta(days=8),
        )
        # 4. Recent INFO incident (must be excluded because INFO is not alert-grade)
        inc_info = Incident(
            representative_title="일반 국방 홍보 행사 안내",
            summary="단순 정보성 기사입니다.",
            incident_type="general_alert",
            region="서울",
            severity=SeverityLevel.INFO,
            verification_status=VerificationStatus.SINGLE_SOURCE,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now - timedelta(hours=1),
            last_observed_at=now - timedelta(hours=1),
            event_time=now - timedelta(hours=1),
            created_at=now - timedelta(hours=1),
            updated_at=now - timedelta(hours=1),
        )
        # 5. Recent RESOLVED incident (must be excluded because status == resolved)
        inc_resolved = Incident(
            representative_title="파주 경계경보 상황 종료",
            summary="이미 종결된 사건입니다.",
            incident_type="air_raid",
            region="파주",
            severity=SeverityLevel.HIGH,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            status=IncidentStatus.RESOLVED,
            first_observed_at=now - timedelta(hours=6),
            last_observed_at=now - timedelta(hours=4),
            event_time=now - timedelta(hours=4),
            created_at=now - timedelta(hours=6),
            updated_at=now - timedelta(hours=4),
        )
        # 6. A-1: Unresolved HIGH incident (region=None, no place name in title/summary)
        # Must NOT appear on the map, but MUST appear in the incident list.
        inc_unresolved = Incident(
            representative_title='북, 한미 연습 비난하며 "핵전쟁 억제력 강화" 담화',
            summary="북한 외무성 대변인은 담화를 통해 국방력과 핵전쟁 억제력을 강화하겠다고 주장했다.",
            incident_type="general_alert",
            region=None,
            severity=SeverityLevel.HIGH,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now - timedelta(hours=1),
            last_observed_at=now - timedelta(hours=1),
            event_time=now - timedelta(hours=1),
            created_at=now - timedelta(hours=1),
            updated_at=now - timedelta(hours=1),
        )
        # 7. B-3: Military talks at Panmunjom (has valid region '판문점' & CAUTION severity, but military_talks -> map_eligible=False)
        inc_talks = Incident(
            representative_title="남북 장성급 군사회담 판문점서 개최",
            summary="판문점 공동경비구역에서 남북 장성급 군사회담이 열렸다.",
            incident_type="military_talks",
            region="판문점",
            severity=SeverityLevel.CAUTION,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now - timedelta(hours=1),
            last_observed_at=now - timedelta(hours=1),
            event_time=now - timedelta(hours=1),
            created_at=now - timedelta(hours=1),
            updated_at=now - timedelta(hours=1),
        )

        session.add_all([inc_critical, inc_caution, inc_expired, inc_info, inc_resolved, inc_unresolved, inc_talks])
        session.flush()
        assert inc_talks.map_eligible is False
        assert inc_talks.map_exclusion_reason == "non_security_type"

        link = IncidentSource(
            incident_id=inc_critical.id,
            source_record_id=rec_ganghwa.id,
            link_reason="initial_official_report",
            linked_at=now - timedelta(hours=3),
        )
        session.add(link)
        session.commit()

        # Verify via IncidentRepository instance method
        repo = IncidentRepository(session)
        since_7d = now - timedelta(days=7)
        results = repo.list_active_map_incidents(
            since_utc=since_7d,
            severities=["CRITICAL", "HIGH", "CAUTION"],
            now=now,
        )

        assert len(results) == 2
        returned_titles = [r["title"] for r in results]
        assert returned_titles == [
            "강화도 미상 폭발물 발견 수색",
            "백령도 인근 해상 경계 강화 및 대피 안내",
        ]

        # A-1: Verify unresolved incident IS present in the paginated incident list
        from war_alarm.db.repositories import list_incidents_paginated

        list_items, _next_cursor, _has_more = list_incidents_paginated(session, limit=20)
        list_titles = [inc["representative_title"] for inc in list_items]
        assert '북, 한미 연습 비난하며 "핵전쟁 억제력 강화" 담화' in list_titles

        # Check first item (강화도 CRITICAL)
        first = results[0]
        assert first.incident_id == inc_critical.id
        assert first["severity"] == "critical"
        assert first["severity_label"] == "CRITICAL"
        assert first["verification_status"] == "official_confirmed"
        assert first["verification_label"] == "공식확인"
        assert first["region"] == "강화도"
        assert (first["latitude"], first["longitude"]) == KOREA_THEATER_COORDINATES["강화도"]
        assert len(first["summary"]) <= SUMMARY_MAX_CHARS
        assert first["summary"].endswith("...")
        assert first["article_count"] == 1
        assert first["article_url"] == "https://www.korea.kr/briefing/ganghwa-mine-alert"

        # Class-method invocation pattern also works identically
        cls_results = IncidentRepository.list_active_map_incidents(session, since_utc=since_7d, now=now)
        assert len(cls_results) == 2
        assert list_active_map_incidents(session, since_utc=since_7d, now=now) == results


# ---------------------------------------------------------------------------
# 3. API Endpoint (`GET /api/v1/map/incidents`) & Dashboard SSR Tests
# ---------------------------------------------------------------------------
def _seed_dvids_map_incident(session_factory: sessionmaker[Session]) -> None:
    """Seed one official USFK/DVIDS incident (Osan Air Base sector) shared by the map API tests."""
    now = utc_now()
    with session_factory() as session:
        src = Source(
            id="us-dvidshub-rss",
            name="USFK DVIDS",
            url="https://www.dvidshub.net/rss/unit/550",
            source_type=SourceType.OFFICIAL_FEED,
            parser_type=ParserType.RSS_ATOM,
            poll_interval_seconds=180,
            is_enabled=True,
            is_official=True,
            created_at=now,
        )
        session.add(src)

        rec = SourceRecord(
            source_id="us-dvidshub-rss",
            external_id="DVIDS-550826",
            url="https://www.dvidshub.net/news/550826/usfk-statement",
            title="USFK Statement on DPRK Missile Launch",
            body_or_summary="We are aware of the DPRK's ballistic missile launch and its pursuit of long-range missile capabilities.",
            published_at=now - timedelta(hours=1),
            observed_at=now - timedelta(hours=1),
            dedupe_key="dedupe-dvids-550826",
            normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED,
        )
        session.add(rec)
        session.flush()

        inc = Incident(
            representative_title="USFK Statement on DPRK Missile Launch",
            summary="We are aware of the DPRK's ballistic missile launch at Osan Air Base sector...",
            incident_type="missile",
            region="경기",
            severity=SeverityLevel.CRITICAL,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now - timedelta(hours=1),
            last_observed_at=now - timedelta(hours=1),
            event_time=now - timedelta(hours=1),
            created_at=now - timedelta(hours=1),
            updated_at=now - timedelta(hours=1),
        )
        session.add(inc)
        session.flush()

        session.add(
            IncidentSource(
                incident_id=inc.id,
                source_record_id=rec.id,
                link_reason="official_statement",
                linked_at=now - timedelta(hours=1),
            )
        )
        session.commit()


@pytest.mark.anyio
async def test_get_map_incidents_api_schema(
    client: AsyncClient,
    session_factory: sessionmaker[Session],
) -> None:
    """GET /api/v1/map/incidents must return the GeoIncidentFeature schema.

    Deliberately has no wall-clock assertion: a latency bound is meaningless on shared CI / SQLite and made
    this test flaky on slow machines (see ``test_get_map_incidents_api_latency_p95`` for the opt-in check).
    """
    _seed_dvids_map_incident(session_factory)

    resp = await client.get("/api/v1/map/incidents")
    assert resp.status_code == 200

    payload = MapIncidentsResponse.model_validate(resp.json())
    assert payload.status == "success"
    assert payload.count == 1
    assert payload.retention_days == 7
    assert len(payload.incidents) == 1

    feature: GeoIncidentFeature = payload.incidents[0]
    assert feature.title == "USFK Statement on DPRK Missile Launch"
    assert feature.severity == "critical"
    assert feature.severity_label == "CRITICAL"
    assert feature.verification_status == "official_confirmed"
    assert feature.verification_label == "공식확인"
    assert feature.region == "경기"
    assert (feature.latitude, feature.longitude) == KOREA_THEATER_COORDINATES["오산 공군기지"]
    assert feature.article_count == 1
    assert feature.article_url == "https://www.dvidshub.net/news/550826/usfk-statement"
    assert feature.first_observed_at.endswith("Z")
    assert feature.last_observed_at.endswith("Z")
    assert len(feature.articles) == 1
    assert feature.articles[0].source_id == "us-dvidshub-rss"

    # Invalid severity query param returns 400 Bad Request
    bad_resp = await client.get("/api/v1/map/incidents?severity=not_a_severity")
    assert bad_resp.status_code == 400
    assert bad_resp.json()["code"] == "INVALID_ENUM_VALUE"


@pytest.mark.anyio
async def test_get_map_incidents_api_latency_p95(
    client: AsyncClient,
    session_factory: sessionmaker[Session],
) -> None:
    """Opt-in latency check: p95 of 20 warm requests must stay under 50 ms.

    Runs only with ``WAR_ALARM_LATENCY_ASSERT=1`` (dedicated, quiet machine). A single cold request is not a
    meaningful sample, so one warm-up call is discarded and the 95th percentile of the rest is asserted.
    Without the flag the measurement still executes (smoke) but nothing is asserted on the timings.
    """
    _seed_dvids_map_incident(session_factory)
    warmup = await client.get("/api/v1/map/incidents")
    assert warmup.status_code == 200

    samples_ms: list[float] = []
    for _ in range(20):
        t0 = time.perf_counter()
        resp = await client.get("/api/v1/map/incidents")
        samples_ms.append((time.perf_counter() - t0) * 1000.0)
        assert resp.status_code == 200

    p95_ms = sorted(samples_ms)[int(len(samples_ms) * 0.95) - 1]
    if os.environ.get("WAR_ALARM_LATENCY_ASSERT") == "1":
        assert p95_ms < 50.0, f"Expected p95 <50ms, got {p95_ms:.2f}ms (samples={samples_ms})"


@pytest.mark.anyio
async def test_dashboard_renders_leaflet_dark_map_and_popup_template(client: AsyncClient) -> None:
    """GET / must include #situation-map, Leaflet 1.9.4, dark tiles, precision legend, and popup card classes."""
    resp = await client.get("/")
    assert resp.status_code == 200
    html = resp.text

    assert 'id="situation-map"' in html
    assert "/static/vendor/leaflet/1.9.4/leaflet.css?v=" in html
    assert "/static/vendor/leaflet/1.9.4/leaflet.js?v=" in html
    assert "L.tileLayer(" in html
    assert "/api/v1/map/incidents" in html
    assert "pulse-red" in html
    assert "map-popup-card" in html
    assert "popup-multi-source-badge" in html
    assert "popup-articles-list" in html
    assert "원문 기사 바로보기 →" in html


@pytest.mark.anyio
async def test_dashboard_map_distinguishes_coordinate_precisions_and_review_state(client: AsyncClient) -> None:
    """Dashboard map legend, markers, and popups must distinguish exact/representative/area precisions
    and keep needs_review as an independent review status without fabricating polygons.
    """
    resp = await client.get("/")
    assert resp.status_code == 200
    html = resp.text

    # 1. Precision legend and 3 distinct coordinate precision explanations
    assert "map-precision-legend" in html
    assert "특정 시설·지점 좌표" in html
    assert "행정구역 중심이나 해역 대표점" in html
    assert "선·구역 등 영역을 나타내는 임시 대표 좌표" in html

    # 2. Marker CSS classes & non-pin area styling + independent needs_review class
    assert "crisis-marker-precision-exact" in html
    assert "crisis-marker-precision-representative" in html
    assert "crisis-marker-precision-area" in html
    assert "crisis-marker-unverified" in html
    assert "crisis-marker-critical" in html
    assert "crisis-marker-high" in html
    assert "crisis-marker-caution" in html

    # 3. Popup precision badges, coord_source, area notice, and independent review badge
    assert "popup-precision-badge" in html
    assert "precision-exact" in html
    assert "precision-representative" in html
    assert "precision-area" in html
    assert "popup-coord-review-badge" in html
    assert "popup-coord-box" in html
    assert "popup-area-notice" in html
    assert "좌표 정밀도:" in html
    assert "좌표 출처:" in html
    assert "검토 상태:" in html
    assert "좌표 미검증" in html
    assert "검토 필요 플래그 없음" in html
    assert "가제티어 기준 (official_gazetteer)" in html
    assert "검증 완료" not in html
    assert "공인 가제티어" not in html

    # 4. Guardrail: no fabricated polygon/circle/GeoJSON layers in dashboard map script
    assert "L.polygon(" not in html
    assert "L.geoJSON(" not in html
    assert "L.circle(" not in html


@pytest.mark.anyio
async def test_dashboard_renders_risk_board_and_unlocated_events_panel(client: AsyncClient) -> None:
    """Dashboard must render the risk indicator board (domains & location percentages) and Task S-01 unlocated_events panel."""
    resp = await client.get("/")
    assert resp.status_code == 200
    html = resp.text

    assert 'id="risk-indicator-board"' in html
    assert 'id="risk-domain-breakdown"' in html
    assert 'id="risk-region-breakdown"' in html
    assert "전쟁·군사 위협" in html
    assert "사이버·해킹·전자전" in html
    assert "금융·제재·경제안보" in html

    # Task S-01: unlocated_events panel, sample scope label, and http/https-only URL sanitization
    assert "최근 활성·갱신 사건 최대 30건 표본 기준" in html
    assert 'id="unlocated-events-panel"' in html
    assert 'id="unlocated-events-counter"' in html
    assert 'id="unlocated-events-list"' in html
    assert "payload.unlocated_events" in html
    assert "renderUnlocatedEvents" in html
    assert "classifyRiskDomainJs" in html
    assert "function sanitizeHttpUrl(" in html
    assert 'parsed.protocol === "http:" || parsed.protocol === "https:"' in html
    assert "sanitizeHttpUrl(ev.article_url)" in html
    assert "sanitizeHttpUrl(inc.article_url)" in html
    assert "sanitizeHttpUrl(art.url)" in html

    # Task S-02: filter bar, cursor pagination, map focus, and single RISK_DOMAIN_RULES source
    assert "const RISK_DOMAIN_RULES =" in html
    assert 'id="incident-filter-bar"' in html
    assert 'id="incident-load-more-btn"' in html
    assert "focusIncidentOnMap" in html
    assert "fetchIncidentsPage" in html


def test_homonym_false_positives_strengthening_not_mapped_to_ganghwa() -> None:
    """Articles with verb '강화' (强化, nuclear deterrence strengthening) must not match Ganghwa island."""
    from war_alarm.pipeline.normalizer import RecordNormalizer

    text = '北, 한미 "아이언메이스" 연습 비난하며 "핵전쟁 억제력 강화"'
    primary, regions = RecordNormalizer._extract_regions(text)
    assert primary is None
    assert "강화" not in regions
    assert "강화도" not in regions

    # But genuine Ganghwa island reporting must still match
    text_genuine = "인천 강화도 해안가에서 유실 지뢰 추정 물체가 발견되어 출입 통제"
    primary_g, regions_g = RecordNormalizer._extract_regions(text_genuine)
    assert primary_g == "강화도"
    assert "강화도" in regions_g


def test_east_sea_maritime_theater_distinguished_from_donghae_city() -> None:
    """East Sea missile launches must resolve to the maritime theater (ocean), not Donghae City Hall on land."""
    from war_alarm.pipeline.normalizer import RecordNormalizer

    # 1. Maritime missile launch
    text_sea = "북한이 5일 동해상으로 탄도미사일을 발사했다고 합동참모본부가 밝혔다."
    primary_sea, _ = RecordNormalizer._extract_regions(text_sea)
    assert primary_sea == "동해"
    lat_sea, lon_sea = resolve_coordinates(primary_sea, text_hint=text_sea)
    # Must be in the open sea (lat >= 38.0, lon >= 129.5), distinct from city hall (37.5247, 129.1143)
    assert (lat_sea, lon_sea) == (38.2, 130.0)

    # 2. Administrative Donghae City reporting
    text_city = "강원도 동해시 묵호항 인근에서 발생한 선박 화재 진압"
    primary_city, _ = RecordNormalizer._extract_regions(text_city)
    assert primary_city == "동해시"
    lat_city, lon_city = resolve_coordinates(primary_city, text_hint=text_city)
    assert (lat_city, lon_city) == (37.5247, 129.1143)


def test_recalculate_map_eligibility_updates_existing_incidents(
    session_factory: sessionmaker[Session],
) -> None:
    """B-3: recalculate_map_eligibility re-evaluates legacy incidents and persists map_eligible/map_exclusion_reason."""
    from war_alarm.db.repositories import recalculate_map_eligibility

    now = utc_now()
    with session_factory() as session:
        # Simulate legacy incident where weather article had map_eligible=True and wrong incident_type
        inc_weather = Incident(
            representative_title="[북한날씨] 평양 아침 최저 -2도…서해 등 해상경보",
            summary="(서울=연합뉴스) 기상청 예보",
            incident_type="missile",
            region="서울",
            map_eligible=True,
            map_exclusion_reason=None,
            severity=SeverityLevel.CAUTION,
            verification_status=VerificationStatus.SINGLE_SOURCE,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now,
            last_observed_at=now,
            created_at=now,
            updated_at=now,
        )
        # Simulate legacy incident for Sunan missile launch
        inc_sunan = Incident(
            representative_title="북한, 평양 순안 일대에서 탄도미사일 발사",
            summary="(서울=연합뉴스) 합참은 북한이 평양 순안 일대에서 탄도미사일을 발사했다고 밝혔다.",
            incident_type="general_alert",
            region=None,
            map_eligible=False,
            map_exclusion_reason="no_location",
            severity=SeverityLevel.CRITICAL,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now,
            last_observed_at=now,
            created_at=now,
            updated_at=now,
        )
        session.add_all([inc_weather, inc_sunan])
        session.commit()

        stats = recalculate_map_eligibility(session)
        session.commit()

        assert stats == {"total": 2, "map_eligible": 1, "map_excluded": 1}
        assert inc_weather.incident_type == "general_alert"
        assert inc_weather.region == "평양"
        assert inc_weather.map_eligible is False
        assert inc_weather.map_exclusion_reason == "non_security_type"

        assert inc_sunan.incident_type == "missile"
        assert inc_sunan.region == "순안"
        assert inc_sunan.map_eligible is True
        assert inc_sunan.map_exclusion_reason is None


@pytest.mark.anyio
async def test_map_incidents_api_clusters_followups_and_returns_unlocated_events(
    client: AsyncClient,
    session_factory: sessionmaker[Session],
) -> None:
    """B'-3 & B'-6: GET /api/v1/map/incidents clusters follow-up incidents (1 marker per cluster)
    and returns unlocated security event clusters in `unlocated_events`.
    """
    now = utc_now()
    with session_factory() as session:
        src = Source(
            id="kr-yonhap-nk-rss",
            name="연합뉴스 북한",
            url="https://www.yna.co.kr/rss/northkorea.xml",
            source_type=SourceType.OFFICIAL_FEED,
            parser_type=ParserType.RSS_ATOM,
            poll_interval_seconds=300,
            is_enabled=True,
            is_official=False,
            created_at=now,
        )
        session.add(src)
        session.flush()

        # 1. The 6 cluster-munition articles from the Yonhap-83 fixture.
        #    Measured ground truth (B''-2): these are TWO different events, not one.
        #      - 11/1 tactical BALLISTIC missile cluster warhead ("13ha"): #79, #77, #73, #66
        #      - 11/3 CRUISE missile cluster warhead / vertical strike ("5~6ha"): #58, #53
        #    Real titles and real pubDate offsets (from #79) are used so the API-level
        #    expectation matches the measured pipeline behaviour.
        munition_base = now - timedelta(hours=80)
        cluster_titles = [
            (79, timedelta(0), '北, 전술탄도미사일 집속탄두 위력시험…"13ha 초토화"'),
            (77, timedelta(hours=2, minutes=20, seconds=55), '北, 전술탄도미사일 집속탄두 위력시험…"13㏊ 초토화"(종합)'),
            (73, timedelta(hours=14, minutes=1, seconds=15), "'축구장 18개 면적' 초토화…北, 집속탄두 위력 과시(종합2보)"),
            (66, timedelta(hours=29, minutes=36, seconds=19), "[영상] 北, 이번엔 '강철비' 집속탄두 시험…대남 위협 강화"),
            (58, timedelta(hours=48, minutes=21, seconds=40), '北, 순항미사일 집속탄두 위력·수직타격 시험…"5∼6㏊ 초토화"'),
            (53, timedelta(hours=53, minutes=3, seconds=45), "北, 또 집속탄 시험…이번엔 순항미사일 '수직타격' 능력도 과시(종합)"),
        ]
        for _item_no, offset, t in cluster_titles:
            ts = munition_base + offset
            inc = Incident(
                representative_title=t,
                summary=t,
                incident_type="missile",
                region=None,
                severity=SeverityLevel.HIGH,
                verification_status=VerificationStatus.SINGLE_SOURCE,
                status=IncidentStatus.ACTIVE,
                first_observed_at=ts,
                last_observed_at=ts,
                event_time=ts,
                created_at=ts,
                updated_at=ts,
            )
            session.add(inc)

        # 2. Three cruise/anti-aircraft missile articles (1st has no region, 2nd & 3rd have '동해' -> 1 marker on map)
        cruise_items = [
            ("北 신형 반항공미사일·장거리전략순항미사일 시험발사", None, 0),
            ("北 신형 반항공미사일·장거리전략순항미사일 시험발사(종합)", "동해", 25),
            ("北, 신형 반항공미사일·장거리전략순항미사일 시험발사(종합2보)", "동해", 120),
        ]
        for t, reg, offset_min in cruise_items:
            ts = now - timedelta(hours=5) + timedelta(minutes=offset_min)
            inc = Incident(
                representative_title=t,
                summary=t,
                incident_type="missile",
                region=reg,
                severity=SeverityLevel.CRITICAL,
                verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
                status=IncidentStatus.ACTIVE,
                first_observed_at=ts,
                last_observed_at=ts,
                event_time=ts,
                created_at=ts,
                updated_at=ts,
            )
            session.add(inc)

        session.commit()

    resp = await client.get("/api/v1/map/incidents")
    assert resp.status_code == 200
    payload = MapIncidentsResponse.model_validate(resp.json())

    # 3 cruise missile articles collapsed into 1 map marker with region='동해' and representative=(종합2보)
    assert payload.count == 1
    assert len(payload.incidents) == 1
    marker = payload.incidents[0]
    assert marker.region == "동해"
    assert marker.article_count == 3
    assert marker.source_count == 1
    assert "종합2보" in marker.title

    # The 6 cluster-munition articles are two different events, so they must NOT collapse into
    # one unlocated item. Measured result: 4 unlocated clusters -> {#79,#77}, {#73}, {#66}, {#58,#53}.
    assert len(payload.unlocated_events) == 4
    assert all(u.map_exclusion_reason == "location_unknown" for u in payload.unlocated_events)
    assert all(u.region == "위치 미상" for u in payload.unlocated_events)
    assert sorted(u.article_count for u in payload.unlocated_events) == [1, 1, 2, 2]
    assert all(u.source_count == 1 for u in payload.unlocated_events)
    # The 11/1 ballistic test and the 11/3 cruise test each keep their own representative headline.
    unloc_titles = [u.title for u in payload.unlocated_events]
    assert any("전술탄도미사일 집속탄두 위력시험" in t and "(종합)" in t for t in unloc_titles), unloc_titles
    assert any("순항미사일" in t and "수직타격" in t for t in unloc_titles), unloc_titles





@pytest.mark.anyio
async def test_b_double_prime_4_map_api_exposes_precision_needs_review_and_coord_source(
    client: AsyncClient,
    session_factory: sessionmaker[Session],
) -> None:
    """B''-4: every incidents[] item carries precision / needs_review / coord_source,
    and an incident resolved to an unverified gazetteer coordinate comes down with
    needs_review=True so the dashboard can mark the marker as unverified.
    """
    now = utc_now()
    # ('신포' has no verified provenance (source='unverified', needs_review=True);
    #  '오산 공군기지' is an exact official_gazetteer point; '평양' is a PASS-verified Wikidata point;
    #  '군사분계선' is an area temporary representative point with needs_review=True.)
    regions = [
        ("함남 신포 잠수함 기지 활동 징후", "신포", "missile", "representative", True, "unverified"),
        ("오산기지 경보 발령", "오산 공군기지", "missile", "exact", False, "official_gazetteer"),
        ("평양 일대 미사일 발사", "평양", "missile", "representative", False, "wikidata/Q18808"),
        ("군사분계선 일대 경고사격 발생", "군사분계선", "border_clash", "area", True, "wikidata/Q331990"),
    ]
    with session_factory() as session:
        for idx, (title, region, inc_type, _prec, _review, _src) in enumerate(regions):
            ts = now - timedelta(hours=idx + 1)
            session.add(
                Incident(
                    representative_title=title,
                    summary=title,
                    incident_type=inc_type,
                    region=region,
                    severity=SeverityLevel.CRITICAL,
                    verification_status=VerificationStatus.SINGLE_SOURCE,
                    status=IncidentStatus.ACTIVE,
                    first_observed_at=ts,
                    last_observed_at=ts,
                    event_time=ts,
                    created_at=ts,
                    updated_at=ts,
                )
            )
        session.commit()

    resp = await client.get("/api/v1/map/incidents")
    assert resp.status_code == 200
    raw = resp.json()

    # 1. The three B''-4 fields are present on the wire for every marker (not just defaulted
    #    in by the pydantic model after validation).
    assert raw["incidents"], raw
    for item in raw["incidents"]:
        for field in ("precision", "needs_review", "coord_source"):
            assert field in item, f"{field} missing from map API incident payload: {sorted(item)}"

    payload = MapIncidentsResponse.model_validate(raw)
    by_region = {feature.region: feature for feature in payload.incidents}
    assert set(by_region) == {"신포", "오산 공군기지", "평양", "군사분계선"}, sorted(by_region)

    for _title, region, _inc_type, precision, needs_review, coord_source in regions:
        feature: GeoIncidentFeature = by_region[region]
        assert feature.precision == precision, f"{region}: precision={feature.precision}"
        assert feature.needs_review is needs_review, f"{region}: needs_review={feature.needs_review}"
        assert feature.coord_source == coord_source, f"{region}: coord_source={feature.coord_source}"

    assert {f.precision for f in payload.incidents} == {"exact", "representative", "area"}
    # 2. Unverified-coordinate and temporary area markers are delivered with needs_review=True.
    assert {f.region for f in payload.incidents if f.needs_review} == {"신포", "군사분계선"}
    # 3. An unverified coordinate is never advertised as 'exact'.
    assert all(not (f.needs_review and f.precision == "exact") for f in payload.incidents)

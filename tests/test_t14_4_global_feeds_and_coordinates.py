"""Offline tests for T14-4: 4-domain free official feeds, global strategic coordinates & tinyproxy sync."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
import re
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm.api.app import create_app
from war_alarm.collector.feed_parser import RSSFeedParser
from war_alarm.collector.seed import DEFAULT_OSINT_SOURCES, seed_default_sources
from war_alarm.config import Settings
from war_alarm.db.base import Base
from war_alarm.db.models import Incident, IncidentSource, Source, SourceRecord
from war_alarm.db.session import session_scope
from war_alarm.domain.coordinates import (
    GLOBAL_STRATEGIC_ALIASES,
    GLOBAL_STRATEGIC_GAZETTEER,
    KOREA_THEATER_GAZETTEER,
    get_gazetteer_entry,
    resolve_coordinate_details,
    resolve_coordinates,
)
from war_alarm.domain.enums import (
    IncidentStatus,
    NormalizationStatus,
    RecordProcessingStatus,
    SeverityLevel,
    VerificationStatus,
)
from war_alarm.domain.keys import utc_now
from war_alarm.engine.rules import (
    GLOBAL_STRATEGIC_REGIONS,
    OUT_OF_THEATER_REASON,
    evaluate_record_severity,
    is_theater_filter_applicable,
    resolve_canonical_root,
)
from war_alarm.pipeline.classifier.overlay import _resolve_verified_region
from war_alarm.pipeline.normalizer import RecordNormalizer

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def sqlite_session_factory() -> Any:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    try:
        yield factory
    finally:
        engine.dispose()


def test_default_sources_include_four_official_global_domain_feeds_and_persist_config(
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    """All 4 official zero-cost 4-domain feeds must seed with persisted risk_domain/theater config_json."""
    by_id = {spec["id"]: spec for spec in DEFAULT_OSINT_SOURCES}
    expected_new = {
        "intl-who-news-rss": ("disease_health", "global", "www.who.int", True),
        "us-cisa-advisories-rss": ("cyber_security", "global", "www.cisa.gov", True),
        "us-fed-press-rss": ("finance_macro", "global", "www.federalreserve.gov", True),
        "intl-un-peace-security-rss": ("war_geopolitics", "global", "news.un.org", True),
        "kr-kdca-press-rss": ("disease_health", "korea_peninsula", "www.kdca.go.kr", True),
        "kr-krcert-security-rss": ("cyber_security", "korea_peninsula", "knvd.krcert.or.kr", True),
        "kr-yonhap-intl-rss": ("war_geopolitics", "global", "www.yna.co.kr", False),
        "kr-mois-press-rss": ("disaster_safety", "korea_peninsula", "www.mois.go.kr", True),
        "kr-yonhap-society-rss": ("disaster_safety", "korea_peninsula", "www.yna.co.kr", False),
        "intl-bbc-europe-rss": ("war_geopolitics", "global", "feeds.bbci.co.uk", False),
        "intl-bbc-world-rss": ("war_geopolitics", "global", "feeds.bbci.co.uk", False),
        "intl-dw-world-rss": ("war_geopolitics", "global", "rss.dw.com", False),
        "intl-cnn-world-rss": ("war_geopolitics", "global", "rss.cnn.com", False),
        "intl-ecb-press-rss": ("finance_macro", "global", "www.ecb.europa.eu", True),
        "intl-france24-europe-rss": ("war_geopolitics", "global", "www.france24.com", False),
        "intl-euronews-europe-rss": ("war_geopolitics", "global", "www.euronews.com", False),
        "kr-sbs-society-rss": ("disaster_safety", "korea_peninsula", "news.sbs.co.kr", False),
        "kr-donga-national-rss": ("disaster_safety", "korea_peninsula", "rss.donga.com", False),
        "kr-channela-news-rss": ("disaster_safety", "korea_peninsula", "news.google.com", False),
    }
    assert len(DEFAULT_OSINT_SOURCES) == 30
    for src_id, (dom, theater, host, official) in expected_new.items():
        spec = by_id[src_id]
        assert spec["is_enabled"] is True
        assert spec["is_official"] is official
        assert urlparse(spec["url"]).hostname == host
        assert spec["config_json"]["risk_domain"] == dom
        assert spec["config_json"]["theater"] == theater
        if src_id == "kr-mois-press-rss":
            assert spec["config_json"]["max_response_bytes"] == 8 * 1024 * 1024

    with session_scope(sqlite_session_factory) as session:
        seed_default_sources(session)
    with session_scope(sqlite_session_factory) as session:
        for src_id, (dom, theater, _host, _official) in expected_new.items():
            row = session.get(Source, src_id)
            assert row is not None
            assert row.config_json["risk_domain"] == dom
            assert row.config_json["theater"] == theater


def test_every_enabled_default_source_host_is_allowed_by_tinyproxy() -> None:
    """Strict 1:1 egress allowlist parity: every active DEFAULT_OSINT_SOURCES host matches tinyproxy allowlist."""
    allowlist_path = REPO_ROOT / "deploy" / "ncp" / "lb-mon" / "tinyproxy" / "allowlist.txt"
    raw_lines = [
        line.strip()
        for line in allowlist_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    patterns = [re.compile(line) for line in raw_lines]

    for spec in DEFAULT_OSINT_SOURCES:
        if not spec["is_enabled"]:
            continue
        host = urlparse(spec["url"]).hostname
        assert host is not None and len(host) > 0
        assert any(pat.search(host) is not None for pat in patterns), (
            f"Enabled source {spec['id']} host {host!r} missing from tinyproxy allowlist.txt"
        )


def test_global_strategic_gazetteer_coordinates_and_korea_isolation() -> None:
    """Global chokepoints/hubs resolve cleanly while Korea gazetteer stays strictly inside Peninsula bounds."""
    assert len(GLOBAL_STRATEGIC_GAZETTEER) == 36
    assert len(GLOBAL_STRATEGIC_REGIONS) == 36
    assert set(GLOBAL_STRATEGIC_GAZETTEER) == set(GLOBAL_STRATEGIC_REGIONS)

    # KOREA_THEATER_GAZETTEER remains completely untouched by global coordinates
    for name, entry in KOREA_THEATER_GAZETTEER.items():
        assert 33.0 <= entry.latitude <= 43.0, f"{name} leaked out of Korea lat bounds"
        assert 124.0 <= entry.longitude <= 132.5, f"{name} leaked out of Korea lon bounds"

    # Global entries resolve accurately without leaking into KOREA_THEATER_GAZETTEER
    for key, entry in GLOBAL_STRATEGIC_GAZETTEER.items():
        assert key not in KOREA_THEATER_GAZETTEER
        assert entry.precision == "representative"
        assert entry.needs_review is False
        assert -90.0 <= entry.latitude <= 90.0
        assert -180.0 <= entry.longitude <= 180.0
        assert resolve_coordinates(key) == (entry.latitude, entry.longitude)
        assert get_gazetteer_entry(key) == entry
        assert resolve_canonical_root(key) != "__global_unassigned__"

    # Alias and jitter resolution
    assert resolve_coordinates("Strait of Hormuz") == (26.5667, 56.2500)
    assert resolve_coordinates("Washington, D.C.") == (38.9072, -77.0369)
    assert resolve_coordinates("Kyiv") == (50.4501, 30.5234)
    assert resolve_coordinates("Geneva") == (46.2044, 6.1432)
    assert resolve_coordinates("사우디") == (24.7136, 46.6753)
    assert resolve_coordinates("타이베이") == (25.0330, 121.5654)
    assert resolve_canonical_root("타이베이") == "대만해협"

    details = resolve_coordinate_details("Bab el-Mandeb", jitter_seed=99)
    assert details is not None
    lat, lon, precision, needs_review, source = details
    assert precision == "representative"
    assert needs_review is False
    assert source == "official_gazetteer"
    assert abs(lat - GLOBAL_STRATEGIC_GAZETTEER["홍해"].latitude) <= 0.005
    assert abs(lon - GLOBAL_STRATEGIC_GAZETTEER["홍해"].longitude) <= 0.005
    assert "Bab el-Mandeb".lower() in GLOBAL_STRATEGIC_ALIASES


def test_overlay_grounds_global_hubs_and_rejects_unregistered_locations() -> None:
    """AI event_location grounds against both Korea and Global strategic gazetteers and drops hallucinations."""
    assert _resolve_verified_region("Strait of Hormuz", incident_type="missile") == "호르무즈 해협"
    assert _resolve_verified_region("Kyiv", incident_type="air_raid") == "키이우"
    assert _resolve_verified_region("Geneva", incident_type="disease_outbreak") == "제네바"
    assert _resolve_verified_region("Washington D.C.", incident_type="market_shock") == "워싱턴 D.C."
    assert _resolve_verified_region("Davos", incident_type="market_shock") == "제네바"
    assert _resolve_verified_region("우크라이나", incident_type="air_raid") == "키이우"
    assert _resolve_verified_region("NATO", incident_type="military_exercise") == "브뤼셀"
    assert _resolve_verified_region("사우디아라비아", incident_type="missile") == "사우디아라비아"
    assert _resolve_verified_region("런던", incident_type="air_raid") == "런던"
    assert _resolve_verified_region("파리", incident_type="air_raid") == "파리"
    assert _resolve_verified_region("베를린", incident_type="air_raid") == "베를린"
    assert _resolve_verified_region("카이로", incident_type="border_clash") == "카이로"
    assert _resolve_verified_region("앙카라", incident_type="border_clash") == "앙카라"
    assert _resolve_verified_region("베이루트", incident_type="air_raid") == "베이루트"
    assert _resolve_verified_region("다마스쿠스", incident_type="air_raid") == "다마스쿠스"
    assert _resolve_verified_region("바그다드", incident_type="air_raid") == "바그다드"
    assert _resolve_verified_region("뉴델리", incident_type="border_clash") == "뉴델리"
    assert _resolve_verified_region("캔버라", incident_type="military_exercise") == "캔버라"
    assert _resolve_verified_region("폴란드", incident_type="missile") == "바르샤바"
    assert _resolve_verified_region("네덜란드", incident_type="air_raid") == "암스테르담"
    assert _resolve_verified_region("이탈리아", incident_type="border_clash") == "로마"
    assert _resolve_verified_region("스페인", incident_type="border_clash") == "마드리드"
    assert _resolve_verified_region("Los Angeles", incident_type="natural_disaster") == "로스앤젤레스"
    assert _resolve_verified_region("수단", incident_type="border_clash") == "하르툼"
    assert _resolve_verified_region("Qeshm Island", incident_type="air_raid") == "호르무즈 해협"
    assert _resolve_verified_region("Crimea", incident_type="border_clash") == "키이우"
    assert _resolve_verified_region("평양 순안", incident_type="missile") == "순안"
    assert _resolve_verified_region("강화", incident_type="border_clash") is None
    assert _resolve_verified_region("Atlantis Fictional Base", incident_type="missile") is None


def test_four_domain_deterministic_taxonomy_and_theater_filter_safety() -> None:
    """Verify deterministic cyber/disease/finance classification, routine noise guard, and Korea Theater Filter."""
    now = utc_now()
    normalizer = RecordNormalizer()

    cases = [
        (
            "us-cisa-advisories-rss",
            {"risk_domain": "cyber_security", "theater": "global"},
            "CISA Releases Critical Cybersecurity Advisory for Edge Ransomware",
            "Active zero-day exploitation reported on enterprise network appliances.",
            "cyber_attack",
            "cyber_security",
            "global",
            SeverityLevel.INFO,
        ),
        (
            "intl-who-news-rss",
            {"risk_domain": "disease_health", "theater": "global"},
            "WHO issues public health emergency update on avian influenza outbreak",
            "Cross-border quarantine screening expanded at international ports.",
            "disease_outbreak",
            "disease_health",
            "global",
            SeverityLevel.INFO,
        ),
        (
            "us-fed-press-rss",
            {"risk_domain": "finance_macro", "theater": "global"},
            "Federal Reserve activates emergency liquidity swap lines amid dollar funding squeeze",
            "Central banks moved to calm short-term sovereign funding stress.",
            "market_shock",
            "finance_macro",
            "global",
            SeverityLevel.INFO,
        ),
        (
            "us-fed-press-rss",
            {"risk_domain": "finance_macro", "theater": "global"},
            "유럽 중앙은행 통화정책 회의, 기준금리 동결 시사",
            "프랑크푸르트에서 열린 회의에서 물가 안정 기조를 재확인했다.",
            "general_alert",
            "finance_macro",
            "global",
            SeverityLevel.INFO,
        ),
    ]

    for idx, (src_id, cfg, title, body, exp_type, exp_dom, exp_theater, exp_sev) in enumerate(cases, start=1):
        src = SimpleNamespace(is_official=True, default_region=None, config_json=cfg)
        rec = SimpleNamespace(
            id=idx,
            source_id=src_id,
            title=title,
            body_or_summary=body,
            url=f"https://example.org/{idx}",
            published_at=now - timedelta(minutes=10),
            observed_at=now,
        )
        cand = normalizer.normalize(rec, source=src, now=now)
        assert cand.incident_type == exp_type
        assert cand.risk_domain == exp_dom
        assert cand.theater == exp_theater

        sev, _terms, _reason = evaluate_record_severity(
            cand.content_text,
            base_incident_type=cand.incident_type,
            source_id=src_id,
            regions=cand.regions,
        )
        assert sev == exp_sev

    # Chokepoint presence without Korean theater context must STILL be filtered on foreign feeds
    hormuz_only = "Anti-ship missile attack reported in Strait of Hormuz shipping lane"
    primary, regions = RecordNormalizer._extract_regions(hormuz_only)
    assert primary == "호르무즈 해협"
    assert is_theater_filter_applicable(hormuz_only, source_id="us-cisa-advisories-rss", regions=regions) is True
    sev_out, _terms, reason_out = evaluate_record_severity(
        hormuz_only,
        base_incident_type="missile",
        source_id="intl-un-peace-security-rss",
        regions=regions,
    )
    assert sev_out == SeverityLevel.INFO
    assert OUT_OF_THEATER_REASON in reason_out

    # Chokepoint + Korean ships/economy keeps active severity and global map coordinate
    hormuz_kr = "Ballistic missile strikes reported in Strait of Hormuz threatening South Korean tankers"
    sev_kr, _terms, _reason = evaluate_record_severity(
        hormuz_kr,
        base_incident_type="missile",
        source_id="intl-un-peace-security-rss",
        regions=["호르무즈 해협"],
    )
    assert sev_kr == SeverityLevel.CRITICAL


@pytest.mark.anyio
async def test_dashboard_renders_global_map_zoom_and_toggle_controls(tmp_path: Path) -> None:
    """Dashboard map supports zooming out to global scale (minZoom: 2) and toggles between Korea/Global."""
    settings = Settings(
        environment="testing",
        database_url=f"sqlite:///{tmp_path / 'dash_main.db'}",
        test_database_url=f"sqlite:///{tmp_path / 'dash_test.db'}",
    )
    app = create_app(settings)
    engine = create_engine(
        settings.database_url,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    app.state.engine = engine
    app.state.session_factory = factory

    try:
        async with app.router.lifespan_context(app):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://testserver") as client:
                resp = await client.get("/")
        assert resp.status_code == 200
        html = resp.text
        assert "minZoom: 2" in html
        assert 'id="scope-korea-btn"' in html
        assert 'id="scope-global-btn"' in html
        assert 'id="map-recenter-btn"' in html
    finally:
        engine.dispose()


def test_rss_feed_parser_resolves_relative_links_against_base_url() -> None:
    """Relative RSS entry links (such as KDCA board paths) resolve cleanly against feed base_url."""
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0"><channel><title>KDCA</title>'
        "<item><title>콜레라 환자 발생 알림</title>"
        "<link>/bbs/kdca/41/313518/artclView.do?layout=unknown</link>"
        "<guid>kdca-313518</guid></item>"
        "<item><title>절대 링크 알림</title>"
        "<link>https://knvd.krcert.or.kr/info/vuln/notice/detail?id=123</link>"
        "<guid>krcert-123</guid></item>"
        "</channel></rss>"
    ).encode("utf-8")

    candidates = RSSFeedParser().parse(
        xml,
        source_id="kr-kdca-press-rss",
        base_url="https://www.kdca.go.kr/kdcaBbs/kdca/41/rssList.do?row=50",
    )
    assert len(candidates) == 2
    assert (
        candidates[0].url
        == "https://www.kdca.go.kr/bbs/kdca/41/313518/artclView.do?layout=unknown"
    )
    assert candidates[1].url == "https://knvd.krcert.or.kr/info/vuln/notice/detail?id=123"


@pytest.mark.anyio
async def test_dashboard_hides_disabled_sources_and_renders_ai_status_and_verdicts(
    tmp_path: Path,
) -> None:
    """Dashboard hides disabled OFF sources, exposes AI ON/OFF status & verdicts, while API keeps full catalog."""
    db_url = f"sqlite:///{tmp_path / 'dash_sources_ai.db'}"
    test_db_url = f"sqlite:///{tmp_path / 'dash_sources_ai_test.db'}"
    modified_cols: list[tuple[Any, Any]] = []
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(
                col.type, "_variant_mapping", {}
            ):
                original_type = col.type
                col.type = col.type.with_variant(Integer, "sqlite")
                modified_cols.append((col, original_type))

    engine = create_engine(
        db_url,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    now = utc_now()

    try:
        Base.metadata.create_all(engine)
        factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)

        with session_scope(factory) as session:
            seed_default_sources(session)
            rec = SourceRecord(
                source_id="kr-kdca-press-rss",
                external_id="kdca-cholera-01",
                url="https://www.kdca.go.kr/bbs/kdca/41/313518/artclView.do",
                title="부산 항만 검역서 콜레라 환자 확인",
                body_or_summary="질병관리청은 부산 검역 관리지역에서 콜레라 환자가 확인돼 방역을 강화했다.",
                published_at=now - timedelta(minutes=10),
                observed_at=now - timedelta(minutes=8),
                dedupe_key="kdca-cholera-01",
                normalization_status=NormalizationStatus.NORMALIZED,
                processing_status=RecordProcessingStatus.PROCESSED,
                normalized_payload={
                    "risk_domain": "disease_health",
                    "theater": "korea_peninsula",
                    "location_role": "occurred_at",
                    "ai_classification": {
                        "provider": "gemini",
                        "model": "gemini-3.5-flash-lite",
                        "prompt_version": "t14-v1",
                        "cached": False,
                        "is_active_risk": True,
                        "exclude_reason": "none",
                        "risk_domain": "disease_health",
                        "theater": "korea_peninsula",
                        "reason_ko": "부산 검역 콜레라 환자 발생 확인",
                    },
                },
            )
            session.add(rec)
            session.flush()
            inc = Incident(
                representative_title="부산 항만 검역서 콜레라 환자 확인",
                summary="질병관리청 부산 검역 관리지역 콜레라 확인",
                incident_type="disease_outbreak",
                region="부산",
                report_kind="event",
                map_eligible=True,
                severity=SeverityLevel.CAUTION,
                verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
                status=IncidentStatus.ACTIVE,
                first_observed_at=now - timedelta(minutes=8),
                last_observed_at=now - timedelta(minutes=8),
                event_time=now - timedelta(minutes=10),
                created_at=now - timedelta(minutes=8),
                updated_at=now - timedelta(minutes=8),
            )
            session.add(inc)
            session.flush()
            session.add(
                IncidentSource(
                    incident_id=inc.id,
                    source_record_id=rec.id,
                    link_reason="initial",
                    linked_at=now,
                )
            )

        # 1. Default llm_enabled=False dashboard
        off_settings = Settings(
            environment="testing",
            database_url=db_url,
            test_database_url=test_db_url,
            llm_enabled=False,
        )
        off_app = create_app(off_settings)
        off_app.state.engine = engine
        off_app.state.session_factory = factory
        async with off_app.router.lifespan_context(off_app):
            async with AsyncClient(
                transport=ASGITransport(app=off_app), base_url="http://testserver"
            ) as client:
                dash_off = await client.get("/")
                assert dash_off.status_code == 200
                html_off = dash_off.text

                assert "sources-freshness-tbody" not in html_off
                assert "dashboard-llm-status-badge" not in html_off
                assert "AI 위험 확인" in html_off  # T19 Step 7: plain-language verdict (tooltip keeps is_active_risk)
                assert "AI 판단 근거" in html_off  # collapsed <details> summary
                assert "부산 검역 콜레라 환자 발생 확인" in html_off

                admin_off = await client.get("/admin")
                assert admin_off.status_code == 200
                admin_html_off = admin_off.text
                assert "AI 분류 OFF (규칙 전용 · .env WAR_ALARM_LLM_ENABLED=true로 활성화)" in admin_html_off

                js_resp = await client.get("/static/js/dashboard.js")
                assert js_resp.status_code == 200
                assert 'fetch("/api/v1/sources?is_enabled=true")' in js_resp.text

                tbody_match = re.search(
                    r'<tbody id="sources-freshness-tbody">(.*?)</tbody>',
                    admin_html_off,
                    re.DOTALL,
                )
                assert tbody_match is not None
                sources_tbody = tbody_match.group(1)
                assert "질병관리청 (KDCA 보도자료)" in sources_tbody
                assert "KISA 보호나라 (KrCERT 보안공지)" in sources_tbody
                assert "연합뉴스 (국제 뉴스)" in sources_tbody
                assert "행정안전부 (MOIS 재난·안전 보도자료)" in sources_tbody
                assert "연합뉴스 (사회·재난·기상특보)" in sources_tbody
                for spec in DEFAULT_OSINT_SOURCES:
                    if not spec["is_enabled"]:
                        assert spec["name"] not in sources_tbody
                assert ">OFF<" not in sources_tbody

                all_sources_resp = await client.get("/api/v1/sources")
                assert all_sources_resp.status_code == 200
                assert len(all_sources_resp.json()["sources"]) == 30

                enabled_sources_resp = await client.get("/api/v1/sources?is_enabled=true")
                assert enabled_sources_resp.status_code == 200
                enabled_list = enabled_sources_resp.json()["sources"]
                assert len(enabled_list) == 27
                assert all(item["is_enabled"] is True for item in enabled_list)

        # 2. Enabled llm_enabled=True admin console
        on_settings = Settings(
            environment="testing",
            database_url=db_url,
            test_database_url=test_db_url,
            llm_enabled=True,
            gemini_api_key="dummy-test-key",
            gemini_model="gemini-3.5-flash-lite",
        )
        on_app = create_app(on_settings)
        on_app.state.engine = engine
        on_app.state.session_factory = factory
        async with on_app.router.lifespan_context(on_app):
            async with AsyncClient(
                transport=ASGITransport(app=on_app), base_url="http://testserver"
            ) as client:
                admin_on = await client.get("/admin")
                assert admin_on.status_code == 200
                assert "AI 분류 ON (gemini-3.5-flash-lite · 표본 1/1건 판정)" in admin_on.text
    finally:
        engine.dispose()
        for col, orig in modified_cols:
            col.type = orig

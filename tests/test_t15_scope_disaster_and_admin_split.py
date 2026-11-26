"""Offline tests for T15: Korea-impact scope guard, disaster_safety domain, and user vs admin split."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
import re
from types import SimpleNamespace
from typing import Any

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm.api.app import create_app
from war_alarm.config import Settings
from war_alarm.db.base import Base
from war_alarm.db.models import Incident, IncidentSource, Source, SourceRecord
from war_alarm.domain.coordinates import resolve_coordinate_details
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
from war_alarm.pipeline.base import NormalizedIncidentCandidate
from war_alarm.pipeline.classifier.base import ArticleClassificationResult
from war_alarm.pipeline.classifier.overlay import apply_ai_classification
from war_alarm.pipeline.normalizer import RecordNormalizer
from war_alarm.web.router import classify_risk_domain


@pytest.fixture
def sqlite_engine_and_factory() -> Any:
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
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )
    try:
        yield engine, factory
    finally:
        engine.dispose()
        for col, orig in modified_cols:
            col.type = orig


def test_korea_theater_blocks_unrelated_foreign_protest_even_with_ai_hint() -> None:
    """Foreign war_geopolitics events with theater='global' never bypass OUT_OF_THEATER_REASON."""
    now = utc_now()
    foreign_src = Source(
        id="intl-foxnews-world-rss",
        name="Fox News World",
        url="https://moxie.foxnews.com/google-publisher/world.xml",
        source_type=SourceType.RSS,
        parser_type=ParserType.RSS_ATOM,
        is_official=False,
        is_enabled=True,
    )
    iran_protest = NormalizedIncidentCandidate(
        record_id=101,
        source_id="intl-foxnews-world-rss",
        title="Protests erupt in Iran after deadly strike",
        summary="Demonstrations reported in western Iran without Korean context.",
        content_text="Protests erupt in Iran after deadly strike\nDemonstrations reported in western Iran.",
        published_at=now - timedelta(minutes=10),
        observed_at=now,
        is_official=False,
        incident_type="missile",
        report_kind="event",
        risk_domain="war_geopolitics",
        theater="global",
        ai_classification={
            "is_active_risk": True,
            "exclude_reason": "none",
            "risk_domain": "war_geopolitics",
            "theater": "global",
            "severity_hint": "high",
            "reason_ko": "이란 내 반정부 시위 및 충돌",
        },
    )
    decision_iran = RuleEvaluator().evaluate(
        1, [iran_protest], {"intl-foxnews-world-rss": foreign_src}, now=now
    )
    assert decision_iran.severity == SeverityLevel.INFO
    assert decision_iran.action == AssessmentAction.LOG_ONLY

    hormuz_both = iran_protest.model_copy(
        update={
            "record_id": 102,
            "title": "Ballistic missile attack in Strait of Hormuz disrupts South Korean oil tankers",
            "content_text": "Ballistic missile attack in Strait of Hormuz disrupts South Korean oil tankers",
            "primary_region": "호르무즈 해협",
            "regions": ["호르무즈 해협"],
            "theater": "both",
            "ai_classification": {
                "is_active_risk": True,
                "exclude_reason": "none",
                "risk_domain": "war_geopolitics",
                "theater": "both",
                "severity_hint": "high",
                "reason_ko": "호르무즈 해협 위협으로 한국 유조선 항로 타격 우려",
            },
        }
    )
    decision_hormuz = RuleEvaluator().evaluate(
        2, [hormuz_both], {"intl-foxnews-world-rss": foreign_src}, now=now
    )
    assert decision_hormuz.severity in (SeverityLevel.HIGH, SeverityLevel.CRITICAL)

    # Even if rule severity was downgraded by Korea Theater Filter, AI theater='both' can elevate INFO -> HIGH
    ai_elevated_both = iran_protest.model_copy(
        update={
            "record_id": 103,
            "title": "Shipping lane missile threat reported near Strait of Hormuz",
            "content_text": "Shipping lane missile threat reported near Strait of Hormuz",
            "primary_region": "호르무즈 해협",
            "regions": ["호르무즈 해협"],
            "theater": "both",
            "ai_classification": {
                "is_active_risk": True,
                "exclude_reason": "none",
                "risk_domain": "war_geopolitics",
                "theater": "both",
                "severity_hint": "high",
                "reason_ko": "한국 원유 수송로 직접 위협",
            },
        }
    )
    decision_ai_both = RuleEvaluator().evaluate(
        3, [ai_elevated_both], {"intl-foxnews-world-rss": foreign_src}, now=now
    )
    assert decision_ai_both.severity == SeverityLevel.HIGH


def test_out_of_scope_foreign_ai_exclusion_suppresses_map_and_severity() -> None:
    """`out_of_scope_foreign` excludes unrelated overseas news from map and forces INFO/LOG_ONLY."""
    now = utc_now()
    cand = NormalizedIncidentCandidate(
        record_id=201,
        source_id="intl-foxnews-world-rss",
        title="Haiti rally draws crowds amid gang tension",
        content_text="Haiti rally draws crowds amid gang tension",
        published_at=now - timedelta(minutes=10),
        observed_at=now,
        incident_type="force_protection",
        report_kind="event",
        primary_region="평양",
        location_role="mentioned",
    )
    ai_res = ArticleClassificationResult(
        id=201,
        is_active_risk=False,
        exclude_reason="out_of_scope_foreign",
        report_kind="other",
        risk_domain="irrelevant",
        incident_type="general_alert",
        theater="global",
        location_role="none",
        severity_hint="info",
        reason_ko="한국과 직접 관련 없는 해외 내정 시위",
    )
    updated = apply_ai_classification(cand, ai_res)
    assert updated.map_eligible is False
    assert updated.map_exclusion_reason == "ai_excluded_non_risk"
    assert updated.primary_region is None

    foreign_src = Source(
        id="intl-foxnews-world-rss",
        name="Fox News World",
        url="https://moxie.foxnews.com/google-publisher/world.xml",
        source_type=SourceType.RSS,
        parser_type=ParserType.RSS_ATOM,
        is_official=False,
        is_enabled=True,
    )
    decision = RuleEvaluator().evaluate(
        10, [updated], {"intl-foxnews-world-rss": foreign_src}, now=now
    )
    assert decision.severity == SeverityLevel.INFO
    assert decision.action == AssessmentAction.LOG_ONLY


def test_domestic_disaster_and_major_fire_taxonomy_vs_petty_crime_exclusion() -> None:
    """Official weather/fire warnings trigger map & CAUTION/HIGH while petty crime stays INFO."""
    now = utc_now()
    normalizer = RecordNormalizer()
    src = SimpleNamespace(
        is_official=False,
        default_region=None,
        config_json={"risk_domain": "disaster_safety", "theater": "korea_peninsula"},
    )

    # 1. Heavy snow warning -> natural_disaster, CAUTION, map_eligible=True
    snow_rec = SimpleNamespace(
        id=301,
        source_id="kr-yonhap-society-rss",
        title="전북 고창·부안군에 대설주의보 발령",
        body_or_summary="전북 내륙과 고창·부안 일대에 대설주의보가 발효됐다.",
        url="https://www.yna.co.kr/view/snow1",
        published_at=now - timedelta(minutes=15),
        observed_at=now,
    )
    snow_cand = normalizer.normalize(snow_rec, source=src, now=now)
    assert snow_cand.incident_type == "natural_disaster"
    assert snow_cand.primary_region == "고창"
    assert snow_cand.map_eligible is True
    assert classify_risk_domain(snow_cand.incident_type, snow_cand.title)["label"] == "재난·기상·대형사고"

    db_src = Source(
        id="kr-yonhap-society-rss",
        name="연합뉴스 사회·재난",
        url="https://www.yna.co.kr/rss/society.xml",
        source_type=SourceType.RSS,
        parser_type=ParserType.RSS_ATOM,
        is_official=False,
        is_enabled=True,
    )
    snow_dec = RuleEvaluator().evaluate(1, [snow_cand], {"kr-yonhap-society-rss": db_src}, now=now)
    assert snow_dec.severity == SeverityLevel.LOW

    # 1-b. Dry weather & rough seas advisories also classify as LOW, while heavy rain warning stays HIGH
    dry_rec = SimpleNamespace(
        id=305,
        source_id="kr-yonhap-society-rss",
        title="강원 영동·경북 동해안 건조주의보 발효",
        body_or_summary="기상청은 강원 동해안 일대에 건조주의보를 발효했다.",
        url="https://www.yna.co.kr/view/dry1",
        published_at=now - timedelta(minutes=12),
        observed_at=now,
    )
    dry_cand = normalizer.normalize(dry_rec, source=src, now=now)
    assert dry_cand.incident_type == "natural_disaster"
    dry_dec = RuleEvaluator().evaluate(305, [dry_cand], {"kr-yonhap-society-rss": db_src}, now=now)
    assert dry_dec.severity == SeverityLevel.LOW

    # 2. Lifted snow warning -> downgraded to INFO
    snow_clear_rec = SimpleNamespace(
        id=302,
        source_id="kr-yonhap-society-rss",
        title="전북 고창·부안군 대설주의보 해제",
        body_or_summary="전북 지역 대설주의보가 모두 해제됐다.",
        url="https://www.yna.co.kr/view/snow2",
        published_at=now - timedelta(minutes=10),
        observed_at=now,
    )
    snow_clear_cand = normalizer.normalize(snow_clear_rec, source=src, now=now)
    clear_dec = RuleEvaluator().evaluate(
        2, [snow_clear_cand], {"kr-yonhap-society-rss": db_src}, now=now
    )
    assert clear_dec.severity == SeverityLevel.INFO

    # 3. Wildfire response level 2 -> major_fire, HIGH, map_eligible=True
    fire_rec = SimpleNamespace(
        id=303,
        source_id="kr-mois-press-rss",
        title="경북 의성군 산불 대응 2단계 발령",
        body_or_summary="경북 지역 산불 확산으로 대응 2단계가 발령됐다.",
        url="https://www.mois.go.kr/frt/bbs/fire1",
        published_at=now - timedelta(minutes=8),
        observed_at=now,
    )
    fire_cand = normalizer.normalize(fire_rec, source=src, now=now)
    assert fire_cand.incident_type == "major_fire"
    assert fire_cand.primary_region == "의성"
    assert fire_cand.map_eligible is True
    fire_dec = RuleEvaluator().evaluate(3, [fire_cand], {"kr-yonhap-society-rss": db_src}, now=now)
    assert fire_dec.severity == SeverityLevel.HIGH

    # 4. Petty crime remains general_alert, INFO, map_eligible=False
    crime_rec = SimpleNamespace(
        id=304,
        source_id="kr-yonhap-society-rss",
        title="서울 마포구 편의점 절도범 검거",
        body_or_summary="경찰이 야간 순찰 중 절도 피의자를 붙잡았다.",
        url="https://www.yna.co.kr/view/crime1",
        published_at=now - timedelta(minutes=5),
        observed_at=now,
    )
    crime_cand = normalizer.normalize(crime_rec, source=src, now=now)
    assert crime_cand.incident_type == "general_alert"
    assert crime_cand.map_eligible is False
    crime_dec = RuleEvaluator().evaluate(4, [crime_cand], {"kr-yonhap-society-rss": db_src}, now=now)
    assert crime_dec.severity == SeverityLevel.INFO


def test_korean_municipal_precision_and_anyang_disambiguation() -> None:
    """Major Korean cities (like 안양) refine away from provincial capital 수원 while 안양천 stays 서울."""
    now = utc_now()
    normalizer = RecordNormalizer()
    src = SimpleNamespace(
        is_official=False,
        default_region=None,
        config_json={"risk_domain": "disaster_safety", "theater": "korea_peninsula"},
    )

    anyang_rec = SimpleNamespace(
        id=401,
        source_id="kr-yonhap-society-rss",
        title="경기 안양시 제설 전진기지 대설주의보 발령",
        body_or_summary="경기 안양시 일대에 대설주의보가 발효돼 제설 비상근무에 돌입했다.",
        url="https://www.yna.co.kr/view/anyang1",
        published_at=now - timedelta(minutes=10),
        observed_at=now,
    )
    anyang_cand = normalizer.normalize(anyang_rec, source=src, now=now)
    assert anyang_cand.primary_region == "안양"
    coords_direct = resolve_coordinate_details(anyang_cand.primary_region, fallback_to_default=False)
    coords_refined = resolve_coordinate_details(
        "경기",
        text_hint="경기 안양시 제설 전진기지 대설주의보 발령",
        fallback_to_default=False,
    )
    assert coords_direct is not None and coords_refined is not None
    assert coords_direct[:2] == pytest.approx((37.3943, 126.9568), abs=1e-4)
    assert coords_refined[:2] == pytest.approx((37.3943, 126.9568), abs=1e-4)

    anyangcheon_rec = SimpleNamespace(
        id=402,
        source_id="kr-yonhap-society-rss",
        title="서울 금천구 안양천에 '기후대응 도시숲' 조성",
        body_or_summary="서울 금천구 안양천 일대에 도시숲이 문을 열었다.",
        url="https://www.yna.co.kr/view/anyangcheon1",
        published_at=now - timedelta(minutes=8),
        observed_at=now,
    )
    anyangcheon_cand = normalizer.normalize(anyangcheon_rec, source=src, now=now)
    assert anyangcheon_cand.primary_region == "서울"


def test_individual_accidents_contained_fires_and_inspections_excluded() -> None:
    """Workplace falls become LOW (non-map), while contained local fires and routine inspections stay INFO."""
    now = utc_now()
    normalizer = RecordNormalizer()
    src = SimpleNamespace(
        is_official=False,
        default_region=None,
        config_json={"risk_domain": "disaster_safety", "theater": "korea_peninsula"},
    )
    db_src = Source(
        id="kr-yonhap-society-rss",
        name="연합뉴스 사회·재난",
        url="https://www.yna.co.kr/rss/society.xml",
        source_type=SourceType.RSS,
        parser_type=ParserType.RSS_ATOM,
        is_official=False,
        is_enabled=True,
    )

    samples = [
        (501, "새만금수목원 공사 현장서 60대 근로자 추락사", "전북 군산 공사현장서 작업자가 추락했다.", SeverityLevel.LOW),
        (502, "아파트 주차장 지붕서 추락한 50대 노동자, 하루 만에 숨져", "경기 부천시 작업 현장에서 사고가 발생했다.", SeverityLevel.LOW),
        (503, "경북 경산 폐차장 화재 1시간만에 초진…\"잔불 정리\"(종합)", "경북 경산시 폐차장 화재가 초진됐다.", SeverityLevel.INFO),
        (504, "행안장관, 도로 살얼음 안전점검…재난특교세 90억원 추가 지원", "경기 안양시 제설 전진기지 실태 점검을 진행했다.", SeverityLevel.INFO),
    ]
    for rid, title, body, expected_sev in samples:
        rec = SimpleNamespace(
            id=rid,
            source_id="kr-yonhap-society-rss",
            title=title,
            body_or_summary=body,
            url=f"https://www.yna.co.kr/view/t15-{rid}",
            published_at=now - timedelta(minutes=10),
            observed_at=now,
        )
        cand = normalizer.normalize(rec, source=src, now=now)
        assert cand.map_eligible is False, f"{title} leaked to map!"
        dec = RuleEvaluator().evaluate(rid, [cand], {"kr-yonhap-society-rss": db_src}, now=now)
        assert dec.severity == expected_sev, f"{title} became {dec.severity}, expected {expected_sev}!"

    # AI hint='info' on a general_alert incident must not upgrade incident_type to major_fire
    fall_cand = NormalizedIncidentCandidate(
        record_id=505,
        source_id="kr-yonhap-society-rss",
        title="공사현장 낙상 사고",
        content_text="공사현장 낙상 사고",
        published_at=now - timedelta(minutes=5),
        observed_at=now,
        incident_type="general_alert",
        report_kind="event",
    )
    ai_fall = ArticleClassificationResult(
        id=505,
        is_active_risk=True,
        exclude_reason="none",
        report_kind="event",
        risk_domain="disaster_safety",
        incident_type="major_fire",
        theater="korea_peninsula",
        event_location="경북",
        location_role="occurred_at",
        severity_hint="info",
        reason_ko="개별 현장 사고",
    )
    overlaid = apply_ai_classification(fall_cand, ai_fall)
    assert overlaid.incident_type == "general_alert"
    overlaid_dec = RuleEvaluator().evaluate(505, [overlaid], {"kr-yonhap-society-rss": db_src}, now=now)
    assert overlaid_dec.severity == SeverityLevel.INFO


@pytest.mark.anyio
async def test_user_dashboard_filters_info_foreign_and_sorts_by_priority_while_admin_is_separate(
    sqlite_engine_and_factory: Any,
    tmp_path: Path,
) -> None:
    """User `/` applies 72h + korea_impact + exclude_info + event_priority sort; `/admin` isolates ops UI."""
    engine, factory = sqlite_engine_and_factory
    now = utc_now()

    with factory() as session:
        src = Source(
            id="kr-mois-press-rss",
            name="행정안전부 (MOIS)",
            url="https://www.mois.go.kr/gpms/view/jsp/rss/rss.jsp?ctxCd=1012",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            poll_interval_seconds=300,
            is_enabled=True,
            is_official=True,
            created_at=now,
        )
        session.add(src)
        session.flush()

        samples = [
            # (title, inc_type, region, sev, risk_domain, theater, hours_ago, map_eligible, reason_ko)
            ("홍보성 기념행사 안내", "general_alert", "서울", SeverityLevel.INFO, "war_geopolitics", "korea_peninsula", 1, False, ""),
            ("최근 동해 주의 경보", "missile", "동해", SeverityLevel.CAUTION, "war_geopolitics", "korea_peninsula", 2, True, ""),
            ("경북 산불 대응 2단계", "major_fire", "경북", SeverityLevel.HIGH, "disaster_safety", "korea_peninsula", 6, True, ""),
            ("호르무즈 한국 유조선 위협", "missile", "호르무즈 해협", SeverityLevel.HIGH, "war_geopolitics", "both", 12, True, ""),
            ("국내 결제망 랜섬웨어 침해 경보", "cyber_attack", None, SeverityLevel.HIGH, "cyber_security", "korea_peninsula", 4, False, "결제 게이트웨이 이상 트래픽 탐지"),
            ("국내 콜레라 감염병 주의 경보", "disease_outbreak", "부산", SeverityLevel.CAUTION, "disease_health", "korea_peninsula", 5, False, "항만 검역 콜레라 환자 확인"),
            ("외환 스왑 유동성 긴급 경보", "market_shock", None, SeverityLevel.CAUTION, "finance_macro", "both", 7, False, "글로벌 달러 유동성 경색 영향"),
            ("무관한 해외 내정 충돌", "border_clash", None, SeverityLevel.HIGH, "war_geopolitics", "global", 3, False, ""),
            ("닷새 전 구형 훈련", "military_exercise", "경기", SeverityLevel.CAUTION, "war_geopolitics", "korea_peninsula", 120, True, ""),
        ]
        for idx, (title, inc_type, region, sev, rdom, theater, hrs, map_el, reason_ko) in enumerate(samples, start=1):
            payload: dict[str, Any] = {"theater": theater, "risk_domain": rdom}
            if reason_ko:
                payload["ai_classification"] = {
                    "is_active_risk": True,
                    "risk_domain": rdom,
                    "theater": theater,
                    "reason_ko": reason_ko,
                }
            rec = SourceRecord(
                source_id="kr-mois-press-rss",
                external_id=f"t15-rec-{idx}",
                url=f"https://www.mois.go.kr/item/{idx}",
                title=title,
                body_or_summary=title,
                published_at=now - timedelta(hours=hrs),
                observed_at=now - timedelta(minutes=idx),
                dedupe_key=f"t15-dedupe-{idx}",
                normalization_status=NormalizationStatus.NORMALIZED,
                processing_status=RecordProcessingStatus.PROCESSED,
                normalized_payload=payload,
            )
            session.add(rec)
            session.flush()
            inc = Incident(
                representative_title=title,
                summary=title,
                incident_type=inc_type,
                region=region,
                report_kind="event",
                map_eligible=map_el,
                severity=sev,
                verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
                status=IncidentStatus.ACTIVE,
                first_observed_at=now - timedelta(hours=hrs),
                last_observed_at=now - timedelta(minutes=idx),
                event_time=now - timedelta(hours=hrs),
                created_at=now - timedelta(minutes=idx),
                updated_at=now - timedelta(minutes=idx),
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
        session.commit()

    settings = Settings(
        environment="testing",
        database_url=f"sqlite:///{tmp_path / 't15.db'}",
        test_database_url=f"sqlite:///{tmp_path / 't15_test.db'}",
    )
    app = create_app(settings)
    app.state.engine = engine
    app.state.session_factory = factory

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            # 1. Default `/` (72h, korea_impact, INFO excluded, event_priority sorted)
            dash = await client.get("/")
            assert dash.status_code == 200
            html = dash.text
            assert 'id="user-scope-control-bar"' in html
            assert 'id="scope-korea-btn"' in html
            assert 'id="scope-global-btn"' in html
            assert 'id="severity-criteria-guide"' in html
            assert 'id="non-geo-domain-cards"' in html
            assert re.search(r"/static/js/dashboard\.js\?v=[0-9a-f]{10}", html)
            assert "경북 산불 대응 2단계" in html
            assert "호르무즈 한국 유조선 위협" in html
            assert "최근 동해 주의 경보" in html
            assert "국내 결제망 랜섬웨어 침해 경보" in html
            assert "결제 게이트웨이 이상 트래픽 탐지" in html
            assert "국내 콜레라 감염병 주의 경보" in html
            assert "외환 스왑 유동성 긴급 경보" in html
            assert "홍보성 기념행사 안내" not in html
            assert "무관한 해외 내정 충돌" not in html
            assert "닷새 전 구형 훈련" not in html
            assert "sources-freshness-tbody" not in html

            # Priority order: HIGH (4h/6h/12h) before CAUTION (2h/5h/7h)
            assert html.index("국내 결제망 랜섬웨어 침해 경보") < html.index("경북 산불 대응 2단계")
            assert html.index("경북 산불 대응 2단계") < html.index("호르무즈 한국 유조선 위협")
            assert html.index("호르무즈 한국 유조선 위협") < html.index("최근 동해 주의 경보")

            # 2. Global scope & Expanded query
            global_resp = await client.get("/?window=72h&scope=global")
            assert global_resp.status_code == 200
            g_html = global_resp.text
            assert "무관한 해외 내정 충돌" in g_html
            assert "호르무즈 한국 유조선 위협" in g_html
            assert "최근 동해 주의 경보" not in g_html

            expanded = await client.get("/?window=7d&scope=all&include_info=true")
            assert expanded.status_code == 200
            exp_html = expanded.text
            assert "홍보성 기념행사 안내" in exp_html
            assert "무관한 해외 내정 충돌" in exp_html
            assert "닷새 전 구형 훈련" in exp_html

            # 3. API query params (`window_hours`, `exclude_info`, `scope`, `sort`)
            api_resp = await client.get(
                "/api/v1/incidents?window_hours=72&exclude_info=true&scope=korea_impact&sort=event_priority"
            )
            assert api_resp.status_code == 200
            titles = [item["representative_title"] for item in api_resp.json()["items"]]
            assert titles == [
                "국내 결제망 랜섬웨어 침해 경보",
                "경북 산불 대응 2단계",
                "호르무즈 한국 유조선 위협",
                "최근 동해 주의 경보",
                "국내 콜레라 감염병 주의 경보",
                "외환 스왑 유동성 긴급 경보",
            ]

            # 4. Separate Admin console `/admin` shows DB overview, STALE legend & t15-v3
            admin = await client.get("/admin")
            assert admin.status_code == 200
            admin_html = admin.text
            assert "운영자 시스템 콘솔" in admin_html
            assert "t19-v1" in admin_html
            assert "STALE" in admin_html
            assert "수집 주기 2~5배 경과" in admin_html
            assert 'id="sources-freshness-tbody"' in admin_html
            assert "행정안전부 (MOIS)" in admin_html


@pytest.mark.anyio
async def test_overseas_kr_wires_map_scope_separation_and_map_layout(
    sqlite_engine_and_factory: Any,
    tmp_path: Path,
) -> None:
    """Verify Korean international wire classification, map scope isolation/promotion, and layout order."""
    from war_alarm.engine.rules import OUT_OF_THEATER_REASON, evaluate_record_severity, has_korea_theater_context

    now = utc_now()
    normalizer = RecordNormalizer()

    # 1. Korean-language international wires mentioning 한국시간 / 러시아 국방부 / 사우디
    assert has_korea_theater_context("러시아 국방부 '드론 요격' (한국시간)") is False
    assert has_korea_theater_context("사우디 국방부, 미사일 방공망 가동 (한국 시각 14일)") is False

    intl_kr_src = SimpleNamespace(
        id="kr-yonhap-intl-rss",
        is_official=False,
        default_region=None,
        config_json={"theater": "global", "risk_domain": "war_geopolitics"},
    )
    rec_russia = SimpleNamespace(
        id=9001,
        source_id="kr-yonhap-intl-rss",
        title="모스크바 인근 대규모 드론 공습 발생…러시아 국방부 대응 (한국시간)",
        body_or_summary="러시아 국방부는 14일(한국시간) 모스크바 인근에서 드론 공습이 발생했다고 밝혔다.",
        url="https://www.yna.co.kr/view/intl-ru-1",
        published_at=now - timedelta(minutes=20),
        observed_at=now,
    )
    cand_russia = normalizer.normalize(rec_russia, source=intl_kr_src, now=now)
    assert cand_russia.primary_region == "모스크바"
    assert cand_russia.theater == "global"
    assert cand_russia.map_eligible is True

    rec_saudi = SimpleNamespace(
        id=9002,
        source_id="kr-yonhap-intl-rss",
        title="사우디 리야드 석유시설 미사일 피격",
        body_or_summary="사우디 국방부는 리야드 인근에서 미사일 공격이 발생했다고 발표했다.",
        url="https://www.yna.co.kr/view/intl-sa-1",
        published_at=now - timedelta(minutes=15),
        observed_at=now,
    )
    cand_saudi = normalizer.normalize(rec_saudi, source=intl_kr_src, now=now)
    assert cand_saudi.primary_region == "사우디아라비아"
    assert cand_saudi.theater == "global"
    assert cand_saudi.map_eligible is True

    sev_saudi, _, sev_reason = evaluate_record_severity(
        cand_saudi.content_text,
        base_incident_type=cand_saudi.incident_type,
        source_id="kr-yonhap-intl-rss",
        regions=cand_saudi.regions,
    )
    assert sev_saudi == SeverityLevel.INFO
    assert sev_reason == OUT_OF_THEATER_REASON

    # 2. /api/v1/map/incidents scope filtering + INFO recovery + legacy location_unknown promotion
    engine, factory = sqlite_engine_and_factory
    with factory() as session:
        src_dom = Source(
            id="kr-mois-press-rss",
            name="행정안전부",
            url="https://www.mois.go.kr/rss",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            poll_interval_seconds=300,
            is_enabled=True,
            is_official=True,
            created_at=now,
        )
        src_intl = Source(
            id="kr-yonhap-intl-rss",
            name="연합뉴스 국제",
            url="https://www.yna.co.kr/rss/international.xml",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            poll_interval_seconds=300,
            is_enabled=True,
            is_official=False,
            created_at=now,
        )
        session.add_all([src_dom, src_intl])
        session.flush()

        rows = [
            # Domestic Korea map pin
            (
                "kr-mois-press-rss",
                "동해상 북한 탄도미사일 발사",
                "missile",
                "동해",
                SeverityLevel.HIGH,
                True,
                None,
                {"theater": "korea_peninsula"},
            ),
            # Located overseas event downgraded to INFO solely by OUT_OF_THEATER_REASON
            (
                "kr-yonhap-intl-rss",
                "러시아 국방부 '드론 10대 격추' (한국시간)",
                "air_raid",
                "모스크바",
                SeverityLevel.INFO,
                True,
                None,
                {"theater": "both"},
            ),
            # Legacy unlocated overseas event stored with location_unknown -> promoted in global map
            (
                "kr-yonhap-intl-rss",
                "사우디 리야드 석유시설 미사일 피격",
                "missile",
                None,
                SeverityLevel.HIGH,
                False,
                "location_unknown",
                {"theater": "korea_peninsula"},
            ),
            # Genuine unlocated overseas event without recognizable country/city
            (
                "kr-yonhap-intl-rss",
                "해외 공해상 미확인 항적 공습 경보",
                "air_raid",
                None,
                SeverityLevel.HIGH,
                False,
                "location_unknown",
                {"theater": "global"},
            ),
        ]
        for idx, (sid, title, itype, reg, sev, map_el, excl, payload) in enumerate(rows, start=101):
            rec = SourceRecord(
                source_id=sid,
                external_id=f"map-scope-{idx}",
                url=f"https://example.org/map-scope/{idx}",
                title=title,
                body_or_summary=title,
                published_at=now - timedelta(hours=1),
                observed_at=now - timedelta(minutes=idx),
                dedupe_key=f"map-scope-dk-{idx}",
                normalization_status=NormalizationStatus.NORMALIZED,
                processing_status=RecordProcessingStatus.PROCESSED,
                normalized_payload=payload,
            )
            session.add(rec)
            session.flush()
            inc = Incident(
                representative_title=title,
                summary=title,
                incident_type=itype,
                region=reg,
                report_kind="event",
                map_eligible=map_el,
                map_exclusion_reason=excl,
                severity=sev,
                verification_status=VerificationStatus.SINGLE_SOURCE,
                status=IncidentStatus.ACTIVE,
                first_observed_at=now - timedelta(hours=1),
                last_observed_at=now - timedelta(minutes=idx),
                event_time=now - timedelta(hours=1),
                created_at=now - timedelta(minutes=idx),
                updated_at=now - timedelta(minutes=idx),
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
        session.commit()

    settings = Settings(
        environment="testing",
        database_url=f"sqlite:///{tmp_path / 't15_map_scope.db'}",
        test_database_url=f"sqlite:///{tmp_path / 't15_map_scope_test.db'}",
    )
    app = create_app(settings)
    app.state.engine = engine
    app.state.session_factory = factory

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            kr_map = await client.get("/api/v1/map/incidents?days=3&scope=korea_impact")
            assert kr_map.status_code == 200
            kr_data = kr_map.json()
            assert [item["region"] for item in kr_data["incidents"]] == ["동해"]
            assert kr_data["unlocated_events"] == []

            gl_map = await client.get("/api/v1/map/incidents?days=3&scope=global")
            assert gl_map.status_code == 200
            gl_data = gl_map.json()
            gl_regions = {item["region"]: (item["latitude"], item["longitude"]) for item in gl_data["incidents"]}
            assert "모스크바" in gl_regions
            assert "사우디아라비아" in gl_regions
            assert gl_regions["사우디아라비아"] == (24.7136, 46.6753)
            assert "동해" not in gl_regions
            unloc_titles = [u["title"] for u in gl_data["unlocated_events"]]
            assert unloc_titles == ["해외 공해상 미확인 항적 공습 경보"]

            dash_resp = await client.get("/?scope=global")
            assert dash_resp.status_code == 200
            html = dash_resp.text
            assert 'id="unlocated-map-overlay-toggle-btn"' not in html
            assert "computeUnlocatedStagingCoords" not in html
            assert (
                html.index('id="user-scope-control-bar"')
                < html.index('id="situation-map"')
                < html.index('id="risk-indicator-board"')
            )


@pytest.mark.anyio
async def test_oversized_mois_rss_location_extraction_safety_score_domain_filter_and_hover_tooltip(
    sqlite_engine_and_factory: Any,
    tmp_path: Path,
) -> None:
    """Verify 6 production fixes: MOIS XML feed truncation, location extraction & recalculation,
    safety score & 7d baseline, region/domain filtering on /api/v1/incidents, and marker hover tooltip.
    """
    import httpx

    from war_alarm.collector.base import CollectorTarget
    from war_alarm.collector.http_client import SafeHTTPFetcher
    from war_alarm.collector.rss_adapter import RSSCollectorAdapter
    from war_alarm.db.repositories import recalculate_map_eligibility

    # 1. Problem 3: Oversized MOIS RSS feed (>max_bytes) closes safely at last </item> instead of failing
    items_xml = "".join(
        f"<item><title>MOIS Notice {i}</title><link>https://www.mois.go.kr/n/{i}</link>"
        f"<pubDate>Fri, 20 Nov 2026 12:00:00 +0000</pubDate></item>"
        for i in range(60)
    )
    large_rss = (
        f'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>MOIS</title>{items_xml}</channel></rss>'
    ).encode("utf-8")
    assert len(large_rss) > 4096

    def mois_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code=200, content=large_rss)

    mois_adapter = RSSCollectorAdapter(
        http_fetcher=SafeHTTPFetcher(transport=httpx.MockTransport(mois_handler))
    )
    mois_res = mois_adapter.collect(
        CollectorTarget(
            source_id="kr-mois-press-rss",
            url="https://www.mois.go.kr/gpms/view/jsp/rss/rss.jsp?ctxCd=1012",
            max_response_bytes=4096,
        )
    )
    assert mois_res.ok is True
    assert len(mois_res.records) >= 10

    # 2. Problem 1: Municipal, DPRK nuclear complex, and overseas crisis locations extract deterministically
    now = utc_now()
    normalizer = RecordNormalizer()
    dom_src = SimpleNamespace(
        id="kr-yonhap-society-rss",
        is_official=False,
        default_region=None,
        config_json={"theater": "korea_peninsula", "risk_domain": "disaster_safety"},
    )
    c_sejong = normalizer.normalize(
        SimpleNamespace(
            id=9101,
            source_id="kr-yonhap-society-rss",
            title="경부선 소정리역서 화물열차 5량 탈선…대설주의보 속 운행 중지",
            body_or_summary="충청권 대설주의보와 경부선 소정리역 선로 사고가 발생했다.",
            url="https://www.yna.co.kr/view/9101",
            published_at=now - timedelta(minutes=10),
            observed_at=now,
        ),
        source=dom_src,
        now=now,
    )
    assert c_sejong.primary_region == "세종"
    assert c_sejong.map_eligible is True

    c_chungnam = normalizer.normalize(
        SimpleNamespace(
            id=9102,
            source_id="kr-yonhap-society-rss",
            title="보령시·서천에 대설주의보",
            body_or_summary="기상청은 보령시와 서천군 일대에 대설주의보를 발효했다.",
            url="https://www.yna.co.kr/view/9102",
            published_at=now - timedelta(minutes=10),
            observed_at=now,
        ),
        source=dom_src,
        now=now,
    )
    assert c_chungnam.primary_region == "충남"
    assert c_chungnam.map_eligible is True

    c_poland = normalizer.normalize(
        SimpleNamespace(
            id=9103,
            source_id="kr-yonhap-intl-rss",
            title='폴란드 "러 미사일 영공 넘어와 추락…의도적 도발"',
            body_or_summary="폴란드 동부 지역에 러시아 미사일이 추락했다.",
            url="https://www.yna.co.kr/view/9103",
            published_at=now - timedelta(minutes=10),
            observed_at=now,
        ),
        source=SimpleNamespace(
            id="kr-yonhap-intl-rss",
            is_official=False,
            default_region=None,
            config_json={"theater": "global", "risk_domain": "war_geopolitics"},
        ),
        now=now,
    )
    assert c_poland.primary_region == "바르샤바"
    assert c_poland.theater == "global"
    assert c_poland.map_eligible is True

    c_qeshm = normalizer.normalize(
        SimpleNamespace(
            id=9104,
            source_id="kr-yonhap-intl-rss",
            title="호르무즈 게슘섬 상공 공습경보 발령·폭발음…이란 매체 보도",
            body_or_summary="호르무즈 인근 게슘섬 상공에서 공습경보가 발령되고 폭발음이 들렸다.",
            url="https://www.yna.co.kr/view/9104",
            published_at=now - timedelta(minutes=10),
            observed_at=now,
        ),
        source=SimpleNamespace(
            id="kr-yonhap-intl-rss",
            is_official=False,
            default_region=None,
            config_json={"theater": "global", "risk_domain": "war_geopolitics"},
        ),
        now=now,
    )
    assert c_qeshm.primary_region == "호르무즈 해협"
    assert c_qeshm.map_eligible is True

    # 3. Legacy DB recalculation + Safety Score KPI + Region/Domain Filters + Hover Tooltip
    engine, factory = sqlite_engine_and_factory
    with factory() as session:
        src_dom = Source(
            id="kr-mois-press-rss",
            name="행정안전부",
            url="https://www.mois.go.kr/rss",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            poll_interval_seconds=300,
            is_enabled=True,
            is_official=True,
            created_at=now,
        )
        src_intl = Source(
            id="kr-yonhap-intl-rss",
            name="연합뉴스 국제",
            url="https://www.yna.co.kr/rss/international.xml",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            poll_interval_seconds=300,
            is_enabled=True,
            is_official=False,
            created_at=now,
        )
        session.add_all([src_dom, src_intl])
        session.flush()

        # Legacy incident missing region despite AI event_location="Los Angeles"
        rec_la = SourceRecord(
            source_id="kr-yonhap-intl-rss",
            external_id="legacy-la-1",
            url="https://example.org/legacy/la-1",
            title="美 LA 도심 가까이서 규모 4.2 지진…대설주의보 속 대피",
            body_or_summary="미국 로스앤젤레스 도심 인근에서 지진 발생으로 긴급재난문자가 발송됐다.",
            published_at=now - timedelta(hours=2),
            observed_at=now,
            dedupe_key="legacy-la-dk-1",
            normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED,
            normalized_payload={
                "theater": "global",
                "risk_domain": "disaster_safety",
                "ai_classification": {
                    "id": 1,
                    "is_active_risk": True,
                    "exclude_reason": "none",
                    "report_kind": "event",
                    "risk_domain": "disaster_safety",
                    "incident_type": "natural_disaster",
                    "theater": "global",
                    "event_location": "Los Angeles",
                    "location_role": "occurred_at",
                    "severity_hint": "caution",
                    "market_relevance": "none",
                    "affected_sectors": [],
                    "reason_ko": "로스앤젤레스 지진",
                },
            },
        )
        rec_cyber = SourceRecord(
            source_id="kr-mois-press-rss",
            external_id="cyber-gg-1",
            url="https://example.org/legacy/cyber-gg-1",
            title="평택 주요 방산 협력사 랜섬웨어 침해 경보",
            body_or_summary="평택 소재 협력사 전산망에서 랜섬웨어 사이버 공격이 탐지됐다.",
            published_at=now - timedelta(hours=1),
            observed_at=now,
            dedupe_key="cyber-gg-dk-1",
            normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED,
            normalized_payload={"theater": "korea_peninsula", "risk_domain": "cyber_security"},
        )
        rec_info_routine = SourceRecord(
            source_id="kr-mois-press-rss",
            external_id="info-routine-1",
            url="https://example.org/legacy/info-routine-1",
            title="일반 행정 안전 캠페인 안내",
            body_or_summary="정기 홍보 안내 보도자료",
            published_at=now - timedelta(hours=3),
            observed_at=now,
            dedupe_key="info-routine-dk-1",
            normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED,
            normalized_payload={"theater": "korea_peninsula", "risk_domain": "war_geopolitics"},
        )
        session.add_all([rec_la, rec_cyber, rec_info_routine])
        session.flush()

        inc_la = Incident(
            representative_title=rec_la.title,
            summary=rec_la.body_or_summary,
            incident_type="natural_disaster",
            region=None,
            report_kind="event",
            map_eligible=False,
            map_exclusion_reason="location_unknown",
            severity=SeverityLevel.INFO,
            verification_status=VerificationStatus.SINGLE_SOURCE,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now - timedelta(hours=2),
            last_observed_at=now - timedelta(hours=2),
            event_time=now - timedelta(hours=2),
            created_at=now - timedelta(hours=2),
            updated_at=now - timedelta(hours=2),
        )
        inc_cyber = Incident(
            representative_title=rec_cyber.title,
            summary=rec_cyber.body_or_summary,
            incident_type="cyber_attack",
            region="평택",
            report_kind="event",
            map_eligible=False,
            severity=SeverityLevel.HIGH,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now - timedelta(hours=1),
            last_observed_at=now - timedelta(hours=1),
            event_time=now - timedelta(hours=1),
            created_at=now - timedelta(hours=1),
            updated_at=now - timedelta(hours=1),
        )
        inc_info = Incident(
            representative_title=rec_info_routine.title,
            summary=rec_info_routine.body_or_summary,
            incident_type="general_alert",
            region=None,
            report_kind="other",
            map_eligible=False,
            severity=SeverityLevel.INFO,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now - timedelta(hours=3),
            last_observed_at=now - timedelta(hours=3),
            event_time=now - timedelta(hours=3),
            created_at=now - timedelta(hours=3),
            updated_at=now - timedelta(hours=3),
        )
        session.add_all([inc_la, inc_cyber, inc_info])
        session.flush()
        session.add_all(
            [
                IncidentSource(incident_id=inc_la.id, source_record_id=rec_la.id, link_reason="initial", linked_at=now),
                IncidentSource(incident_id=inc_cyber.id, source_record_id=rec_cyber.id, link_reason="initial", linked_at=now),
                IncidentSource(incident_id=inc_info.id, source_record_id=rec_info_routine.id, link_reason="initial", linked_at=now),
            ]
        )
        session.commit()

        recalc = recalculate_map_eligibility(session)
        assert recalc["map_eligible"] >= 1
        session.commit()
        session.refresh(inc_la)
        assert inc_la.region == "로스앤젤레스"
        assert inc_la.map_eligible is True

    settings = Settings(
        environment="testing",
        database_url=f"sqlite:///{tmp_path / 't15_6fixes.db'}",
        test_database_url=f"sqlite:///{tmp_path / 't15_6fixes_test.db'}",
    )
    app = create_app(settings)
    app.state.engine = engine
    app.state.session_factory = factory

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            # Parent province filter "경기" finds "평택" cyber incident; domain filter finds cyber_hacking
            by_prov = await client.get("/api/v1/incidents?scope=korea_impact&exclude_info=true&region=경기")
            assert by_prov.status_code == 200
            assert len(by_prov.json()["items"]) == 1
            assert by_prov.json()["items"][0]["region"] == "평택"

            by_dom = await client.get("/api/v1/incidents?scope=korea_impact&exclude_info=true&domain=cyber_hacking")
            assert by_dom.status_code == 200
            assert len(by_dom.json()["items"]) == 1
            assert by_dom.json()["items"][0]["incident_type"] == "cyber_attack"

            # Global Live Incidents recovers OUT_OF_THEATER_REASON INFO incident & supports alias "LA"
            gl_search = await client.get("/api/v1/incidents?scope=global&exclude_info=true&region=LA")
            assert gl_search.status_code == 200
            assert len(gl_search.json()["items"]) == 1
            assert gl_search.json()["items"][0]["region"] == "로스앤젤레스"
            assert gl_search.json()["items"][0]["severity"] == "caution"

            # Dashboard renders Safety Score card, 7-day average comparison, #filter-domain, and hover article tooltip
            dash = await client.get("/")
            assert dash.status_code == 200
            html = dash.text
            assert 'id="safety-score-kpi-tile"' in html
            assert "체감 안전 점수" in html
            assert "7일 누적 평균" in html
            assert "전체 수집(INFO 포함) 2건 중 일반·주의 이하 50.0%" in html
            assert 'id="filter-domain"' in html
            assert "buildMarkerHoverTooltipHtml" in html
            assert "classifyRiskDomainJs(inc)" in html
            assert "resolveDomainLabel" not in html
            assert 'id="nav-dashboard-link" class="nav-pill is-active"' in html
            assert 'id="nav-admin-link" class="nav-pill nav-pill-cta "' in html
            assert 'class="crisis-marker-dot \' + dotClass + \'">\'' in html

            map_resp = await client.get("/api/v1/map/incidents?days=7&scope=global")
            assert map_resp.status_code == 200
            map_items = map_resp.json()["incidents"]
            la_item = next(it for it in map_items if it["region"] == "로스앤젤레스")
            assert la_item["incident_type"] == "natural_disaster"
            assert la_item["risk_domain"] == "disaster_safety"

            admin_resp = await client.get("/admin")
            assert admin_resp.status_code == 200
            admin_html = admin_resp.text
            assert 'id="nav-dashboard-link" class="nav-pill "' in admin_html
            assert 'id="nav-admin-link" class="nav-pill nav-pill-cta is-active"' in admin_html

            # When verified_count == 0 (global scope has only single_source LA event), verified-rate tile is hidden
            dash_global = await client.get("/?scope=global")
            assert dash_global.status_code == 200
            assert 'id="verified-rate-kpi-tile"' not in dash_global.text
            assert 'id="verified-rate-kpi-tile"' in html


def test_per_source_max_response_bytes_override_and_overseas_both_theater_filter(
    sqlite_engine_and_factory: Any,
) -> None:
    """Verify per-source max_response_bytes override for MOIS and overseas 'both' exclusion on Korea scope."""
    from war_alarm.collector.service import _resolve_max_response_bytes
    from war_alarm.db.repositories import _resolve_effective_incident_theater

    default_limit = 2 * 1024 * 1024
    assert _resolve_max_response_bytes(None, default_limit) == default_limit
    assert _resolve_max_response_bytes({"max_response_bytes": 8 * 1024 * 1024}, default_limit) == 8 * 1024 * 1024
    assert _resolve_max_response_bytes({"max_response_bytes": 999 * 1024 * 1024}, default_limit) == 16 * 1024 * 1024
    assert _resolve_max_response_bytes({"max_response_bytes": True}, default_limit) == default_limit

    # Overseas strategic region with 'both' and NO Korea context resolves to 'global'
    assert (
        _resolve_effective_incident_theater(
            "both",
            "호르무즈 해협",
            title="Iran warns Bahrain monarchy its survival is at risk",
            summary="Regional military tension in the Gulf.",
            source_ids=("us-stripes-pacific-rss",),
        )
        == "global"
    )
    # Overseas incident WITH explicit Korea context stays 'both'
    assert (
        _resolve_effective_incident_theater(
            "both",
            "호르무즈 해협",
            title="호르무즈 해협 한국 유조선 안전 항해 위협",
            summary="해수부와 외교부가 긴급 대응에 나섰다.",
            source_ids=("kr-yonhap-intl-rss",),
        )
        == "both"
    )


@pytest.mark.anyio
async def test_notification_preferences_api_filtering_low_tier_and_moui_false_positive(
    sqlite_engine_and_factory: Any,
    tmp_path: Path,
) -> None:
    """Verify notification preferences API/matching, LOW tier visibility, and '규모의' non-drill fix."""
    from war_alarm.db.repositories import (
        matches_notification_preferences,
        recalculate_map_eligibility,
        upsert_notification_preferences,
    )
    from war_alarm.engine.rules import evaluate_record_severity

    # 1. '규모의' must NOT match '모의' drill keyword
    sev_budget, _, _ = evaluate_record_severity(
        "거제시, 내년 예산안 1조4천152억 규모 편성\n1조4천억원 규모의 예산안이 의회를 통과했다.",
        base_incident_type="general_alert",
    )
    assert sev_budget == SeverityLevel.INFO

    engine, factory = sqlite_engine_and_factory
    now = utc_now()
    with factory() as session:
        src = Source(
            id="kr-yonhap-society-rss",
            name="연합뉴스 사회",
            url="https://www.yna.co.kr/rss/society.xml",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            poll_interval_seconds=180,
            is_enabled=True,
            is_official=False,
            created_at=now,
        )
        session.add(src)
        session.flush()
        rec_acc = SourceRecord(
            source_id="kr-yonhap-society-rss",
            external_id="acc-low-1",
            url="https://example.org/acc-low-1",
            title="공사현장 50대 근로자 추락사",
            body_or_summary="작업 중 추락 사고가 발생했다.",
            published_at=now - timedelta(minutes=20),
            observed_at=now,
            dedupe_key="acc-low-dk-1",
            normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED,
            normalized_payload={
                "theater": "korea_peninsula",
                "risk_domain": "irrelevant",
                "ai_classification": {
                    "id": 1,
                    "is_active_risk": False,
                    "exclude_reason": "individual_accident",
                    "report_kind": "other",
                    "risk_domain": "irrelevant",
                    "incident_type": "general_alert",
                    "theater": "korea_peninsula",
                    "severity_hint": "info",
                    "reason_ko": "개별 산재 사고",
                },
            },
        )
        session.add(rec_acc)
        session.flush()
        inc_acc = Incident(
            representative_title=rec_acc.title,
            summary=rec_acc.body_or_summary,
            incident_type="major_fire",
            region="서울",
            report_kind="event",
            map_eligible=True,
            severity=SeverityLevel.CAUTION,
            verification_status=VerificationStatus.SINGLE_SOURCE,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now - timedelta(minutes=20),
            last_observed_at=now - timedelta(minutes=20),
            event_time=now - timedelta(minutes=20),
            created_at=now - timedelta(minutes=20),
            updated_at=now - timedelta(minutes=20),
        )
        session.add(inc_acc)
        session.flush()
        session.add(
            IncidentSource(
                incident_id=inc_acc.id,
                source_record_id=rec_acc.id,
                link_reason="initial",
                linked_at=now,
            )
        )
        session.commit()

        # Recalculate downgrades legacy CAUTION accident -> LOW
        recalculate_map_eligibility(session)
        session.commit()
        session.refresh(inc_acc)
        assert inc_acc.severity == SeverityLevel.LOW
        assert inc_acc.map_eligible is False

        # Notification preference matching logic
        prefs = upsert_notification_preferences(
            session,
            enabled=True,
            scope="korea_impact",
            min_severity="high",
            allowed_domains=["war_military", "cyber_hacking"],
            muted_keywords=["대설주의보", "예산안"],
            allow_single_source_high=True,
        )
        session.commit()
        assert matches_notification_preferences(
            prefs,
            severity=SeverityLevel.HIGH,
            risk_domain="war_geopolitics",
            incident_type="missile",
            theater="korea_peninsula",
            region="동해",
            title="동해상 미사일 발사 포착",
        )[0] is True
        assert matches_notification_preferences(
            prefs,
            severity=SeverityLevel.CAUTION,
            risk_domain="war_geopolitics",
            incident_type="missile",
            theater="korea_peninsula",
            region="동해",
            title="동해상 주의 경보",
        )[0] is False
        assert matches_notification_preferences(
            prefs,
            severity=SeverityLevel.HIGH,
            risk_domain="war_geopolitics",
            incident_type="missile",
            theater="global",
            region="모스크바",
            title="모스크바 미사일 타격",
        )[0] is False
        assert matches_notification_preferences(
            prefs,
            severity=SeverityLevel.HIGH,
            risk_domain="disaster_safety",
            incident_type="major_fire",
            theater="korea_peninsula",
            region="경북",
            title="경북 산불 2단계",
        )[0] is False
        assert matches_notification_preferences(
            prefs,
            severity=SeverityLevel.HIGH,
            risk_domain="war_geopolitics",
            incident_type="missile",
            theater="korea_peninsula",
            region="동해",
            title="대설주의보 속 미사일 훈련",
        )[0] is False

    settings = Settings(
        environment="testing",
        database_url=f"sqlite:///{tmp_path / 't16_prefs.db'}",
        test_database_url=f"sqlite:///{tmp_path / 't16_prefs_test.db'}",
        admin_password="t19-test-pass",
    )
    admin_auth = ("operator", "t19-test-pass")
    app = create_app(settings)
    app.state.engine = engine
    app.state.session_factory = factory

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            # Default `/` hides LOW accident and isolates alert preferences to `/admin`
            dash_default = await client.get("/")
            assert dash_default.status_code == 200
            assert 'id="toggle-include-low-btn"' in dash_default.text
            assert 'id="alert-preferences-drawer"' not in dash_default.text
            assert "공사현장 50대 근로자 추락사" not in dash_default.text

            admin_prefs_page = await client.get("/admin", auth=admin_auth)
            assert admin_prefs_page.status_code == 200
            assert 'id="alert-preferences-drawer"' in admin_prefs_page.text
            assert 'id="alert-preferences-form"' in admin_prefs_page.text

            dash_with_low = await client.get("/?include_low=true")
            assert dash_with_low.status_code == 200
            assert "공사현장 50대 근로자 추락사" in dash_with_low.text

            # Notification Preferences GET & PUT API
            put_resp = await client.put(
                "/api/v1/alerts/preferences",
                auth=admin_auth,
                json={
                    "enabled": True,
                    "scope": "korea_impact",
                    "min_severity": "critical",
                    "allowed_domains": ["war_military"],
                    "muted_keywords": ["대설주의보"],
                    "allow_single_source_high": False,
                },
            )
            assert put_resp.status_code == 200
            saved = put_resp.json()
            assert saved["scope"] == "korea_impact"
            assert saved["min_severity"] == "critical"
            assert saved["allowed_domains"] == ["war_military"]
            assert saved["muted_keywords"] == ["대설주의보"]

            get_resp = await client.get("/api/v1/alerts/preferences")
            assert get_resp.status_code == 200
            assert get_resp.json()["min_severity"] == "critical"

    # Discord multi-channel topic routing check
    from war_alarm.engine.service import resolve_discord_topic_channel
    from war_alarm.notifier.worker import build_adapters_from_settings

    topic_settings = Settings(
        environment="testing",
        database_url=f"sqlite:///{tmp_path / 't16_topics.db'}",
        test_database_url=f"sqlite:///{tmp_path / 't16_topics_test.db'}",
        alert_channels=["discord"],
        discord_webhook_url="https://discord.com/api/webhooks/1/default",
        discord_korea_security_webhook_url="https://discord.com/api/webhooks/2/korea",
        discord_disaster_webhook_url="https://discord.com/api/webhooks/3/disaster",
        discord_hybrid_webhook_url="https://discord.com/api/webhooks/4/hybrid",
        discord_global_webhook_url="https://discord.com/api/webhooks/5/global",
    )
    adapters = build_adapters_from_settings(topic_settings)
    assert set(adapters.keys()) >= {
        "discord",
        "discord:korea_security",
        "discord:disaster",
        "discord:hybrid",
        "discord:global",
    }
    assert (
        resolve_discord_topic_channel(
            topic_settings,
            incident_type="missile",
            risk_domain="war_geopolitics",
            theater="korea_peninsula",
            region="동해",
            title="동해상 탄도미사일 발사",
            summary="합참 발표",
        )
        == "discord:korea_security"
    )
    assert (
        resolve_discord_topic_channel(
            topic_settings,
            incident_type="major_fire",
            risk_domain="disaster_safety",
            theater="korea_peninsula",
            region="경북",
            title="경북 산불 대응 2단계",
            summary="주민 대피",
        )
        == "discord:disaster"
    )
    assert (
        resolve_discord_topic_channel(
            topic_settings,
            incident_type="cyber_attack",
            risk_domain="cyber_security",
            theater="korea_peninsula",
            region="서울",
            title="국내 금융권 랜섬웨어 침해",
            summary="KISA 공지",
        )
        == "discord:hybrid"
    )
    assert (
        resolve_discord_topic_channel(
            topic_settings,
            incident_type="missile",
            risk_domain="war_geopolitics",
            theater="global",
            region="모스크바",
            title="Ukraine strikes refinery",
            summary="Global strike",
        )
        == "discord:global"
    )


@pytest.mark.anyio
async def test_per_channel_preferences_security_headers_and_svg_header(
    sqlite_engine_and_factory: Any,
    tmp_path: Path,
) -> None:
    """Verify per-channel notification overrides, HTTP security headers, and SVG header icon."""
    from httpx import ASGITransport, AsyncClient
    from war_alarm.api.app import create_app
    from war_alarm.config import Settings
    from war_alarm.db.repositories import (
        get_all_notification_preferences,
        get_notification_preferences,
        normalize_preference_channel,
        upsert_notification_preferences,
    )
    from war_alarm.db.session import session_scope

    engine, session_factory = sqlite_engine_and_factory
    settings = Settings(
        environment="testing",
        database_url=f"sqlite:///{tmp_path / 'per_channel_prefs.db'}",
        test_database_url=f"sqlite:///{tmp_path / 'per_channel_prefs_test.db'}",
        alert_channels=["discord"],
        admin_password="t19-test-pass",
    )
    admin_auth = ("operator", "t19-test-pass")
    assert normalize_preference_channel("discord:korea_security") == "korea_security"
    assert normalize_preference_channel("discord") == "default"
    assert normalize_preference_channel("discord:unknown") == "default"

    with session_scope(session_factory) as session:
        upsert_notification_preferences(
            session,
            channel_id="default",
            enabled=True,
            scope="all",
            min_severity="high",
            allowed_domains=[],
            muted_keywords=[],
            allow_single_source_high=False,
        )
        # Before customization, 'korea_security' inherits 'default'
        ks_inherited = get_notification_preferences(session, channel_id="korea_security")
        assert ks_inherited["id"] == "korea_security"
        assert ks_inherited["min_severity"] == "high"

        # Customize 'global' to disable it and require 'critical'
        upsert_notification_preferences(
            session,
            channel_id="global",
            enabled=False,
            scope="global",
            min_severity="critical",
            allowed_domains=["war_military"],
            muted_keywords=["drill"],
            allow_single_source_high=True,
        )
        all_prefs = get_all_notification_preferences(session)
        assert all_prefs["default"]["is_custom"] is True
        assert all_prefs["korea_security"]["is_custom"] is False
        assert all_prefs["korea_security"]["min_severity"] == "high"
        assert all_prefs["global"]["is_custom"] is True
        assert all_prefs["global"]["enabled"] is False
        assert all_prefs["global"]["min_severity"] == "critical"

    app = create_app(settings)
    app.state.engine = engine
    app.state.session_factory = session_factory

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        put_resp = await client.put(
            "/api/v1/alerts/preferences",
            auth=admin_auth,
            json={
                "channel": "disaster",
                "enabled": True,
                "scope": "korea_impact",
                "min_severity": "caution",
                "allowed_domains": ["natural_disaster", "fire_explosion"],
                "muted_keywords": ["대설주의보"],
                "allow_single_source_high": True,
            },
        )
        assert put_resp.status_code == 200
        put_json = put_resp.json()
        assert put_json["id"] == "disaster"
        assert put_json["scope"] == "korea_impact"
        assert put_json["min_severity"] == "caution"
        assert put_json["channel_preferences"]["disaster"]["is_custom"] is True
        assert put_json["channel_preferences"]["global"]["enabled"] is False
        assert put_json["channel_preferences"]["korea_security"]["is_custom"] is False

        get_disaster = await client.get("/api/v1/alerts/preferences?channel=disaster")
        assert get_disaster.status_code == 200
        assert get_disaster.json()["allowed_domains"] == ["natural_disaster", "fire_explosion"]

        admin_resp = await client.get("/admin", auth=admin_auth)
        assert admin_resp.status_code == 200
        assert 'id="pref-channel"' in admin_resp.text
        assert 'id="alert-channel-prefs-data"' in admin_resp.text
        assert "🚨 WAR-ALARM" not in admin_resp.text
        assert "<svg" in admin_resp.text

        # Security headers verification
        assert admin_resp.headers.get("x-content-type-options") == "nosniff"
        assert admin_resp.headers.get("x-frame-options") == "DENY"
        assert admin_resp.headers.get("referrer-policy") == "strict-origin-when-cross-origin"
        assert "default-src 'self'" in (admin_resp.headers.get("content-security-policy") or "")


def test_localized_fire_caution_cap_and_actor_fire_rescue_info_exclusion() -> None:
    """Verify localized building fires cap at CAUTION and actor rescue anecdotes drop to INFO."""
    from types import SimpleNamespace
    from war_alarm.domain.enums import SeverityLevel, VerificationStatus
    from war_alarm.engine.evaluator import RuleEvaluator
    from war_alarm.engine.rules import evaluate_record_severity
    from war_alarm.pipeline.normalizer import RecordNormalizer, is_non_security_lifestyle_article

    normalizer = RecordNormalizer()
    evaluator = RuleEvaluator()
    now = utc_now()

    # 1. Actor stopping wildfire (human-interest anecdote) -> INFO + non_security_lifestyle
    actor_title = "외투 타들어 가는데…촬영 간 김민, 몸 던져 ‘고성 대형 산불’ 막았다"
    actor_body = (
        "배우 김민이 강원도 고성에서 넷플릭스 시리즈 ‘혼: 삼각의 시간’ 촬영을 마치고 "
        "숙소로 이동하던 중 산불 현장을 발견해 초기 진화로 대형 피해를 막아냈다."
    )
    assert is_non_security_lifestyle_article(actor_title, actor_body) is True
    actor_sev, _, _ = evaluate_record_severity(
        f"{actor_title}\n{actor_body}",
        base_incident_type="major_fire",
        source_id="kr-donga-national-rss",
    )
    assert actor_sev == SeverityLevel.INFO

    actor_rec = SimpleNamespace(
        id=9001,
        source_id="kr-donga-national-rss",
        title=actor_title,
        body_or_summary=actor_body,
        published_at=now,
        observed_at=now,
        url="https://www.donga.com/news/Society/article/all/20261121/9001/1",
    )
    actor_cand = normalizer.normalize(actor_rec)
    assert actor_cand.map_eligible is False
    assert actor_cand.map_exclusion_reason == "non_security_lifestyle"

    # Even if stale AI metadata marked active risk, evaluator preserves INFO
    actor_cand_stale_ai = actor_cand.model_copy(
        update={
            "ai_classification": {
                "is_active_risk": True,
                "exclude_reason": "none",
                "risk_domain": "disaster_safety",
                "severity_hint": "caution",
            }
        }
    )
    actor_eval = evaluator.evaluate(
        incident_id=1,
        records=[actor_cand_stale_ai],
        sources={"kr-donga-national-rss": SimpleNamespace(is_official=False)},
        now=now,
    )
    assert actor_eval.severity == SeverityLevel.INFO

    # 2. Localized villa fire with injuries -> capped at CAUTION even if AI hints high
    villa_title = "정읍 빌라서 불…중상 1명·경상 8명"
    villa_body = "20일 오후 9시 52분께 전북 정읍시 시기동의 한 빌라에서 불이 났다."
    villa_rec = SimpleNamespace(
        id=9002,
        source_id="kr-yonhap-society-rss",
        title=villa_title,
        body_or_summary=villa_body,
        published_at=now,
        observed_at=now,
        url="https://www.yna.co.kr/view/AKR202611219002",
    )
    villa_cand = normalizer.normalize(villa_rec).model_copy(
        update={
            "incident_type": "major_fire",
            "risk_domain": "disaster_safety",
            "ai_classification": {
                "is_active_risk": True,
                "exclude_reason": "none",
                "risk_domain": "disaster_safety",
                "incident_type": "major_fire",
                "severity_hint": "high",
            },
        }
    )
    villa_eval = evaluator.evaluate(
        incident_id=2,
        records=[villa_cand],
        sources={"kr-yonhap-society-rss": SimpleNamespace(is_official=False)},
        now=now,
    )
    assert villa_eval.severity == SeverityLevel.CAUTION

    # 3. Genuine escalated wildfire (대응 2단계) still evaluates as HIGH
    wildfire_rec = SimpleNamespace(
        id=9003,
        source_id="kr-yonhap-society-rss",
        title="경북 의성 산불 대응 2단계 발령…주민 대피령",
        body_or_summary="소방당국이 산불 대응 2단계를 발령하고 인근 주민 대피를 안내했다.",
        published_at=now,
        observed_at=now,
        url="https://www.yna.co.kr/view/AKR202611219003",
    )
    wildfire_cand = normalizer.normalize(wildfire_rec)
    wf_eval = evaluator.evaluate(
        incident_id=3,
        records=[wildfire_cand],
        sources={"kr-yonhap-society-rss": SimpleNamespace(is_official=False)},
        now=now,
    )
    assert wf_eval.severity == SeverityLevel.CRITICAL or wf_eval.severity == SeverityLevel.HIGH
    assert wf_eval.verification_status == VerificationStatus.SINGLE_SOURCE

    # 4. market_shock, cyber_attack, disease_outbreak with concrete location must be map_eligible
    from war_alarm.pipeline.normalizer import evaluate_map_eligibility

    for inc_type in ("market_shock", "cyber_attack", "disease_outbreak"):
        ok_map, excl_reason = evaluate_map_eligibility(
            incident_type=inc_type,
            primary_region="타이베이",
            dateline_location=None,
            location_role="occurred_at",
            report_kind="event",
            check_age_gate=False,
        )
        assert ok_map is True
        assert excl_reason is None


@pytest.mark.anyio
async def test_free_quantitative_telemetry_signals_collector_and_api(
    sqlite_engine_and_factory: Any,
    tmp_path: Path,
) -> None:
    """Verify zero-key market/ADS-B/seismic/space-weather telemetry signals & /api/v1/status/signals."""
    import httpx
    from httpx import ASGITransport, AsyncClient
    from war_alarm.api.app import create_app
    from war_alarm.config import Settings
    from war_alarm.monitoring.telemetry_signals import (
        clear_telemetry_signal_cache,
        collect_live_telemetry_signals,
    )

    clear_telemetry_signal_cache()

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "BZ=F" in url:
            return httpx.Response(200, json={
                "chart": {"result": [{"meta": {"regularMarketPrice": 106.0}, "indicators": {"quote": [{"close": [100.0, 106.0]}]}}]}
            })
        if "KRW=X" in url:
            return httpx.Response(200, json={
                "chart": {"result": [{"meta": {"regularMarketPrice": 1390.0}, "indicators": {"quote": [{"close": [1380.0, 1390.0]}]}}]}
            })
        if "KS11" in url or "%5EKS11" in url:
            return httpx.Response(200, json={
                "chart": {"result": [{"meta": {"regularMarketPrice": 4800.0}, "indicators": {"quote": [{"close": [4950.0, 4800.0]}]}}]}
            })
        if "opensky-network.org" in url:
            return httpx.Response(200, json={
                "states": [
                    ["71ba01", "KAL123", "South Korea"],
                    ["71ba02", "AAR456", "South Korea"],
                    ["780123", "CCA111", "China"],
                ]
            })
        if "earthquake.usgs.gov" in url:
            return httpx.Response(200, json={
                "features": [
                    {
                        "properties": {"mag": 4.6, "place": "12 km E of Gyeongju, South Korea"},
                        "geometry": {"coordinates": [129.3, 35.8, 10.0]},
                    }
                ]
            })
        if "services.swpc.noaa.gov" in url:
            now_str = utc_now().strftime("%Y-%m-%d %H:%M:%S.000")
            return httpx.Response(200, json=[
                {"product_id": "K05W", "issue_datetime": now_str, "message": "WARNING: Geomagnetic K-index of 5 expected"}
            ])
        if "gicoms.go.kr" in url:
            assert "domain=localhost%3A8001" in url or "domain=localhost:8001" in url
            assert "ogc%3AFilter" in url or "ogc:Filter" in url
            return httpx.Response(200, json={
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "geometry": {
                            "type": "MultiPolygon",
                            "coordinates": [[[[129.0, 34.5], [129.0, 35.0], [129.5, 35.0], [129.5, 34.5], [129.0, 34.5]]]],
                        },
                        "properties": {"map_nm": "100", "ais": 120, "ship_dt": "20261122", "ship_time": "08"},
                    },
                    {
                        "type": "Feature",
                        "geometry": {
                            "type": "MultiPolygon",
                            "coordinates": [[[[126.0, 37.0], [126.0, 37.5], [126.5, 37.5], [126.5, 37.0], [126.0, 37.0]]]],
                        },
                        "properties": {"map_nm": "101", "ais": 230, "ship_dt": "20261122", "ship_time": "08"},
                    },
                ],
            })
        if "opendata.adsb.fi" in url or "api.adsb.lol" in url:
            return httpx.Response(200, json={
                "ac": [
                    {
                        "hex": "ae6492",
                        "flight": "CARD16  ",
                        "r": "19-21064",
                        "t": "H60",
                        "desc": "SIKORSKY UH-60 Black Hawk",
                        "alt_baro": 600,
                        "gs": 120.5,
                        "track": 135.0,
                        "lat": 37.13,
                        "lon": 127.09,
                    },
                    {
                        "hex": "ae9999",
                        "flight": "REACH01 ",
                        "t": "C17",
                        "lat": 51.5,
                        "lon": -0.1,
                    },
                ]
            })
        return httpx.Response(404)

    res = collect_live_telemetry_signals(
        settings=Settings(
            environment="development",
            kodis_api_key="kodis-test-secret",
            kodis_domain="http://localhost:8001",
        ),
        transport=httpx.MockTransport(_mock_handler),
        force_refresh=True,
    )
    assert res["overall_level"] == "high"
    assert res["elevated_count"] >= 4
    by_key = {s["key"]: s for s in res["signals"]}
    assert by_key["brent_crude"]["status"] == "high"
    assert "+6.00%" in (by_key["brent_crude"]["delta_text"] or "")
    assert by_key["kospi"]["status"] == "caution"
    assert by_key["korea_airspace_adsb"]["value_text"] == "3대"
    assert by_key["korea_airspace_adsb"]["status"] == "caution"
    assert by_key["korea_military_adsb"]["value_text"] == "1대 (전세계 2대)"
    assert by_key["usgs_seismic"]["status"] == "high"
    assert by_key["noaa_space_weather"]["status"] == "caution"
    assert by_key["kodis_ocean"]["status"] == "normal"
    assert by_key["kodis_ocean"]["value_text"] == "350척"
    assert res["korea_telemetry"]["military_korea_count"] == 1
    assert res["korea_telemetry"]["military_aircraft"][0]["callsign"] == "CARD16"
    assert res["korea_telemetry"]["vessels"]["coastal_ais_count"] == 350
    assert len(res["korea_telemetry"]["vessels"]["vessel_grids"]) == 2
    assert res["korea_telemetry"]["vessels"]["vessel_grids"][0]["bounds"] == [37.0, 126.0, 37.5, 126.5]
    assert res["korea_telemetry"]["ocean_observation"]["record_time"] is not None
    assert len(res["korea_telemetry"]["earthquakes"]) >= 1
    kr_eq = next(eq for eq in res["korea_telemetry"]["earthquakes"] if eq["in_korea"])
    assert kr_eq["mag"] == 4.6
    assert kr_eq["lat"] == 35.8
    assert kr_eq["lon"] == 129.3

    # Verify dry-weather warning + advisory classifies as LOW & disaster_safety (never war_geopolitics)
    from types import SimpleNamespace
    from war_alarm.domain.enums import SeverityLevel
    from war_alarm.engine.rules import evaluate_record_severity
    from war_alarm.pipeline.normalizer import RecordNormalizer
    from war_alarm.web.router import classify_risk_domain

    dry_title = "고성평지 등 강원 3곳 건조경보…태백 등 16곳 건조주의보 유지"
    dry_body = "기상청은 21일 오후 4시를 기해 강원도 고성평지·속초평지·속초산지에 건조경보를 발효한다고 밝혔다."
    dry_sev, _, _ = evaluate_record_severity(
        f"{dry_title}\n{dry_body}",
        base_incident_type="natural_disaster",
        source_id="kr-yonhap-society-rss",
        regions=["강원 고성"],
    )
    assert dry_sev == SeverityLevel.LOW

    dry_cand = RecordNormalizer().normalize(
        SimpleNamespace(
            id=9901,
            source_id="kr-yonhap-society-rss",
            title=dry_title,
            body_or_summary=dry_body,
            published_at=utc_now(),
            observed_at=utc_now(),
            url="https://www.yna.co.kr/view/AKR202611219901",
        )
    )
    assert dry_cand.incident_type == "natural_disaster"
    assert dry_cand.risk_domain == "disaster_safety"
    assert classify_risk_domain("natural_disaster", dry_title, dry_body, ai_risk_domain="war_geopolitics")["key"] == "disaster_safety"

    from war_alarm.notifier.base import sanitize_error_message
    masked = sanitize_error_message("GET https://www.khoa.go.kr/api/oceangrid/tideObsRecent/search.do?ServiceKey=kodis-test-secret&ObsCode=DT_0001")
    assert "kodis-test-secret" not in (masked or "")

    engine, session_factory = sqlite_engine_and_factory
    app = create_app(
        Settings(
            environment="testing",
            database_url=f"sqlite:///{tmp_path / 'telemetry.db'}",
            test_database_url=f"sqlite:///{tmp_path / 'telemetry_test.db'}",
        )
    )
    app.state.engine = engine
    app.state.session_factory = session_factory

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        sig_resp = await client.get("/api/v1/status/signals")
        assert sig_resp.status_code == 200
        sig_data = sig_resp.json()
        assert len(sig_data["signals"]) == 8
        assert sig_data["overall_level"] == "normal"
        assert sig_data["korea_telemetry"]["military_korea_count"] == 0

        dash_resp = await client.get("/")
        assert dash_resp.status_code == 200
        assert 'id="live-telemetry-signals-strip"' in dash_resp.text
        assert 'id="korea-telemetry-sidebar"' in dash_resp.text
        assert 'id="toggle-mil-adsb-markers"' in dash_resp.text
        assert "/api/v1/status/signals" in dash_resp.text
        assert 'id="layer-toggle-bases"' in dash_resp.text
        assert 'id="layer-toggle-dprk"' in dash_resp.text
        assert 'id="layer-toggle-borders"' in dash_resp.text
        assert "warAlarm:mapLayerPrefs:v1" in dash_resp.text
        assert "resolveRokSeaDisplayPoint" in dash_resp.text
        assert "mil-adsb-plane-icon" in dash_resp.text
        assert "telemetry-signal-card" in dash_resp.text

        # Granular time windows (1h, 6h, 12h, 24h, 3d, 7d) + map hours endpoint
        for win_key, win_label in (
            ("1h", "최근 1시간"),
            ("6h", "최근 6시간"),
            ("12h", "최근 12시간"),
            ("24h", "최근 24시간"),
            ("3d", "최근 3일"),
            ("7d", "최근 7일"),
        ):
            w_resp = await client.get(f"/?window={win_key}")
            assert w_resp.status_code == 200
            assert win_label in w_resp.text

        m_hours = await client.get("/api/v1/map/incidents?days=1&hours=1&scope=korea_impact")
        assert m_hours.status_code == 200


@pytest.mark.anyio
async def test_minor_livestock_fire_downgraded_to_low_and_recalculated(
    sqlite_engine_and_factory: Any,
) -> None:
    """Minor rural/livestock fires without casualties/escalation evaluate to LOW and recalculate down from CAUTION."""
    from datetime import timedelta
    from war_alarm.db.models import Incident, Source
    from war_alarm.db.repositories import recalculate_map_eligibility
    from war_alarm.domain.enums import IncidentStatus, ParserType, SeverityLevel, SourceType, VerificationStatus
    from war_alarm.engine.evaluator import RuleEvaluator
    from war_alarm.engine.rules import evaluate_record_severity
    from war_alarm.pipeline.normalizer import RecordNormalizer

    pig_title = "서산 돼지우리서 불…1억5천만원 재산 피해"
    pig_body = "21일 오후 9시 29분께 충남 서산시 고북면 한 돼지우리에서 불이 났다."
    sev, _, _ = evaluate_record_severity(
        f"{pig_title}\n{pig_body}",
        base_incident_type="major_fire",
        source_id="kr-yonhap-society-rss",
        regions=["서산"],
    )
    assert sev == SeverityLevel.LOW

    now = utc_now()
    normalizer = RecordNormalizer()
    evaluator = RuleEvaluator()
    pig_cand = normalizer.normalize(
        SimpleNamespace(
            id=9902,
            source_id="kr-yonhap-society-rss",
            title=pig_title,
            body_or_summary=pig_body,
            published_at=now,
            observed_at=now,
            url="https://www.yna.co.kr/view/AKR20261122004400063",
        )
    ).model_copy(
        update={
            "incident_type": "major_fire",
            "risk_domain": "disaster_safety",
            "ai_classification": {
                "is_active_risk": True,
                "exclude_reason": "none",
                "risk_domain": "disaster_safety",
                "incident_type": "major_fire",
                "severity_hint": "caution",
            },
        }
    )
    pig_eval = evaluator.evaluate(
        incident_id=77,
        records=[pig_cand],
        sources={"kr-yonhap-society-rss": SimpleNamespace(is_official=False)},
        now=now,
    )
    assert pig_eval.severity == SeverityLevel.LOW

    _, factory = sqlite_engine_and_factory
    with factory() as sess:
        sess.add(
            Source(
                id="kr-yonhap-society-rss",
                name="연합뉴스 사회",
                url="https://www.yna.co.kr/rss/society.xml",
                source_type=SourceType.RSS,
                parser_type=ParserType.RSS_ATOM,
                poll_interval_seconds=300,
                is_official=False,
                is_enabled=True,
                config_json={"reliability": 0.9},
            )
        )
        sess.flush()
        inc = Incident(
            representative_title=pig_title,
            summary=pig_body,
            incident_type="major_fire",
            region="서산",
            first_observed_at=now - timedelta(minutes=10),
            last_observed_at=now,
            event_time=now - timedelta(minutes=10),
            severity=SeverityLevel.CAUTION,
            verification_status=VerificationStatus.SINGLE_SOURCE,
            status=IncidentStatus.ACTIVE,
            map_eligible=True,
            report_kind="event",
        )
        sess.add(inc)
        sess.commit()
        recalculate_map_eligibility(sess)
        sess.refresh(inc)
        assert inc.severity == SeverityLevel.LOW


@pytest.mark.anyio
async def test_map_includes_low_and_info_when_explicitly_requested(
    sqlite_engine_and_factory: Any,
    tmp_path: Path,
) -> None:
    """LOW/INFO incidents with regions (even if map_eligible=False) appear on map when explicitly requested."""
    from datetime import timedelta
    from httpx import ASGITransport, AsyncClient
    from war_alarm.api.app import create_app
    from war_alarm.config import Settings
    from war_alarm.db.models import Incident
    from war_alarm.domain.enums import IncidentStatus, SeverityLevel, VerificationStatus

    engine, factory = sqlite_engine_and_factory
    now = utc_now()
    with factory() as sess:
        sess.add_all(
            [
                Incident(
                    representative_title="서산 돼지우리서 불…1억5천만원 재산 피해",
                    summary="충남 서산시 고북면 한 돼지우리에서 불이 났다.",
                    incident_type="major_fire",
                    region="서산",
                    first_observed_at=now - timedelta(hours=1),
                    last_observed_at=now,
                    event_time=now - timedelta(hours=1),
                    severity=SeverityLevel.LOW,
                    verification_status=VerificationStatus.SINGLE_SOURCE,
                    status=IncidentStatus.ACTIVE,
                    map_eligible=False,
                    map_exclusion_reason="ai_excluded_non_risk",
                    report_kind="other",
                ),
                Incident(
                    representative_title="울주군 노인복지시설 안전점검 실시",
                    summary="울산 울주군이 겨울철 안전점검을 실시했다.",
                    incident_type="general_alert",
                    region=None,
                    first_observed_at=now - timedelta(hours=1),
                    last_observed_at=now,
                    event_time=now - timedelta(hours=1),
                    severity=SeverityLevel.INFO,
                    verification_status=VerificationStatus.SINGLE_SOURCE,
                    status=IncidentStatus.ACTIVE,
                    map_eligible=False,
                    map_exclusion_reason="non_security_type",
                    report_kind="other",
                ),
            ]
        )
        sess.commit()

    app = create_app(
        Settings(
            environment="testing",
            database_url=f"sqlite:///{tmp_path / 'low_info_map.db'}",
            test_database_url=f"sqlite:///{tmp_path / 'low_info_map_test.db'}",
        )
    )
    app.state.engine = engine
    app.state.session_factory = factory

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        default_resp = await client.get("/api/v1/map/incidents?days=3&hours=72&scope=korea_impact")
        assert default_resp.status_code == 200
        assert default_resp.json()["count"] == 0

        expanded_resp = await client.get(
            "/api/v1/map/incidents?days=3&hours=72&scope=korea_impact&severity=critical,high,caution,low,info"
        )
        assert expanded_resp.status_code == 200
        data = expanded_resp.json()
        assert data["count"] == 2
        sevs = {item["severity"] for item in data["incidents"]}
        assert sevs == {"low", "info"}

        dash_resp = await client.get("/?include_low=true&include_info=true")
        assert dash_resp.status_code == 200
        assert "crisis-marker-low" in dash_resp.text
        assert "crisis-marker-info" in dash_resp.text
        assert 'id="toggle-aisstream-vessels"' in dash_resp.text
        assert 'id="sidebar-vessel-flags"' in dash_resp.text


def test_aisstream_mmsi_nationality_decoding_and_aggregation(monkeypatch: Any) -> None:
    """Verify MMSI ITU MID flag decoding, Chinese fishing/cargo vessel identification, and schema serialization."""
    from war_alarm.api.schemas.status import VesselTelemetrySummary
    from war_alarm.monitoring import telemetry_signals as ts_mod

    assert ts_mod._resolve_mmsi_flag("440123456") == ("대한민국", "KR", False)
    assert ts_mod._resolve_mmsi_flag("412987654") == ("중국", "CN", True)
    assert ts_mod._resolve_mmsi_flag("431000111") == ("일본", "JP", False)
    assert ts_mod._resolve_mmsi_flag("445000999") == ("북한", "KP", False)
    assert ts_mod._resolve_mmsi_flag("351222333") == ("파나마", "PA", False)

    fake_msgs = [
        {
            "MetaData": {"MMSI": 412345678, "ShipName": "LU RONG YU 01", "latitude": 36.4, "longitude": 124.8},
            "Message": {"PositionReport": {"UserID": 412345678, "Latitude": 36.4, "Longitude": 124.8, "Sog": 8.4, "Cog": 95.0}},
        },
        {
            "MetaData": {"MMSI": 412345678, "ShipName": "LU RONG YU 01", "latitude": 36.4, "longitude": 124.8},
            "Message": {"ShipStaticData": {"UserID": 412345678, "Name": "LU RONG YU 01", "Type": 30}},
        },
        {
            "MetaData": {"MMSI": 440111222, "ShipName": "BUSAN PIONEER", "latitude": 35.0, "longitude": 129.2},
            "Message": {"PositionReport": {"UserID": 440111222, "Latitude": 35.0, "Longitude": 129.2, "Sog": 14.2, "Cog": 210.0}},
        },
        {
            "MetaData": {"MMSI": 440111222, "ShipName": "BUSAN PIONEER", "latitude": 35.0, "longitude": 129.2},
            "Message": {"ShipStaticData": {"UserID": 440111222, "Name": "BUSAN PIONEER", "Type": 70}},
        },
        {
            "MetaData": {"MMSI": 431222333, "ShipName": "KYUSHU MARU", "latitude": 34.4, "longitude": 129.6},
            "Message": {"PositionReport": {"UserID": 431222333, "Latitude": 34.4, "Longitude": 129.6, "Sog": 12.1, "Cog": 45.0}},
        },
    ]
    monkeypatch.setattr(ts_mod, "_collect_aisstream_messages", lambda *a, **kw: fake_msgs)
    summary_part = ts_mod._fetch_aisstream_korea_vessels(api_key="dummy-ais-key", sample_seconds=1.0)
    assert summary_part["aisstream_configured"] is True
    assert summary_part["aisstream_sample_count"] == 3
    flags = {item["country"]: item["count"] for item in summary_part["flag_breakdown"]}
    assert flags == {"중국": 1, "대한민국": 1, "일본": 1}
    cn_vessel = next(v for v in summary_part["live_vessels"] if v["mmsi"] == "412345678")
    assert cn_vessel["flag_country"] == "중국"
    assert cn_vessel["is_chinese"] is True
    assert cn_vessel["ship_type"] == "어선"

    # Pydantic model validation
    validated = VesselTelemetrySummary(
        status="ok",
        warship_carrier_note="note",
        coastal_note="note",
        **summary_part,
    )
    assert validated.aisstream_sample_count == 3
    assert len(validated.live_vessels) == 3


def test_usgs_seismic_scope_aware_status_and_map_overlay_wiring(monkeypatch) -> None:
    """Global M6.8 far from Korea stays normal in korea_impact scope, caution in global scope, and exposes epicenters."""
    from pathlib import Path
    import httpx
    import war_alarm.monitoring.telemetry_signals as ts_mod
    from war_alarm.api.v1.status import get_live_telemetry_signals

    ts_mod._SIGNAL_CACHE.clear()

    def _fake_get(self, url, *args, **kwargs):
        url_s = str(url)
        req = httpx.Request("GET", url_s)
        if "earthquake.usgs.gov" in url_s:
            return httpx.Response(
                200,
                json={
                    "features": [
                        {
                            "id": "us7000timor",
                            "properties": {
                                "mag": 6.8,
                                "place": "105 km NE of Lospalos, Timor Leste",
                                "time": 1795312000000,
                                "tsunami": 1,
                                "url": "https://earthquake.usgs.gov/earthquakes/eventpage/us7000timor",
                            },
                            "geometry": {"coordinates": [127.67, -7.83, 18.4]},
                        },
                        {
                            "id": "us7000jp49",
                            "properties": {
                                "mag": 4.9,
                                "place": "40 km E of Miyako, Japan",
                                "time": 1795310000000,
                                "tsunami": 0,
                                "url": "https://earthquake.usgs.gov/earthquakes/eventpage/us7000jp49",
                            },
                            "geometry": {"coordinates": [142.3, 39.6, 35.0]},
                        },
                    ]
                },
                request=req,
            )
        return httpx.Response(200, json=[], request=req)

    fake_settings = type("S", (), {
        "environment": "production",
        "testing": False,
        "kodis_api_key": "",
        "aisstream_api_key": "",
        "aisstream_sample_seconds": 0.1,
    })()
    monkeypatch.setattr(httpx.Client, "get", _fake_get)
    monkeypatch.setattr(ts_mod, "get_settings", lambda: fake_settings)

    # 1. Korea scope: no Korean earthquakes -> normal despite global M6.8
    kr_res = ts_mod.collect_live_telemetry_signals(force_refresh=True, scope="korea_impact")
    kr_seismic = next(s for s in kr_res["signals"] if s["key"] == "usgs_seismic")
    assert kr_seismic["status"] == "normal"
    assert kr_seismic["value_text"] == "한반도 0건"
    assert "글로벌 M4.5+ 2건" in kr_seismic["delta_text"]
    assert "M6.8" in kr_seismic["delta_text"]
    assert "Timor Leste" in kr_seismic["detail"]

    # Earthquakes payload includes coordinates, mag, depth for map overlay
    earthquakes = kr_res["korea_telemetry"]["earthquakes"]
    assert len(earthquakes) == 2
    assert earthquakes[0]["event_id"] == "us7000timor"
    assert earthquakes[0]["mag"] == 6.8
    assert earthquakes[0]["lat"] == -7.83
    assert earthquakes[0]["lon"] == 127.67
    assert earthquakes[0]["depth_km"] == 18.4
    assert earthquakes[0]["tsunami"] is True
    assert earthquakes[0]["in_korea"] is False

    # 2. Global scope: same M6.8 escalates USGS signal to caution
    from starlette.requests import Request
    dummy_app = type("App", (), {"state": type("St", (), {"settings": fake_settings})()})()
    dummy_req = Request(scope={"type": "http", "headers": [], "app": dummy_app, "client": ("127.0.0.1", 12345)})
    gl_res = get_live_telemetry_signals(request=dummy_req, refresh=True, scope="global")
    gl_seismic = next(s for s in gl_res.signals if s.key == "usgs_seismic")
    assert gl_seismic.status == "caution"
    assert gl_seismic.value_text == "글로벌 2건 · 최대 M6.8"
    assert len(gl_res.korea_telemetry.earthquakes) == 2

    # 3. Dashboard HTML exposes earthquake layer toggle, sidebar list, and scope query param
    tpl = Path("src/war_alarm/web/templates/dashboard.html").read_text(encoding="utf-8")
    assert "toggle-usgs-earthquakes" in tpl
    assert "sidebar-quakes-list" in tpl
    assert "/api/v1/status/signals?scope=" in tpl


def test_gfw_yellow_sea_chinese_fishing_and_sar_dark_vessels(monkeypatch) -> None:
    """Verify GFW v3 4Wings integration aggregates CHN fishing effort, SAR dark vessels, and never leaks secrets."""
    from pathlib import Path
    import httpx
    from pydantic import SecretStr
    from war_alarm.api.schemas.status import VesselTelemetrySummary
    from war_alarm.config import Settings
    import war_alarm.monitoring.telemetry_signals as ts_mod

    ts_mod.clear_telemetry_signal_cache()

    def _gfw_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "gateway.api.globalfishingwatch.org/v3/4wings/report" in url:
            assert request.headers.get("authorization") == "Bearer gfw-secret-token-xyz"
            if "public-global-fishing-effort" in url:
                return httpx.Response(
                    200,
                    json={
                        "entries": [
                            {
                                "public-global-fishing-effort:v5.0": [
                                    {"date": "2026-11-17", "flag": "CHN", "lat": 37.7, "lon": 124.0, "hours": 400.0, "vesselIDs": 90},
                                    {"date": "2026-11-18", "flag": "CHN", "lat": 37.7, "lon": 124.0, "hours": 800.5, "vesselIDs": 149},
                                    {"date": "2026-11-18", "flag": "CHN", "lat": 36.8, "lon": 124.1, "hours": 850.2, "vesselIDs": 110},
                                    {"date": "2026-11-18", "flag": "KOR", "lat": 34.7, "lon": 125.0, "hours": 74.6, "vesselIDs": 15},
                                ]
                            }
                        ]
                    },
                )
            if "public-global-sar-presence" in url:
                return httpx.Response(
                    200,
                    json={
                        "entries": [
                            {
                                "public-global-sar-presence:v5.0": [
                                    {"date": "2026-11-16", "flag": "", "lat": 37.8, "lon": 124.5, "detections": 4, "vesselIDs": 3},
                                    {"date": "2026-11-17", "flag": "", "lat": 37.8, "lon": 124.5, "detections": 9, "vesselIDs": 7},
                                    {"date": "2026-11-17", "flag": "KOR", "lat": 35.1, "lon": 129.1, "detections": 3, "vesselIDs": 2},
                                ]
                            }
                        ]
                    },
                )
        return httpx.Response(200, json={})

    res = ts_mod.collect_live_telemetry_signals(
        settings=Settings(
            environment="development",
            gfw_api_token=SecretStr("gfw-secret-token-xyz"),
        ),
        transport=httpx.MockTransport(_gfw_handler),
        force_refresh=True,
    )
    vessels = res["korea_telemetry"]["vessels"]
    assert vessels["gfw_configured"] is True
    assert vessels["gfw_latest_date"] == "2026-11-18"
    assert vessels["gfw_latest_sar_date"] == "2026-11-17"
    assert isinstance(vessels["gfw_lag_days"], int) and vessels["gfw_lag_days"] >= 0
    # 7d aggregated (deduplicated cell (37.7, 124.0) sums hours 1200.5 & peaks 149)
    assert vessels["gfw_chn_cell_count"] == 2
    assert vessels["gfw_chn_fishing_hours"] == 2050.7
    assert vessels["gfw_chn_peak_vessels"] == 149
    assert vessels["gfw_sar_dark_detections"] == 13
    assert vessels["gfw_sar_total_detections"] == 16
    # Latest 1d (2026-11-18 effort / 2026-11-17 SAR)
    assert vessels["gfw_1d_chn_cell_count"] == 2
    assert vessels["gfw_1d_chn_fishing_hours"] == 1650.7
    assert vessels["gfw_1d_sar_dark_detections"] == 9
    assert len(vessels["gfw_1d_hotspots"]) == 3
    gfw_flags = {item["country"]: item["count"] for item in vessels["gfw_flag_breakdown"]}
    assert gfw_flags == {"중국": 349, "대한민국": 15}
    assert len(vessels["gfw_hotspots"]) == 3
    chn_top = next(h for h in vessels["gfw_hotspots"] if h["kind"] == "fishing_effort")
    assert chn_top["flag"] == "CHN"
    assert chn_top["bounds"] == [37.65, 123.95, 37.75, 124.05]
    dark_top = next(h for h in vessels["gfw_hotspots"] if h["kind"] == "sar_dark")
    assert dark_top["flag"] == "DARK"
    assert dark_top["sar_detections"] == 13

    validated = VesselTelemetrySummary(**vessels)
    assert validated.gfw_chn_peak_vessels == 149
    assert validated.gfw_1d_chn_fishing_hours == 1650.7

    # Secret must never appear on upstream error
    def _fail_handler(request: httpx.Request) -> httpx.Response:
        if "globalfishingwatch" in str(request.url):
            raise httpx.ConnectError("failed with gfw-secret-token-xyz", request=request)
        return httpx.Response(200, json={})

    err_res = ts_mod.collect_live_telemetry_signals(
        settings=Settings(
            environment="development",
            gfw_api_token=SecretStr("gfw-secret-token-xyz"),
        ),
        transport=httpx.MockTransport(_fail_handler),
        force_refresh=True,
    )
    assert "gfw-secret-token-xyz" not in (err_res["korea_telemetry"]["vessels"]["gfw_note"] or "")

    # Frontend overlay wiring check
    tpl = Path("src/war_alarm/web/templates/dashboard.html").read_text(encoding="utf-8")
    assert "toggle-gfw-fishing-sar" in tpl
    assert "sidebar-gfw-summary" in tpl
    assert "renderGfwHotspotsOverlay" in tpl


def test_global_scope_combines_aisstream_and_gfw_presence_with_area_toggle(monkeypatch) -> None:
    """Global scope distinguishes AISStream (ship types + flags) from GFW Presence (flags only) with chokepoints/world toggle."""
    from pathlib import Path
    import json as _json
    import httpx
    from pydantic import SecretStr
    from starlette.requests import Request
    from war_alarm.api.v1.status import get_live_telemetry_signals
    from war_alarm.config import Settings
    import war_alarm.monitoring.telemetry_signals as ts_mod

    ts_mod.clear_telemetry_signal_cache()

    fake_ais_msgs = [
        {
            "MessageType": "PositionReport",
            "MetaData": {"MMSI": 440111222, "ShipName": "GLOBAL TANKER", "latitude": 26.5, "longitude": 56.2},
            "Message": {"PositionReport": {"Sog": 12.1, "Cog": 95.0}},
        },
        {
            "MessageType": "ShipStaticData",
            "MetaData": {"MMSI": 440111222, "ShipName": "GLOBAL TANKER", "latitude": 26.5, "longitude": 56.2},
            "Message": {"ShipStaticData": {"Type": 80}},
        },
        {
            "MessageType": "PositionReport",
            "MetaData": {"MMSI": 412333444, "ShipName": "CN CARGO", "latitude": 1.25, "longitude": 103.8},
            "Message": {"PositionReport": {"Sog": 14.0, "Cog": 280.0}},
        },
        {
            "MessageType": "ShipStaticData",
            "MetaData": {"MMSI": 412333444, "ShipName": "CN CARGO", "latitude": 1.25, "longitude": 103.8},
            "Message": {"ShipStaticData": {"Type": 70}},
        },
    ]
    monkeypatch.setattr(ts_mod, "_collect_aisstream_messages", lambda *a, **kw: fake_ais_msgs)

    seen_polygon_counts: list[int] = []

    def _global_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "gateway.api.globalfishingwatch.org/v3/4wings/report" in url:
            assert "public-global-presence" in url
            payload = _json.loads(request.content.decode("utf-8"))
            seen_polygon_counts.append(len(payload["geojson"]["coordinates"]))
            return httpx.Response(
                200,
                json={
                    "entries": [
                        {
                            "public-global-presence:v5.0": [
                                {"date": "2026-11-17", "flag": "PAN", "lat": 26.5, "lon": 56.2, "hours": 90.0, "vesselIDs": 12},
                                {"date": "2026-11-18", "flag": "PAN", "lat": 26.5, "lon": 56.2, "hours": 140.0, "vesselIDs": 18},
                                {"date": "2026-11-18", "flag": "CHN", "lat": 1.3, "lon": 103.8, "hours": 210.0, "vesselIDs": 25},
                            ]
                        }
                    ]
                },
            )
        return httpx.Response(200, json={})

    # 1. AISStream summary includes ship_type_breakdown
    ais_part = ts_mod._fetch_aisstream_korea_vessels(api_key="dummy-ais", sample_seconds=0.5, area_mode="chokepoints")
    assert ais_part["aisstream_area"] == "chokepoints"
    st_map = {item["ship_type"]: item["count"] for item in ais_part["ship_type_breakdown"]}
    assert st_map == {"유조선·케미컬": 1, "화물선": 1}

    # 2. Global scope default chokepoints vs explicit world
    choke_res = ts_mod.collect_live_telemetry_signals(
        settings=Settings(environment="development", gfw_api_token=SecretStr("gfw-tok")),
        transport=httpx.MockTransport(_global_handler),
        force_refresh=True,
        scope="global",
        vessel_area="chokepoints",
    )
    v_choke = choke_res["korea_telemetry"]["vessels"]
    assert v_choke["gfw_presence_mode"] == "global_chokepoints"
    assert v_choke["gfw_presence_cell_count"] == 2
    assert v_choke["gfw_presence_1d_cell_count"] == 2
    assert v_choke["gfw_presence_1d_hours"] == 350.0
    assert v_choke["gfw_presence_hotspots"][0]["kind"] == "vessel_presence"

    world_res = ts_mod.collect_live_telemetry_signals(
        settings=Settings(environment="development", gfw_api_token=SecretStr("gfw-tok")),
        transport=httpx.MockTransport(_global_handler),
        force_refresh=True,
        scope="global",
        vessel_area="world",
    )
    assert world_res["korea_telemetry"]["vessels"]["gfw_presence_mode"] == "global_world"
    assert seen_polygon_counts == [5, 11]

    # 3. API endpoint accepts vessel_area query parameter cleanly
    app_stub = type("App", (), {"state": type("St", (), {"settings": Settings(environment="testing")})()})()
    req = Request(scope={"type": "http", "headers": [], "app": app_stub, "client": ("127.0.0.1", 12345)})
    api_resp = get_live_telemetry_signals(request=req, refresh=False, scope="global", vessel_area="world")
    assert api_resp.korea_telemetry.vessels.aisstream_area == "korea"

    # 4. Dashboard template includes area toggle & distinction UI
    tpl = Path("src/war_alarm/web/templates/dashboard.html").read_text(encoding="utf-8")
    assert "global-vessel-area-btn" in tpl
    assert "vessel_area=" in tpl
    assert "shipTypeColor" in tpl
    assert "선종 미구분" in tpl


def test_global_scope_aviation_faa_military_gps_and_maritime_signals() -> None:
    """Verify Global scope switches aviation (OpenSky+FAA), military ADS-B, GPS/space weather, and maritime cards to global."""
    from pathlib import Path
    import httpx
    from pydantic import SecretStr
    from war_alarm.api.schemas.status import LiveTelemetrySignalsResponse
    from war_alarm.config import Settings
    import war_alarm.monitoring.telemetry_signals as ts_mod

    ts_mod.clear_telemetry_signal_cache()

    fake_mil_ac = [
        {"hex": f"ae{i:04x}", "flight": f"RCH{i:02d}", "t": "C17", "lat": 48.0 + i * 0.2, "lon": 25.0 + i * 0.3, "nac_p": 5}
        for i in range(8)
    ] + [
        {"hex": "ae1001", "flight": "QID70", "t": "KC135", "lat": 52.3, "lon": 1.4, "nac_p": 10},
        {"hex": "ae1002", "flight": "FORTE11", "t": "RQ4", "lat": 26.2, "lon": 55.1, "nac_p": 10},
        {"hex": "ae1003", "flight": "CARD16", "t": "H60", "lat": 37.1, "lon": 127.0, "nac_p": 10},
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "nasstatus.faa.gov/api/airport-events" in url:
            return httpx.Response(
                200,
                json=[
                    {"airportId": "JFK", "groundStop": {"reason": "OUTAGE"}, "airportClosure": None},
                    {"airportId": "ORD", "groundStop": None, "airportClosure": {"reason": "ATC"}},
                    {"airportId": "DFW", "groundStop": None, "airportClosure": None, "departureDelay": {"reason": "WX"}},
                ],
            )
        if "opensky-network.org/api/states/all" in url:
            assert "lamin=" not in url
            return httpx.Response(
                200,
                json={
                    "states": [
                        ["a0", "UAL1", "United States"],
                        ["a1", "DAL2", "United States"],
                        ["a2", "DLH3", "Germany"],
                    ]
                },
            )
        if "adsb.fi/api/v2/mil" in url:
            return httpx.Response(200, json={"ac": fake_mil_ac})
        if "services.swpc.noaa.gov/products/alerts.json" in url:
            return httpx.Response(200, json=[])
        if "gateway.api.globalfishingwatch.org/v3/4wings/report" in url:
            return httpx.Response(
                200,
                json={
                    "entries": [
                        {
                            "public-global-presence:v5.0": [
                                {"date": "2026-11-18", "flag": "PAN", "lat": 26.5, "lon": 56.2, "hours": 140.0, "vesselIDs": 18}
                            ]
                        }
                    ]
                },
            )
        return httpx.Response(200, json={})

    res = ts_mod.collect_live_telemetry_signals(
        settings=Settings(environment="development", gfw_api_token=SecretStr("gfw-tok")),
        transport=httpx.MockTransport(_handler),
        force_refresh=True,
        scope="global",
        vessel_area="chokepoints",
    )
    validated = LiveTelemetrySignalsResponse(**res)
    by_key = {s.key: s for s in validated.signals}
    assert len(validated.signals) == 8

    # 1. Global aviation + FAA Ground Stop / Closure
    assert by_key["korea_airspace_adsb"].label == "글로벌 항공 · 공항 통제"
    assert by_key["korea_airspace_adsb"].status == "high"  # 3 total aircraft (<1500) + JFK GS + ORD closure
    assert "FAA 중단 1 · 폐쇄 1 · 지연 1" in (by_key["korea_airspace_adsb"].delta_text or "")

    # 2. Global military ADS-B keeps ALL regions (Europe, Middle East, Indo-Pacific) + NACp
    assert by_key["korea_military_adsb"].label == "글로벌 공개 군용기 ADS-B"
    assert by_key["korea_military_adsb"].value_text == "11대"
    assert validated.korea_telemetry.military_global_total == 11
    assert len(validated.korea_telemetry.military_aircraft) == 11
    regions = {r.country: r.count for r in validated.korea_telemetry.military_region_counts}
    assert regions.get("유럽·흑해") == 9
    assert regions.get("중동·홍해") == 1
    assert regions.get("인도·태평양") == 1

    # 3. NOAA + GPS low NACp jamming detection
    assert by_key["noaa_space_weather"].label == "글로벌 GPS·우주기상"
    assert by_key["noaa_space_weather"].status == "caution"  # 8/11 low nac_p
    assert validated.korea_telemetry.gps_low_nacp_count == 8
    assert validated.korea_telemetry.gps_checked_count == 11

    # 4. Global maritime card replaces Korea KODIS coastal card
    assert by_key["kodis_ocean"].label == "글로벌 해상 요충지 선박"
    assert by_key["kodis_ocean"].value_text == "GFW 1해구"
    assert validated.korea_telemetry.ocean_observation is None

    # 5. FAA fields exposed in telemetry detail
    assert validated.korea_telemetry.faa_ground_stops == 1
    assert validated.korea_telemetry.faa_closures == 1
    assert validated.korea_telemetry.faa_delays == 1

    # 6. Dashboard UI global titles and NACp warning present
    tpl = Path("src/war_alarm/web/templates/dashboard.html").read_text(encoding="utf-8")
    assert "글로벌 전술 레이더 · 요충지" in tpl
    assert "글로벌 항공 · FAA 공항 통제" in tpl
    assert "글로벌 해상 요충지 · 선박" in tpl
    assert "faa_ground_stops" in tpl
    assert "military_region_counts" in tpl
    assert "GPS 저정밀 NACp=" in tpl


def test_t18_recalculate_map_upgrades_cyber_breaches_and_demotes_patrol_siren_false_positives(
    sqlite_engine_and_factory: Any,
) -> None:
    """T18: recalculate_map_eligibility upgrades Samsung Securities / KEPCO / DPRK cyber incidents from INFO to CAUTION/HIGH and demotes id=1308 patrol siren to INFO."""
    from war_alarm.db.repositories import recalculate_map_eligibility

    _, factory = sqlite_engine_and_factory
    now = utc_now()

    with factory() as session:
        src = Source(
            id="kr-yonhap-society-rss",
            name="연합뉴스 사회",
            url="https://www.yna.co.kr/rss/society.xml",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            poll_interval_seconds=300,
            is_enabled=True,
            is_official=False,
            created_at=now,
        )
        session.add(src)
        session.flush()

        seed_rows = [
            (
                1308,
                "1시간 거리를 17분만에…“경찰관님은 제 은인” 손편지 쓴 삼수생",
                "경찰관 2명은 수험생을 순찰차에 태우고 사이렌과 경광등을 켠 채 서울 신촌지구대에서 시험장으로 향했다.",
                "air_raid",
                "서울",
                True,
                None,
                SeverityLevel.HIGH,
            ),
            (
                1388,
                "[속보]삼성증권도 뚫려…해킹으로 8241명 개인정보 유출",
                "삼성증권 전산 시스템이 해킹되어 고객 8241명의 개인정보가 유출된 것으로 확인됐다.",
                "general_alert",
                "서울",
                False,
                "non_security_type",
                SeverityLevel.INFO,
            ),
            (
                1743,
                "개보위, '150만명 정보 유출' 한전 현장조사 착수",
                "개인정보보호위원회가 150만명 정보 유출 사고가 발생한 한국전력 현장조사에 착수했다.",
                "general_alert",
                None,
                False,
                "non_security_type",
                SeverityLevel.INFO,
            ),
            (
                1744,
                "\"北해킹조직 AI 활용 일상화…사이버공격 역량 커질 것\"",
                "북한 해킹조직이 AI를 활용해 사이버공격 역량을 키우고 있다는 분석이 나왔다.",
                "general_alert",
                None,
                False,
                "non_security_type",
                SeverityLevel.INFO,
            ),
        ]

        for rec_id, title, body, init_type, init_reg, init_map, init_excl, init_sev in seed_rows:
            rec = SourceRecord(
                id=rec_id,
                source_id="kr-yonhap-society-rss",
                external_id=f"t18-seed-{rec_id}",
                url=f"https://www.yna.co.kr/view/{rec_id}",
                title=title,
                body_or_summary=body,
                published_at=now - timedelta(hours=2),
                observed_at=now - timedelta(hours=2),
                event_time=now - timedelta(hours=2),
                dedupe_key=f"t18-seed-dk-{rec_id}",
                normalization_status=NormalizationStatus.NORMALIZED,
                processing_status=RecordProcessingStatus.PROCESSED,
                normalized_payload={
                    "record_id": rec_id,
                    "source_id": "kr-yonhap-society-rss",
                    "incident_type": init_type,
                    "primary_region": init_reg,
                    "map_eligible": init_map,
                    "map_exclusion_reason": init_excl,
                },
            )
            session.add(rec)
            session.flush()
            inc = Incident(
                id=rec_id,
                representative_title=title,
                summary=body,
                incident_type=init_type,
                region=init_reg,
                report_kind="event",
                map_eligible=init_map,
                map_exclusion_reason=init_excl,
                severity=init_sev,
                verification_status=VerificationStatus.SINGLE_SOURCE,
                status=IncidentStatus.ACTIVE,
                first_observed_at=now - timedelta(hours=2),
                last_observed_at=now - timedelta(hours=2),
                event_time=now - timedelta(hours=2),
                created_at=now - timedelta(hours=2),
                updated_at=now - timedelta(hours=2),
            )
            session.add(inc)
            session.flush()
            session.add(
                IncidentSource(
                    incident_id=inc.id,
                    source_record_id=rec.id,
                    link_reason="initial",
                    linked_at=now - timedelta(hours=2),
                )
            )
        session.commit()

        recalculate_map_eligibility(session)
        session.commit()

        inc_1308 = session.get(Incident, 1308)
        inc_1388 = session.get(Incident, 1388)
        inc_1743 = session.get(Incident, 1743)
        inc_1744 = session.get(Incident, 1744)
        assert inc_1308 is not None and inc_1388 is not None and inc_1743 is not None and inc_1744 is not None

        # False positive patrol car siren demoted from air_raid/HIGH to general_alert/INFO
        assert inc_1308.incident_type == "general_alert"
        assert inc_1308.map_eligible is False
        assert inc_1308.map_exclusion_reason == "non_security_lifestyle"
        assert inc_1308.severity == SeverityLevel.INFO

        # Cyber breaches promoted from general_alert/INFO to cyber_attack / HIGH or CAUTION
        assert inc_1388.incident_type == "cyber_attack"
        assert inc_1388.severity == SeverityLevel.HIGH
        assert classify_risk_domain(inc_1388.incident_type, inc_1388.representative_title)["key"] == "cyber_hacking"

        assert inc_1743.incident_type == "cyber_attack"
        assert inc_1743.severity == SeverityLevel.HIGH

        assert inc_1744.incident_type == "cyber_attack"
        assert inc_1744.severity == SeverityLevel.CAUTION












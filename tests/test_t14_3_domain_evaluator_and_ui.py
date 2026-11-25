"""Offline tests for T14-3 hybrid evaluator, 4-domain dashboard UI, AI detail card, and recalculate-map --use-llm."""

from __future__ import annotations

from datetime import timedelta
import json
from pathlib import Path
import re
from typing import Any

import httpx
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm.api.app import create_app
from war_alarm.cli import main as cli_main, recalculate_map_incidents
from war_alarm.config import Settings
from war_alarm.db.base import Base
from war_alarm.db.models import (
    EventAssessment,
    Incident,
    IncidentSource,
    Source,
    SourceRecord,
)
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
from war_alarm.pipeline.classifier import (
    FallbackClassifierChain,
    GeminiArticleClassifier,
)
from war_alarm.web.router import RISK_DOMAIN_RULES, classify_risk_domain


@pytest.fixture
def sqlite_engine_and_factory() -> Any:
    modified_cols: list[tuple[Any, Any]] = []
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


def test_rule_evaluator_suppresses_ai_excluded_even_with_crisis_body_keywords() -> None:
    """AI-excluded historical/lifestyle records must become INFO/LOG_ONLY and never R008."""
    now = utc_now()
    official_src = Source(
        id="us-dod-releases-rss",
        name="DoD Releases",
        url="https://www.defense.gov/rss",
        source_type=SourceType.RSS,
        parser_type=ParserType.RSS_ATOM,
        is_official=True,
        is_enabled=True,
    )
    cand = NormalizedIncidentCandidate(
        record_id=7001,
        source_id="us-dod-releases-rss",
        title="1951년 동계 전투 유해 신원 추가 확인",
        content_text="1951년 포격 및 미사일 공세 와중 전사한 미군 유해가 확인됐다.",
        published_at=now - timedelta(minutes=20),
        observed_at=now,
        incident_type="general_alert",
        report_kind="other",
        location_role="none",
        risk_domain="irrelevant",
        theater="korea_peninsula",
        ai_classification={
            "provider": "gemini",
            "model": "gemini-3.5-flash-lite",
            "prompt_version": "t14-v1",
            "is_active_risk": False,
            "exclude_reason": "historical_event",
            "reason_ko": "1951년 한국전쟁 유해 신원 확인으로 현재 안보 위기가 아님",
        },
        map_eligible=False,
        map_exclusion_reason="ai_excluded_historical",
    )

    decision = RuleEvaluator().evaluate(
        incident_id=7001,
        records=[cand],
        sources={"us-dod-releases-rss": official_src},
        now=now,
    )
    assert decision.rule_id == "AI_NON_RISK_EXCLUDED"
    assert decision.severity == SeverityLevel.INFO
    assert decision.action == AssessmentAction.LOG_ONLY
    assert decision.matched_conditions["non_risk_excluded"] is True
    assert "ai_reason_ko" in decision.matched_conditions


def test_rule_evaluator_hybrid_severity_caps_ai_critical_to_high_across_4_domains() -> None:
    """Expanded domains (cyber/finance/disease) elevate cleanly up to HIGH ceiling, never blind CRITICAL."""
    now = utc_now()
    src = Source(
        id="intl-cert-rss",
        name="CERT Feed",
        url="https://example.org/cert.xml",
        source_type=SourceType.RSS,
        parser_type=ParserType.RSS_ATOM,
        is_official=True,
        is_enabled=True,
    )

    for idx, (domain, inc_type, title, hint, sectors) in enumerate(
        [
            ("cyber_security", "cyber_attack", "글로벌 클라우드 BGP 경로 하이재킹 대규모 장애", "critical", ["클라우드", "금융전산"]),
            ("finance_macro", "market_shock", "주요 중앙은행 긴급 유동성 스왑 라인 가동", "high", ["외환시장", "은행"]),
            ("disease_health", "disease_outbreak", "WHO 신종 호흡기 감염병 국제 공중보건 비상선언 검토", "caution", ["항공", "제약·바이오"]),
        ],
        start=1,
    ):
        cand = NormalizedIncidentCandidate(
            record_id=8000 + idx,
            source_id="intl-cert-rss",
            title=title,
            content_text=title,
            published_at=now - timedelta(minutes=15),
            observed_at=now,
            incident_type=inc_type,
            report_kind="event",
            location_role="none",
            risk_domain=domain,  # type: ignore[arg-type]
            theater="both",
            ai_classification={
                "provider": "gemini",
                "model": "gemini-3.5-flash-lite",
                "prompt_version": "t14-v1",
                "is_active_risk": True,
                "exclude_reason": "none",
                "risk_domain": domain,
                "theater": "both",
                "severity_hint": hint,
                "market_relevance": "high",
                "affected_sectors": sectors,
                "reason_ko": f"{domain} 활성 위험 테스트",
            },
        )
        decision = RuleEvaluator().evaluate(
            incident_id=8000 + idx,
            records=[cand],
            sources={"intl-cert-rss": src},
            now=now,
        )
        expected_sev = SeverityLevel.HIGH if hint in ("critical", "high") else SeverityLevel.CAUTION
        assert decision.severity == expected_sev
        assert decision.matched_conditions["ai_risk_domain"] == domain
        assert decision.matched_conditions["ai_affected_sectors"] == sectors


@pytest.mark.anyio
async def test_dashboard_4_domain_disease_theater_api_and_ai_audit_card(
    sqlite_engine_and_factory: Any,
) -> None:
    """Verify disease_health 6th domain, AI risk_domain preference, theater tags, API JSON, and detail AI card."""
    engine, factory = sqlite_engine_and_factory
    now = utc_now()

    assert classify_risk_domain("disease_outbreak", "WHO 팬데믹 경보")["key"] == "disease_health"
    assert classify_risk_domain("general_alert", "일반 제목", ai_risk_domain="disease_health")["key"] == "disease_health"
    assert classify_risk_domain("general_alert", "해외 시장 충격", ai_risk_domain="finance_macro")["key"] == "financial_sanctions"

    with factory() as session:
        src = Source(
            id="who-don-rss",
            name="WHO Disease Outbreak News",
            url="https://www.who.int/feeds/don.xml",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            poll_interval_seconds=300,
            is_enabled=True,
            is_official=True,
            created_at=now,
        )
        session.add(src)
        rec = SourceRecord(
            source_id="who-don-rss",
            external_id="WHO-2026-01",
            url="https://www.who.int/emergencies/don/01",
            title="동남아 고병원성 조류인플루엔자 확산 주의보",
            body_or_summary="WHO가 인접국 검역 강화 및 감염병 확산 경보를 발령했다.",
            published_at=now - timedelta(minutes=20),
            observed_at=now - timedelta(minutes=15),
            dedupe_key="who-don-2026-01",
            normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED,
            normalized_payload={
                "risk_domain": "disease_health",
                "theater": "both",
                "location_role": "none",
                "ai_classification": {
                    "provider": "gemini",
                    "model": "gemini-3.5-flash-lite",
                    "prompt_version": "t14-v1",
                    "cached": False,
                    "is_active_risk": True,
                    "exclude_reason": "none",
                    "risk_domain": "disease_health",
                    "theater": "both",
                    "location_role": "none",
                    "severity_hint": "caution",
                    "market_relevance": "medium",
                    "affected_sectors": ["항공·관광", "방역·바이오"],
                    "reason_ko": "국제 감염병 확산으로 국내 검역 및 항공 수요 영향 가능",
                },
            },
        )
        session.add(rec)
        session.flush()

        inc = Incident(
            representative_title="동남아 고병원성 조류인플루엔자 확산 주의보",
            summary="WHO가 인접국 검역 강화 및 감염병 확산 경보를 발령했다.",
            incident_type="disease_outbreak",
            region=None,
            report_kind="event",
            map_eligible=False,
            map_exclusion_reason="location_unknown",
            severity=SeverityLevel.CAUTION,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now - timedelta(minutes=15),
            last_observed_at=now - timedelta(minutes=15),
            event_time=now - timedelta(minutes=20),
            created_at=now - timedelta(minutes=15),
            updated_at=now - timedelta(minutes=15),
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
        session.add(
            EventAssessment(
                incident_id=inc.id,
                rule_id="R002",
                rule_version="T05-matrix:v1",
                verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
                severity=SeverityLevel.CAUTION,
                action=AssessmentAction.STANDARD_ALERT,
                decision_reason="AI 보건 위험 분류 및 공식 출처 확인",
                matched_conditions={"ai_risk_domain": "disease_health"},
                assessed_at=now,
            )
        )
        session.commit()
        inc_id = inc.id

    settings = Settings(
        environment="testing",
        database_url="sqlite:///main.db",
        test_database_url="sqlite:///test_war_alarm.db",
    )
    app = create_app(settings)
    app.state.engine = engine
    app.state.session_factory = factory

    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            dash = await client.get("/")
            assert dash.status_code == 200
            html = dash.text
            assert "질병·보건·전염병" in html
            assert "한반도·글로벌" in html
            m = re.search(r"const RISK_DOMAIN_RULES = (\{.*?\});", html)
            assert m is not None
            assert json.loads(m.group(1)) == RISK_DOMAIN_RULES

            list_resp = await client.get("/api/v1/incidents")
            assert list_resp.status_code == 200
            item = list_resp.json()["items"][0]
            assert item["risk_domain"] == "disease_health"
            assert item["theater"] == "both"
            assert item["location_role"] == "none"
            assert item["ai_classification"]["model"] == "gemini-3.5-flash-lite"

            detail_api = await client.get(f"/api/v1/incidents/{inc_id}")
            assert detail_api.status_code == 200
            detail_json = detail_api.json()
            assert detail_json["risk_domain"] == "disease_health"
            assert detail_json["theater"] == "both"
            assert detail_json["ai_classification"]["model"] == "gemini-3.5-flash-lite"

            detail_page = await client.get(f"/incidents/{inc_id}")
            assert detail_page.status_code == 200
            d_html = detail_page.text
            assert 'id="incident-ai-audit-card"' in d_html
            assert "gemini-3.5-flash-lite" in d_html
            assert "종목 추천 아님" in d_html
            assert "글로벌·한반도 연계" in d_html
            assert "항공·관광, 방역·바이오" in d_html
            assert "국제 감염병 확산으로 국내 검역 및 항공 수요 영향 가능" in d_html


def test_cli_recalculate_map_use_llm_and_missing_key_guard(
    sqlite_engine_and_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """`recalculate-map --use-llm` re-classifies subtle legacy incidents via AI and refuses cleanly when key is unset."""
    _, factory = sqlite_engine_and_factory
    now = utc_now()
    fake_key = "".join(["AI", "za", "Test", "Cli", "Use", "Llm", "0123456789", "AbCd"])

    with factory() as session:
        src = Source(
            id="us-dod-releases-rss",
            name="DoD",
            url="https://www.defense.gov/rss",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            poll_interval_seconds=300,
            is_enabled=True,
            is_official=True,
            created_at=now,
        )
        rec = SourceRecord(
            source_id="us-dod-releases-rss",
            external_id="DOD-OLD-1",
            url="https://www.defense.gov/1",
            title="평양 인근 폐쇄 미사일 시험장 터 방문기",
            body_or_summary="한 작가가 평양 인근의 폐쇄된 미사일 시험장 터를 둘러본 방문 후기를 공개했다.",
            published_at=now - timedelta(hours=1),
            observed_at=now - timedelta(hours=1),
            dedupe_key="dod-old-1",
            normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED,
            normalized_payload={"map_eligible": True},
        )
        session.add_all([src, rec])
        session.flush()
        inc = Incident(
            representative_title="평양 인근 폐쇄 미사일 시험장 터 방문기",
            summary="한 작가가 평양 인근의 폐쇄된 미사일 시험장 터를 둘러본 방문 후기를 공개했다.",
            incident_type="missile",
            region="평양",
            report_kind="event",
            map_eligible=True,
            map_exclusion_reason=None,
            severity=SeverityLevel.HIGH,
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now,
            last_observed_at=now,
            event_time=now,
            created_at=now,
            updated_at=now,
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
        inc_id = inc.id
        rec_id = rec.id

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        items = json.loads(body["input"].split("\n", 1)[1])
        return httpx.Response(
            200,
            json={
                "id": "v1_cli_recalc",
                "status": "completed",
                "steps": [
                    {
                        "type": "model_output",
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    {
                                        "results": [
                                            {
                                                "id": items[0]["id"],
                                                "is_active_risk": False,
                                                "exclude_reason": "historical_event",
                                                "report_kind": "other",
                                                "risk_domain": "irrelevant",
                                                "incident_type": "general_alert",
                                                "theater": "korea_peninsula",
                                                "event_location": "",
                                                "location_role": "none",
                                                "severity_hint": "info",
                                                "market_relevance": "none",
                                                "affected_sectors": [],
                                                "reason_ko": "과거 전투 회고 기록으로 실시간 위협 아님",
                                            }
                                        ]
                                    },
                                    ensure_ascii=False,
                                ),
                            }
                        ],
                    }
                ],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        chain = FallbackClassifierChain(
            [GeminiArticleClassifier(api_key=fake_key, http_client=http_client)],
            min_interval_sec=0.0,
        )
        with factory() as session:
            stats = recalculate_map_incidents(session, apply=True, use_llm=True, classifier_chain=chain)
            session.commit()
            assert stats == {
                "apply": True,
                "total": 1,
                "map_eligible": 0,
                "map_excluded": 1,
                "use_llm": True,
                "ai_classified": 1,
            }

    with factory() as session:
        inc_after = session.get(Incident, inc_id)
        rec_after = session.get(SourceRecord, rec_id)
        assert inc_after is not None and rec_after is not None
        assert inc_after.map_eligible is False
        assert inc_after.map_exclusion_reason == "ai_excluded_historical"
        assert inc_after.region is None
        assert rec_after.normalized_payload is not None
        assert rec_after.normalized_payload["ai_classification"]["exclude_reason"] == "historical_event"

    # CLI without WAR_ALARM_GEMINI_API_KEY fails cleanly with non-zero exit code
    monkeypatch.delenv("WAR_ALARM_GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("WAR_ALARM_DATABASE_URL", f"sqlite:///{tmp_path / 'cli_missing.db'}")
    monkeypatch.setenv("WAR_ALARM_TEST_DATABASE_URL", f"sqlite:///{tmp_path / 'cli_missing_test.db'}")
    exit_code = cli_main(["incidents", "recalculate-map", "--use-llm"])
    assert exit_code == 1


def test_recalculate_map_use_llm_preserves_per_record_classifications_and_cli_dry_run_notice(
    sqlite_engine_and_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """[P1] Separate per-record LLM classification preserves each linked article's location/verdict."""
    from war_alarm import cli as cli_module

    _, factory = sqlite_engine_and_factory
    now = utc_now()
    fake_key = "".join(["AI", "za", "Test", "Per", "Rec", "Only", "0123456789", "XyZw"])

    with factory() as session:
        src1 = Source(
            id="kr-yonhap-nk-rss",
            name="연합뉴스",
            url="https://www.yna.co.kr/rss/northkorea.xml",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            poll_interval_seconds=300,
            is_enabled=True,
            is_official=False,
            created_at=now,
        )
        src2 = Source(
            id="intl-bbc-asia-rss",
            name="BBC Asia",
            url="https://feeds.bbci.co.uk/news/world/asia/rss.xml",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            poll_interval_seconds=300,
            is_enabled=True,
            is_official=False,
            created_at=now,
        )
        rec1 = SourceRecord(
            source_id="kr-yonhap-nk-rss",
            external_id="REC-OCCURRED-1",
            url="https://www.yna.co.kr/1",
            title="북한 평양 순안 일대 탄도미사일 발사",
            body_or_summary="합참은 북한이 평양 순안 일대에서 탄도미사일을 발사했다고 발표했다.",
            published_at=now - timedelta(minutes=20),
            observed_at=now - timedelta(minutes=18),
            dedupe_key="rec-occurred-1",
            normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED,
            normalized_payload={"record_id": 1},
        )
        rec2 = SourceRecord(
            source_id="intl-bbc-asia-rss",
            external_id="REC-MENTIONED-2",
            url="https://www.bbc.com/2",
            title="Diplomats in Seoul condemn North Korean missile test",
            body_or_summary="Foreign ministry officials in Seoul denounced the launch at a routine briefing.",
            published_at=now - timedelta(minutes=10),
            observed_at=now - timedelta(minutes=8),
            dedupe_key="rec-mentioned-2",
            normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED,
            normalized_payload={"record_id": 2},
        )
        session.add_all([src1, src2, rec1, rec2])
        session.flush()

        inc = Incident(
            representative_title="북한 평양 순안 일대 탄도미사일 발사",
            summary="합참은 북한이 평양 순안 일대에서 탄도미사일을 발사했다고 발표했다.",
            incident_type="missile",
            region="순안",
            report_kind="event",
            map_eligible=True,
            map_exclusion_reason=None,
            severity=SeverityLevel.HIGH,
            verification_status=VerificationStatus.MULTI_SOURCE_CONFIRMED,
            status=IncidentStatus.ACTIVE,
            first_observed_at=now - timedelta(minutes=18),
            last_observed_at=now - timedelta(minutes=8),
            event_time=now - timedelta(minutes=20),
            created_at=now - timedelta(minutes=18),
            updated_at=now - timedelta(minutes=8),
        )
        session.add(inc)
        session.flush()
        session.add_all(
            [
                IncidentSource(
                    incident_id=inc.id,
                    source_record_id=rec1.id,
                    link_reason="initial",
                    linked_at=now - timedelta(minutes=18),
                ),
                IncidentSource(
                    incident_id=inc.id,
                    source_record_id=rec2.id,
                    link_reason="cluster",
                    linked_at=now - timedelta(minutes=8),
                ),
            ]
        )
        session.commit()
        inc_id, rec1_id, rec2_id = inc.id, rec1.id, rec2.id

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        items = json.loads(body["input"].split("\n", 1)[1])
        results: list[dict[str, Any]] = []
        for item in items:
            if item["id"] == rec1_id:
                results.append(
                    {
                        "id": rec1_id,
                        "is_active_risk": True,
                        "exclude_reason": "none",
                        "report_kind": "event",
                        "risk_domain": "war_geopolitics",
                        "incident_type": "missile",
                        "theater": "korea_peninsula",
                        "event_location": "순안",
                        "location_role": "occurred_at",
                        "severity_hint": "high",
                        "market_relevance": "medium",
                        "affected_sectors": ["방산"],
                        "reason_ko": "원문1: 평양 순안 탄도미사일 발사 현장",
                    }
                )
            else:
                results.append(
                    {
                        "id": rec2_id,
                        "is_active_risk": True,
                        "exclude_reason": "none",
                        "report_kind": "reaction",
                        "risk_domain": "war_geopolitics",
                        "incident_type": "missile",
                        "theater": "korea_peninsula",
                        "event_location": "서울",
                        "location_role": "mentioned",
                        "severity_hint": "caution",
                        "market_relevance": "low",
                        "affected_sectors": ["외교·안보"],
                        "reason_ko": "원문2: 서울 외교부 브리핑 반응 기사",
                    }
                )
        return httpx.Response(
            200,
            json={
                "id": "v1_per_rec",
                "status": "completed",
                "steps": [
                    {
                        "type": "model_output",
                        "content": [{"type": "text", "text": json.dumps({"results": results}, ensure_ascii=False)}],
                    }
                ],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        chain = FallbackClassifierChain(
            [GeminiArticleClassifier(api_key=fake_key, http_client=http_client)],
            min_interval_sec=0.0,
        )
        with factory() as session:
            stats = recalculate_map_incidents(session, apply=True, use_llm=True, classifier_chain=chain)
            session.commit()
            assert stats == {
                "apply": True,
                "total": 1,
                "map_eligible": 1,
                "map_excluded": 0,
                "use_llm": True,
                "ai_classified": 2,
            }

    with factory() as session:
        inc_after = session.get(Incident, inc_id)
        r1 = session.get(SourceRecord, rec1_id)
        r2 = session.get(SourceRecord, rec2_id)
        assert inc_after is not None and r1 is not None and r2 is not None
        assert inc_after.map_eligible is True
        assert inc_after.region == "순안"
        assert inc_after.map_exclusion_reason is None

        p1 = r1.normalized_payload
        p2 = r2.normalized_payload
        assert isinstance(p1, dict) and isinstance(p2, dict)
        assert p1["location_role"] == "occurred_at"
        assert p1["primary_region"] == "순안"
        assert p1["map_eligible"] is True
        assert p1["ai_classification"]["reason_ko"] == "원문1: 평양 순안 탄도미사일 발사 현장"

        assert p2["location_role"] == "mentioned"
        assert p2["primary_region"] == "서울"
        assert p2["map_eligible"] is False
        assert p2["ai_classification"]["reason_ko"] == "원문2: 서울 외교부 브리핑 반응 기사"

    # CLI help and dry-run stdout document that --use-llm issues external requests even in dry-run mode
    capsys.readouterr()
    with pytest.raises(SystemExit):
        cli_main(["incidents", "recalculate-map", "--help"])
    help_captured = capsys.readouterr()
    assert "recalculate-map" in help_captured.out
    assert "issues live external Gemini API requests" in help_captured.out

    monkeypatch.setenv("WAR_ALARM_DATABASE_URL", f"sqlite:///{tmp_path / 'cli_dry_note.db'}")
    monkeypatch.setenv("WAR_ALARM_TEST_DATABASE_URL", f"sqlite:///{tmp_path / 'cli_dry_note_test.db'}")
    monkeypatch.setattr(
        cli_module,
        "recalculate_map_incidents",
        lambda *args, **kwargs: {
            "apply": False,
            "total": 1,
            "map_eligible": 1,
            "map_excluded": 0,
            "use_llm": True,
            "ai_classified": 1,
        },
    )
    capsys.readouterr()
    dry_exit = cli_main(["incidents", "recalculate-map", "--use-llm"])
    assert dry_exit == 0
    captured = capsys.readouterr()
    assert "external LLM API requests and local cache writes are not rolled back" in captured.out

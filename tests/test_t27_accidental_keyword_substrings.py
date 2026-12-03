"""T27 Step 8: crisis keywords must not fire across the boundary of two unrelated Hangul words.

Root cause of the "이재원" report: the article's venue "불교전통문화공연장" contains the HIGH keyword "교전"
(불교|전통). The person's name was never involved. Two more real titles in the local DB shared the cause
("학교전담경찰관" -> 학교|전담). Real texts are used below, no single-case hardcoding.
"""

from __future__ import annotations

import pytest

import war_alarm.api  # noqa: F401  (import order: web.router needs the api package initialised first)
from war_alarm.domain.enums import SeverityLevel
from war_alarm.engine.rules import evaluate_record_severity
from war_alarm.pipeline.normalizer import (
    RecordNormalizer,
    split_accidental_compounds,
    strip_figurative_crisis_metaphors,
)
from war_alarm.web.router import classify_risk_domain

# (title, body) taken from local records #717024, #726396 (incident 7703) and incident 8083.
REAL_FALSE_POSITIVES = [
    (
        "희망조약돌 이재원 이사장, 서울시의회의장상 수상",
        "사단법인 희망조약돌은 이재원 이사장이 지난 25일 서울 한국불교역사문화기념관 불교전통문화공연장에서 열린 "
        "서울노인복지센터 송년 행사 ‘좋은인연’에서 서울시의회의장상을 받았다고 1일 밝혔다. 희망조약돌은 지난해 "
        "서울노인복지센터와 협약을 맺고 정기지원사업으로 취약계층 어르신 대상 요리프로그램을 후원해 왔다.",
    ),
    (
        "인천경찰청, 세종시 교직원 피습에 학교전담경찰관 소집회의",
        "인천경찰청은 1일 학생 대상 범죄와 학교폭력을 예방하기 위해 일선 경찰서 학교전담경찰관(SPO) 팀장들이 참석...",
    ),
    (
        "허술한 학교 보안… 학생 보호인력 80% 자원봉사자에 의존",
        "교원 단체 등은 “학교별 학교전담경찰관(SPO) 1명을 배치하고 이를 위한 인력, 예산 확보에 나서야 한다”고 주장했다.",
    ),
]


@pytest.mark.parametrize(("title", "body"), REAL_FALSE_POSITIVES)
def test_real_titles_no_longer_match_gyojeon_keyword(title: str, body: str) -> None:
    text = f"{title}\n\n{body}"
    assert "교전" in text  # the substring really is there...
    assert "교전" not in strip_figurative_crisis_metaphors(text)  # ...but not as a word
    _incident_type, keywords = RecordNormalizer._classify_incident_and_keywords(text)
    assert "교전" not in keywords
    severity, matched, _reason = evaluate_record_severity(text, base_incident_type="general_alert")
    assert "교전" not in matched
    assert severity not in (SeverityLevel.CRITICAL, SeverityLevel.HIGH)


@pytest.mark.parametrize(
    "text",
    [
        "북한군과 우리 군이 서해 NLL 인근에서 교전을 벌였다",
        "남북교전 가능성에 합참 경계태세 강화",
        "국지교전 발생 우려…군 대비태세",
        "해상에서 총격교전이 발생했다",
        "무력교전 직전까지 갔다",
        "상호교전 끝에 병력이 철수했다",
        "군사교전 징후 포착",
    ],
)
def test_genuine_military_engagement_still_matches(text: str) -> None:
    assert "교전" in strip_figurative_crisis_metaphors(text)
    severity, matched, _reason = evaluate_record_severity(text, base_incident_type="border_clash")
    assert "교전" in matched
    assert severity in (SeverityLevel.CRITICAL, SeverityLevel.HIGH, SeverityLevel.CAUTION)


def test_split_keeps_other_keywords_in_the_same_word() -> None:
    # "종교전쟁": the boundary is split, but "전쟁" still matches on its own.
    assert split_accidental_compounds("종교전쟁") == "종교 전쟁"
    assert "전쟁" in split_accidental_compounds("종교전쟁")
    assert split_accidental_compounds("외교전문가") == "외교 전문가"
    assert split_accidental_compounds("재개발사업") == "재개발 사업"
    # genuine compounds are untouched
    for word in ("시험발사", "미사일 발사", "남북교전", "국지교전"):
        assert split_accidental_compounds(word) == word
    assert split_accidental_compounds(None) == ""


def test_display_domain_fallback_ignores_accidental_gyojeon() -> None:
    domain = classify_risk_domain("general_alert", "불교전통문화공연장 송년 행사", "")
    assert domain["key"] != "war_military"
    assert classify_risk_domain("border_clash", "서해 교전", "")["key"] == "war_military"


# ---- Step 9: a global hub that only stands in for a more specific place must be shown as unverified -------------------

from war_alarm.pipeline.normalizer import overseas_hub_standin_conflict  # noqa: E402


@pytest.mark.parametrize(
    ("hub", "event_location"),
    [
        ("모스크바", "러시아 캄차카반도 옐리조보"),  # incident 5831: Kamchatka quake drawn on Moscow
        ("모스크바", "러시아 캄차카반도 해역"),  # incident 6688
        ("워싱턴 D.C.", "알래스카 애투섬 인근"),  # incident 6685: Attu Island quake drawn on Washington
        ("워싱턴 D.C.", "플로리다주"),  # incident 4866
        ("워싱턴 D.C.", "우간다"),  # incident 5728: Uganda vaccine trial drawn on Washington
        ("브뤼셀", "Canada"),  # incident 7767
        ("테헤란", "Kuwait"),  # incident 5400
    ],
)
def test_hub_standin_conflict_for_real_ai_locations(hub: str, event_location: str) -> None:
    assert overseas_hub_standin_conflict(hub, event_location) is True


@pytest.mark.parametrize(
    ("hub", "event_location"),
    [
        ("워싱턴 D.C.", "United States"),
        ("워싱턴 D.C.", "USA"),
        ("워싱턴 D.C.", "미국"),
        ("모스크바", "Russia"),
        ("모스크바", "모스크바 외곽"),
        ("텔아비브", "텔아비브 북부"),
        ("호르무즈 해협", "호르무즈 해협 인근"),
        ("서울", "경기"),  # Korean regions are never hub stand-ins
        ("모스크바", None),
        (None, "러시아"),
    ],
)
def test_hub_standin_no_conflict_when_location_is_the_hub_itself(hub, event_location) -> None:
    assert overseas_hub_standin_conflict(hub, event_location) is False



@pytest.fixture
def sqlite_factory():
    from sqlalchemy import BigInteger, Integer, create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from war_alarm.db.base import Base

    modified = []
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(col.type, "_variant_mapping", {}):
                modified.append((col, col.type))
                col.type = col.type.with_variant(Integer, "sqlite")
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    try:
        yield engine, factory
    finally:
        engine.dispose()
        for col, original in modified:
            col.type = original


@pytest.mark.anyio
async def test_map_api_flags_country_hub_standin_as_needs_review(sqlite_factory) -> None:
    from datetime import timedelta

    from httpx import ASGITransport, AsyncClient

    from war_alarm.api.app import create_app
    from war_alarm.config import Settings
    from war_alarm.db.models import Incident, IncidentSource, SourceRecord
    from war_alarm.domain.enums import IncidentStatus, SeverityLevel, VerificationStatus
    from war_alarm.domain.keys import utc_now

    engine, factory = sqlite_factory
    now = utc_now()
    cases = [
        # (title, hub region, AI event_location, expected needs_review)
        ("러시아 극동 캄차카반도서 규모 6.7 지진", "모스크바", "러시아 캄차카반도 옐리조보", True),
        ("美 알래스카 애투섬 인근서 규모 7.5 지진", "워싱턴 D.C.", "알래스카 애투섬 인근", True),
        ("美 극초음속 미사일 첫 실전 배치", "워싱턴 D.C.", "United States", False),
        ("모스크바 외곽 변전소 드론 공격", "모스크바", "모스크바 외곽", False),
    ]
    with factory() as session:
        for idx, (title, region, loc, _expect) in enumerate(cases):
            ts = now - timedelta(hours=5 + 40 * idx)  # far apart so the clusterer keeps them separate
            inc = Incident(
                representative_title=title,
                summary=title,
                incident_type="natural_disaster" if "지진" in title else "missile",
                region=region,
                severity=SeverityLevel.HIGH,
                verification_status=VerificationStatus.SINGLE_SOURCE,
                status=IncidentStatus.ACTIVE,
                first_observed_at=ts,
                last_observed_at=ts,
                event_time=ts,
                created_at=ts,
                updated_at=ts,
                map_eligible=True,
                report_kind="event",
            )
            session.add(inc)
            session.flush()
            rec = SourceRecord(
                source_id=f"t27-src-{idx}",
                title=title,
                dedupe_key=f"t27-hub-{idx}",
                observed_at=ts,
                published_at=ts,
                normalized_payload={
                    "theater": "global",
                    "location_role": "occurred_at",
                    "map_eligible": True,
                    "primary_region": region,
                    "report_kind": "event",
                    "ai_classification": {"event_location": loc, "theater": "global", "is_active_risk": True},
                },
            )
            session.add(rec)
            session.flush()
            session.add(IncidentSource(incident_id=inc.id, source_record_id=rec.id, link_reason="{}", linked_at=ts))
        session.commit()

    app = create_app(Settings(environment="testing"))
    app.state.engine = engine
    app.state.session_factory = factory
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        resp = await client.get("/api/v1/map/incidents?days=7&scope=global")
    assert resp.status_code == 200
    by_title = {item["title"]: item for item in resp.json()["incidents"]}
    for title, region, _loc, expect in cases:
        item = by_title[title]
        assert item["region"] == region
        assert item["needs_review"] is expect, (title, item["needs_review"])

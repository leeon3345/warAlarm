"""T20 Step 3: display-time incident grouping (no DB or API change)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import war_alarm.api  # noqa: F401  (import order: api.app must load before web.router)
from war_alarm.api.app import create_app
from war_alarm.config import Settings
from war_alarm.db.base import Base
from war_alarm.db.models import Incident
from war_alarm.domain.enums import IncidentStatus, SeverityLevel, VerificationStatus
from war_alarm.domain.keys import utc_now
from war_alarm.web.display import (
    card_status,
    group_incident_items,
    incident_type_label,
    same_incident_group,
    title_key_nouns,
)
from war_alarm.web.router import _group_domain_key, build_feed_groups

NOW = datetime(2026, 11, 25, 0, 0, tzinfo=timezone.utc)


def _item(
    inc_id: int,
    title: str,
    *,
    hours_ago: float,
    severity: str = "high",
    region: str | None = "울릉도",
    incident_type: str = "air_raid",
    risk_domain: str = "war_geopolitics",
    report_kind: str = "event",
    corrected: bool = False,
) -> dict[str, Any]:
    when = (NOW - timedelta(hours=hours_ago)).isoformat()
    return {
        "id": inc_id,
        "representative_title": title,
        "summary": None,
        "incident_type": incident_type,
        "region": region,
        "risk_domain": risk_domain,
        "severity": SeverityLevel(severity),
        "report_kind": report_kind,
        "event_time": when,
        "last_observed_at": when,
        "sources_count": 2,
        "corrected_at": when if corrected else None,
        "correction_note": "정정" if corrected else None,
    }


# The real Ulleungdo story (titles from incidents #2379 / #2855 / #2750 / #2711 / #2805).
ULLEUNG = [
    _item(2379, "러 군용기, 울릉도 코앞까지 접근…주민 대피 사이렌 울려", hours_ago=19, severity="critical"),
    _item(2855, "러 군용기, 울릉도 영공 1km앞 근접… 경계경보 첫 발령", hours_ago=4.5),
    _item(2750, "러 군용기, 3번째 KADIZ 무단 진입… 영공 1km 앞 초 근접 비행에 경계경보 발령", hours_ago=11, incident_type="missile"),
    _item(2711, "[단독]러 폭격기, 울릉도 영공 5km 앞 초근접 - 채널A", hours_ago=14, incident_type="force_protection"),
    _item(2805, "잘못 보낸 '북한 항공기' 경보 문자…\"전쟁 났나\" 당황", hours_ago=8.5, report_kind="correction"),
]
UNRELATED = [
    _item(3291, "빗썸, 해킹 피해 추가 확인…보름 동안 해킹 사실 몰랐다", hours_ago=13, region=None, incident_type="cyber_attack", risk_domain="cyber_security"),
    _item(3311, "평양의 스위스 외교사무소 한달만에 폐쇄…北 “48시간내 떠나라”", hours_ago=16, region="평양", incident_type="force_protection"),
]


def test_same_story_collapses_to_one_card_with_the_highest_severity_representative() -> None:
    groups = group_incident_items([*ULLEUNG, *UNRELATED], domain_of=_group_domain_key)
    assert len(groups) == 3, "7 incidents -> Ulleungdo story + cyber + Pyongyang"
    story = groups[0]
    assert story["rep"]["id"] == 2379 and story["size"] == 5
    assert [m["id"] for m in story["members"]] == [2855, 2805, 2750, 2711], "members newest first"
    assert story["corrected"] is True, "a correction report anywhere in the group surfaces on the card"


def test_representative_is_newest_on_severity_tie() -> None:
    items = [
        _item(1, "러 군용기 울릉도 영공 접근", hours_ago=10),
        _item(2, "러 군용기 울릉도 영공 재접근", hours_ago=2),
    ]
    (group,) = group_incident_items(items, domain_of=_group_domain_key)
    assert group["rep"]["id"] == 2 and [m["id"] for m in group["members"]] == [1]


@pytest.mark.parametrize(
    ("other", "expected"),
    [
        (_item(9, "러 군용기 영공 접근", hours_ago=60), False),  # more than 36h from #2379 (19h ago)
        (_item(9, "러 군용기 영공 접근", hours_ago=19, region="서울"), False),  # different region
        (_item(9, "러 군용기 영공 접근", hours_ago=19, region=None), False),  # unlocated never groups
        (_item(9, "러 군용기 영공 접근", hours_ago=19, risk_domain="cyber_security", incident_type="cyber_attack"), False),
        (_item(9, "전혀 다른 소식입니다", hours_ago=19, incident_type="missile"), False),  # no shared noun, different type
        (_item(9, "전혀 다른 소식입니다", hours_ago=19), True),  # same place + same type
        (_item(9, "러 군용기 영공 접근", hours_ago=19, incident_type="missile"), True),  # shared noun
        # NOTE: 'evacuation' maps to the civil_defense domain, so it never groups with war_military items.
        (_item(9, "러 군용기 영공 접근", hours_ago=19, incident_type="evacuation"), False),
    ],
)
def test_grouping_criteria(other: dict[str, Any], expected: bool) -> None:
    base = ULLEUNG[0]
    assert same_incident_group(base, other, domain_of=_group_domain_key) is expected


def test_region_name_alone_is_not_a_shared_noun() -> None:
    nouns = title_key_nouns("울릉도 주민 대피 사이렌", "울릉도")
    assert "울릉" not in nouns and "울릉도" not in nouns


def test_grouping_never_mutates_or_drops_items() -> None:
    items = [*ULLEUNG, *UNRELATED]
    before = [dict(i) for i in items]
    groups = group_incident_items(items, domain_of=_group_domain_key)
    flat = [g["rep"]["id"] for g in groups] + [m["id"] for g in groups for m in g["members"]]
    assert sorted(flat) == sorted(i["id"] for i in items)
    assert items == before


def test_group_order_follows_feed_order_of_first_member() -> None:
    groups = group_incident_items([*UNRELATED, *ULLEUNG], domain_of=_group_domain_key)
    assert [g["rep"]["id"] for g in groups] == [3291, 3311, 2379]


def test_one_status_chip_per_card() -> None:
    base = {"ai_classification": {"is_active_risk": True}, "latest_action": "operator_review"}
    assert card_status(base)["label"] == "운영자 확인 필요", "operator review beats 'AI 위험 확인' (they read as a contradiction)"
    assert card_status({**base, "ai_classification": {"ai_dissent": True}})["label"] == "AI 이견"
    assert card_status({"ai_classification": {"is_active_risk": True}, "latest_action": "urgent_alert"})["label"] == "긴급 알림 발송"
    assert card_status({"ai_classification": {"is_active_risk": False}})["label"] == "AI 비위험 판단"
    assert card_status({}) is None


def test_type_labels_are_korean_with_raw_fallback() -> None:
    assert incident_type_label("air_raid") == "공습·영공"
    assert incident_type_label("something_new") == "something_new"
    assert incident_type_label(None) == "미상"


# ---------------------------------------------------------------------------
# Rendering (SQLite app): feed fragment + detail "related reports"
# ---------------------------------------------------------------------------
@pytest.fixture
def seeded_app(tmp_path: Path) -> Any:
    modified: list[tuple[Any, Any]] = []
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(col.type, "_variant_mapping", {}):
                modified.append((col, col.type))
                col.type = col.type.with_variant(Integer, "sqlite")
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    now = utc_now()
    rows = [
        ("러 군용기, 울릉도 코앞까지 접근…경고 사이렌 울려", "air_raid", "울릉도", SeverityLevel.CRITICAL, 5),
        ("러 군용기, 울릉도 영공 1km앞 근접… 경계경보 첫 발령", "air_raid", "울릉도", SeverityLevel.HIGH, 3),
        ("[단독]러 폭격기, 울릉도 영공 5km 앞 초근접", "force_protection", "울릉도", SeverityLevel.HIGH, 4),
        ("서해 풍랑주의보 발효", "natural_disaster", "백령도", SeverityLevel.CAUTION, 2),
    ]
    with factory() as session:
        for title, inc_type, region, sev, hrs in rows:
            session.add(
                Incident(
                    representative_title=title,
                    summary=title,
                    incident_type=inc_type,
                    region=region,
                    report_kind="event",
                    map_eligible=True,
                    severity=sev,
                    verification_status=VerificationStatus.MULTI_SOURCE_CONFIRMED,
                    status=IncidentStatus.ACTIVE,
                    first_observed_at=now - timedelta(hours=hrs),
                    last_observed_at=now - timedelta(hours=hrs),
                    event_time=now - timedelta(hours=hrs),
                )
            )
        session.commit()
    settings = Settings(
        environment="testing",
        database_url=f"sqlite:///{tmp_path / 't20g.db'}",
        test_database_url=f"sqlite:///{tmp_path / 't20g_test.db'}",
    )
    app = create_app(settings)
    app.state.engine = engine
    app.state.session_factory = factory
    try:
        yield app
    finally:
        engine.dispose()
        for col, orig in modified:
            col.type = orig


@pytest.mark.anyio
async def test_dashboard_and_fragment_render_grouped_cards_and_detail_lists_related(seeded_app: Any) -> None:
    async with seeded_app.router.lifespan_context(seeded_app):
        async with AsyncClient(transport=ASGITransport(app=seeded_app), base_url="http://testserver") as client:
            page = await client.get("/?window=24h&scope=all")
            assert page.status_code == 200
            html = page.text
            assert html.count('class="incident-item"') == 2, "3 Ulleungdo incidents fold into 1 card + the Baengnyeong card"
            assert "관련 보도 2건" in html
            assert "사건 4건 · 카드 2장" in html
            assert "공습·영공" in html and 'title="air_raid"' in html, "Korean label shown, raw enum kept as tooltip"

            frag = await client.get("/ui/incident-feed?window_hours=24&scope=all&limit=30&exclude_info=true&exclude_low=true")
            assert frag.status_code == 200
            body = frag.json()
            assert body["incident_count"] == 4 and body["card_count"] == 2
            assert body["has_more"] is False and "관련 보도 2건" in body["html"]

            bad = await client.get("/ui/incident-feed?cursor=not-a-cursor")
            assert bad.status_code == 400

            # The JSON API contract is unchanged: still one item per incident, no grouping.
            api = await client.get("/api/v1/incidents?window_hours=24&scope=all&limit=30")
            assert len(api.json()["items"]) == 4

            detail = await client.get("/incidents/1")
            related = detail.text.split('id="incident-related-reports"')[1].split("</section>")[0]
            assert "같은 묶음의 다른 보도" in detail.text
            assert "[2]" in related and "[3]" in related and "[4]" not in related

            solo = await client.get("/incidents/4")
            assert 'id="incident-related-reports"' not in solo.text


def test_build_feed_groups_assigns_domain_key() -> None:
    groups = build_feed_groups([*ULLEUNG[:2], *UNRELATED[:1]])
    assert {g["domain_key"] for g in groups} == {"war_military", "cyber_hacking"}

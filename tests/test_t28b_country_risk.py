"""T28-B Step 1: 보도 기반 국가별 위험 순위 (mapping, ranking, API, dashboard wiring)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import war_alarm.api  # noqa: F401  (import order: avoids the web<->api circular import)
from war_alarm.analysis import country_risk as cr
from war_alarm.api.app import create_app
from war_alarm.api.schemas.analysis import CountryRiskResponse
from war_alarm.config import Settings
from war_alarm.db.base import Base
from war_alarm.db.models import Incident
from war_alarm.domain.enums import IncidentStatus, SeverityLevel

NOW = datetime(2026, 12, 3, 9, 0, tzinfo=timezone.utc)
TEMPLATE = Path("src/war_alarm/web/templates/dashboard.html")


def _rec(iid: int, region: str, sev: str, hours_ago: float = 2.0, title: str = "") -> dict:
    return {
        "incident_id": iid,
        "title": title or f"사건 {iid}",
        "severity": sev,
        "region": region,
        "last_observed_at": (NOW - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


# ----------------------------------------------------------------------------------------- country mapping
def test_every_global_hub_and_chokepoint_has_a_country_or_group() -> None:
    assert cr.all_hub_keys_mapped() == []


@pytest.mark.parametrize(
    ("region", "country"),
    [
        ("키이우", "우크라이나"),
        ("kyiv", "우크라이나"),  # gazetteer aliases resolve too
        ("워싱턴 D.C.", "미국"),
        ("괌", "미국"),
        ("호르무즈 해협", "해상 요충지"),
        ("평양", "북한"),
        ("풍계리", "북한"),
        ("개성", "북한"),
        ("판문점", "대한민국"),
        ("서울", "대한민국"),
        ("동해", None),  # a sea is not a country
        ("위치 미상", None),
        (None, None),
        ("없는 지명", None),
    ],
)
def test_country_of_region(region, country) -> None:
    assert cr.country_of_region(region) == country


# ----------------------------------------------------------------------------------------------- ranking
def test_ranking_sorts_by_score_and_reports_counts_and_top_incident() -> None:
    located = [
        _rec(1, "키이우", "critical", title="키이우 미사일"),
        _rec(2, "키이우", "high"),
        _rec(3, "테헤란", "high"),
        _rec(4, "테헤란", "high"),
        _rec(5, "테헤란", "high"),
        _rec(6, "런던", "high"),
        _rec(7, "런던", "caution"),  # caution does not score
    ]
    out = cr.rank_countries(located)
    rows = out["rows"]
    assert [r["country"] for r in rows] == ["우크라이나", "이란", "영국"]
    assert [r["rank"] for r in rows] == [1, 2, 3]
    ukr = rows[0]
    assert ukr["score"] == 33.0 and ukr["count"] == 2 and ukr["critical"] == 1 and ukr["high"] == 1
    assert ukr["top_severity"] == "critical" and ukr["top_severity_label"] == "심각"
    assert ukr["top_incident"]["incident_id"] == 1 and ukr["top_incident"]["title"] == "키이우 미사일"
    assert rows[1]["score"] == 24.0 and rows[2]["score"] == 8.0 and rows[2]["count"] == 1  # caution not counted
    assert ukr["incident_ids"] == [1, 2]
    assert out["total_countries"] == 3 and "점수" in out["score_note"]


def test_ties_break_by_critical_then_count_then_recency_then_name() -> None:
    # 25 points each: one critical (A) vs three high+1 (B has 8*3=24, so use 8*… construct exact ties)
    located = [
        _rec(1, "런던", "critical", hours_ago=5),  # 영국: 25, 1 critical
        _rec(2, "파리", "high", hours_ago=1), _rec(3, "파리", "high", hours_ago=1),
        _rec(4, "파리", "high", hours_ago=1), _rec(5, "파리", "high", hours_ago=1),  # 프랑스: 32
    ]
    assert [r["country"] for r in cr.rank_countries(located)["rows"]] == ["프랑스", "영국"]
    # exact tie 16 vs 16, same critical (0) and count (2): newer event wins, then name
    located = [
        _rec(1, "로마", "high", hours_ago=10), _rec(2, "로마", "high", hours_ago=9),
        _rec(3, "마드리드", "high", hours_ago=3), _rec(4, "마드리드", "high", hours_ago=4),
        _rec(5, "베를린", "high", hours_ago=3), _rec(6, "베를린", "high", hours_ago=4),
    ]
    order = [r["country"] for r in cr.rank_countries(located)["rows"]]
    assert order == ["독일", "스페인", "이탈리아"]  # 독일/스페인 same recency -> name asc; 이탈리아 older


def test_critical_beats_more_high_events_at_equal_score() -> None:
    # 1 critical = 25 > 3 high = 24; and an exact tie of 24 (3 high) vs 24 would fall to count/recency
    out = cr.rank_countries([_rec(1, "런던", "critical")] + [_rec(i, "파리", "high") for i in range(2, 5)])
    assert [r["country"] for r in out["rows"]] == ["영국", "프랑스"]


def test_empty_data_and_top_n_cut() -> None:
    out = cr.rank_countries([], [])
    assert out["rows"] == [] and out["total_countries"] == 0
    assert out["unattributed"]["unknown_count"] == 0 and out["unattributed"]["chokepoint_count"] == 0
    hubs = ["키이우", "모스크바", "테헤란", "베이징", "도쿄", "런던", "파리", "베를린", "로마", "마드리드", "카이로", "앙카라"]
    out = cr.rank_countries([_rec(i + 1, h, "high") for i, h in enumerate(hubs)])
    assert len(out["rows"]) == cr.TOP_N == 10 and out["total_countries"] == 12


def test_unattributed_incidents_are_counted_separately() -> None:
    located = [_rec(1, "호르무즈 해협", "critical"), _rec(2, "호르무즈 해협", "high"), _rec(3, "알 수 없는 곳", "high"), _rec(4, "런던", "high")]
    unlocated = [_rec(10, "위치 미상", "high"), _rec(11, "위치 미상", "critical"), _rec(12, "위치 미상", "caution")]
    out = cr.rank_countries(located, unlocated)
    assert [r["country"] for r in out["rows"]] == ["영국"]
    assert out["unattributed"]["chokepoint_count"] == 2
    assert out["unattributed"]["unknown_count"] == 3  # one located-but-unmapped + two alert-grade unlocated (caution ignored)
    assert out["unattributed"]["unknown_incident_ids"] == [3, 10, 11]


def test_baseline_delta_scales_the_seven_day_average_to_the_window() -> None:
    located = [_rec(1, "키이우", "critical"), _rec(2, "키이우", "high")]  # 33 now
    base = [{"region": "키이우", "severity": "critical", "title": "", "summary": ""} for _ in range(7)]  # 175 over 7d
    out = cr.rank_countries(located, baseline_events=base, window_hours=24, baseline_days_covered=7.0)
    row = out["rows"][0]
    assert out["baseline_ready"] is True
    assert row["baseline_score"] == 25.0  # 175 / 7 days * 1 day
    assert row["delta"] == 8.0
    out = cr.rank_countries(located, baseline_events=base, window_hours=24, baseline_days_covered=2.0)
    assert out["baseline_ready"] is False and out["rows"][0]["delta"] is None and "축적" in out["baseline_note"]


# --------------------------------------------------------------------------------------------- API + page
@pytest.fixture
def sqlite_factory():
    modified = []
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(col.type, "_variant_mapping", {}):
                modified.append((col, col.type))
                col.type = col.type.with_variant(Integer, "sqlite")
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    try:
        yield engine, factory
    finally:
        engine.dispose()
        for col, original in modified:
            col.type = original


def _app(sqlite_factory):
    engine, factory = sqlite_factory
    app = create_app(Settings(environment="testing"))
    app.state.engine = engine
    app.state.session_factory = factory
    return app


def _client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


def _incident(region: str, sev: SeverityLevel, title: str, hours_ago: float, *, eligible: bool = True) -> Incident:
    at = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    return Incident(
        representative_title=title, incident_type="missile", region=region, report_kind="event", map_eligible=eligible,
        first_observed_at=at, last_observed_at=at, event_time=at, severity=sev, status=IncidentStatus.ACTIVE,
    )


@pytest.mark.anyio
async def test_country_risk_api_ranks_real_rows_and_is_diagnostics_free(sqlite_factory) -> None:
    _, factory = sqlite_factory
    with factory() as s:
        s.add(_incident("키이우", SeverityLevel.CRITICAL, "키이우 미사일 공습", 2))
        s.add(_incident("키이우", SeverityLevel.HIGH, "키이우 드론 공습", 3))
        s.add(_incident("테헤란", SeverityLevel.HIGH, "테헤란 폭발", 4))
        s.commit()
    async with _client(_app(sqlite_factory)) as c:
        resp = await c.get("/api/v1/analysis/country-risk?hours=24")
        empty_bad = await c.get("/api/v1/analysis/country-risk?hours=0")
    assert resp.status_code == 200 and empty_bad.status_code == 422
    data = resp.json()
    CountryRiskResponse.model_validate(data)
    assert [r["country"] for r in data["rows"]][:2] == ["우크라이나", "이란"]
    assert data["rows"][0]["top_incident"]["title"].startswith("키이우")
    assert data["baseline_ready"] is False  # data younger than 3 days -> no invented comparison
    blob = str(data).lower()
    for forbidden in ("traceback", "exception", "request_id", "webhook", "password"):
        assert forbidden not in blob


@pytest.mark.anyio
async def test_country_risk_api_with_no_incidents_returns_empty_table(sqlite_factory) -> None:
    async with _client(_app(sqlite_factory)) as c:
        resp = await c.get("/api/v1/analysis/country-risk")
    assert resp.status_code == 200 and resp.json()["rows"] == [] and resp.json()["window_hours"] == 168


def test_dashboard_shows_country_card_only_for_global_scope() -> None:
    tpl = TEMPLATE.read_text(encoding="utf-8")
    assert "{% if _card_scope == 'global' %}" in tpl and 'id="country-risk-card"' in tpl and 'id="tension-card"' in tpl
    assert tpl.index('id="country-risk-card"') < tpl.index('id="tension-card"') < tpl.index("{% endif %}", tpl.index('id="tension-card"'))
    assert "보도 기반 국가별 위험 순위" in tpl and "/api/v1/analysis/country-risk" in tpl
    assert "국가 미상" in tpl and "해상 요충지" in tpl and "전쟁 가능성" not in tpl
    assert "markersByIncidentId.get(id)" in tpl  # clicking a country moves the map to that country's markers

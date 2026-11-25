"""T20 Step 5: GPS jamming index (5-A) and the incident sensor-context card (5-B)."""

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
from war_alarm.db.models import Incident, TelemetrySnapshot
from war_alarm.domain.enums import IncidentStatus, SeverityLevel, VerificationStatus
from war_alarm.web.sensor_insight import (
    compute_gps_jamming_index,
    compute_incident_sensor_context,
    gps_index,
    gps_kpi,
    spark_points,
    summarize_gps,
)

NOW = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)


def _rows(days: int, per_day: int, low: int, checked: int) -> list[tuple[datetime, int, int]]:
    """Baseline rows older than the 6 h 'current' window."""
    out = []
    for d in range(1, days + 1):
        for k in range(per_day):
            out.append((NOW - timedelta(days=d, hours=k), low, checked))
    return out


def test_index_needs_ten_samples() -> None:
    assert gps_index(1, 9) is None
    assert gps_index(1, 10) == pytest.approx(0.1)


def test_normal_when_current_is_close_to_baseline() -> None:
    rows = _rows(7, 6, low=4, checked=100) + [(NOW - timedelta(hours=1), 5, 100), (NOW - timedelta(hours=2), 4, 100)]
    s = summarize_gps(rows, NOW)
    assert s["state"] == "normal" and s["baseline"] == pytest.approx(0.04)
    assert s["ratio"] == pytest.approx(0.045 / 0.04)
    assert gps_kpi(s)["sub"].startswith("평시 ×")


def test_suspect_needs_double_baseline_and_20_samples() -> None:
    base = _rows(7, 6, low=4, checked=100)
    hot = [(NOW - timedelta(hours=1), 12, 100), (NOW - timedelta(hours=2), 12, 100)]  # 12% vs 4% => x3
    assert summarize_gps(base + hot, NOW)["state"] == "suspect"
    assert "교란 의심" in gps_kpi(summarize_gps(base + hot, NOW))["sub"]
    # >= 2x but sample < 20 (and < 10 -> insufficient) must never flag
    tiny = [(NOW - timedelta(hours=1), 5, 12)]  # 41% but only 12 checked: index shown, sample < 20
    s = summarize_gps(base + tiny, NOW)
    assert s["ratio"] and s["ratio"] >= 2 and s["state"] == "normal"
    assert summarize_gps(base + [(NOW - timedelta(hours=1), 5, 9)], NOW)["state"] == "insufficient"


def test_baseline_missing_when_too_few_snapshots() -> None:
    rows = _rows(1, 5, low=4, checked=100) + [(NOW - timedelta(hours=1), 12, 100)]
    s = summarize_gps(rows, NOW)
    assert s["baseline"] is None and s["ratio"] is None and s["state"] == "normal"
    assert "기준선 수집 중 5/24" in gps_kpi(s)["sub"], "never claims 'suspect' without a trusted baseline"


def test_sparkline_skips_insufficient_hours_without_interpolation() -> None:
    assert spark_points([None, None, 0.1]) == ""
    pts = spark_points([0.1, None, 0.2, 0.1]).split()
    assert len(pts) == 3


# ---------------------------------------------------------------------------
@pytest.fixture
def app_and_factory(tmp_path: Path) -> Any:
    modified: list[tuple[Any, Any]] = []
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(col.type, "_variant_mapping", {}):
                modified.append((col, col.type))
                col.type = col.type.with_variant(Integer, "sqlite")
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    settings = Settings(
        environment="testing",
        database_url=f"sqlite:///{tmp_path / 't20s.db'}",
        test_database_url=f"sqlite:///{tmp_path / 't20s_test.db'}",
    )
    app = create_app(settings)
    app.state.engine = engine
    app.state.session_factory = factory
    try:
        yield app, factory
    finally:
        engine.dispose()
        for col, orig in modified:
            col.type = orig


def _snap(at: datetime, **kw: Any) -> TelemetrySnapshot:
    base = dict(scope="korea_impact", recorded_at=at, military_count=2, gps_low_nacp_count=4, gps_checked_count=100,
                warship_count=0, tanker_count=4, gfw_chn_fishing_hours=10.0, usd_krw=1300.0, kospi=2600.0)
    base.update(kw)
    return TelemetrySnapshot(**base)


def _incident(at: datetime, title: str = "울릉도 경계경보") -> Incident:
    return Incident(
        representative_title=title, summary=title, incident_type="air_raid", region="울릉도", report_kind="event",
        map_eligible=True, severity=SeverityLevel.HIGH, verification_status=VerificationStatus.MULTI_SOURCE_CONFIRMED,
        status=IncidentStatus.ACTIVE, first_observed_at=at, last_observed_at=at, event_time=at,
    )


def test_incident_context_before_collection_has_no_interpolation(app_and_factory: Any) -> None:
    _, factory = app_and_factory
    with factory() as session:
        session.add(_snap(NOW))  # collection starts "now"
        inc = _incident(NOW - timedelta(days=3))
        session.add(inc)
        session.commit()
        ctx = compute_incident_sensor_context(session, inc)
        assert ctx["status"] == "before_collection" and ctx["rows"] == []


def test_incident_context_compares_with_same_window_median(app_and_factory: Any) -> None:
    _, factory = app_and_factory
    event = NOW - timedelta(hours=1)
    with factory() as session:
        for d in range(0, 4):  # today + three previous days, one snapshot every 2h across the +-6h window
            for h in range(-6, 7, 2):
                mil = 9 if d == 0 else 2  # a spike only on the incident day
                session.add(_snap(event - timedelta(days=d) + timedelta(hours=h), military_count=mil))
        inc = _incident(event)
        session.add(inc)
        session.commit()
        ctx = compute_incident_sensor_context(session, inc)
        assert ctx["status"] == "ok" and ctx["baseline_days_used"] == 3
        mil_row = next(r for r in ctx["rows"] if r["key"] == "military_count")
        assert (mil_row["current_text"], mil_row["baseline_text"], mil_row["diff_text"]) == ("9.0", "2.0", "+7.0")
        gps_row = next(r for r in ctx["rows"] if r["key"] == "gps_index")
        assert gps_row["current_text"] == "4.0%" and gps_row["diff_text"] == "+0.0%p"


def test_incident_context_with_gap_reports_no_snapshots(app_and_factory: Any) -> None:
    _, factory = app_and_factory
    with factory() as session:
        session.add(_snap(NOW - timedelta(days=10)))
        session.add(_snap(NOW))
        inc = _incident(NOW - timedelta(days=5))
        session.add(inc)
        session.commit()
        assert compute_incident_sensor_context(session, inc)["status"] == "no_snapshots"


@pytest.mark.anyio
async def test_dashboard_and_detail_render_the_new_panels(app_and_factory: Any) -> None:
    app, factory = app_and_factory
    from war_alarm.domain.keys import utc_now

    now = utc_now()
    with factory() as session:
        for d in range(1, 4):
            for h in range(0, 24, 2):
                session.add(_snap(now - timedelta(days=d, hours=h)))
        for k in range(1, 5):
            session.add(_snap(now - timedelta(hours=k), gps_low_nacp_count=30, gps_checked_count=100))
        inc = _incident(now - timedelta(hours=2), title="서해 GPS 교란 신호 증가")
        session.add(inc)
        session.commit()
        incident_id = inc.id
        idx = compute_gps_jamming_index(session, now=now)
        assert idx["state"] == "suspect" and idx["keyword_incident"]["id"] == incident_id

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            page = (await client.get("/?window=24h&scope=all")).text
            assert 'id="kpi-gps-jamming"' in page and "교란 의심" in page
            assert 'id="gps-jamming-panel"' in page and 'id="legacy-composite-metrics"' in page
            assert f"/incidents/{incident_id}" in page.split('id="gps-jamming-panel"')[1]
            assert "준비 중" not in page.split('id="kpi-gps-jamming"')[1].split("</a>")[0]
            detail = (await client.get(f"/incidents/{incident_id}")).text
            assert 'id="incident-sensor-context"' in detail and "전후 센서 맥락" in detail

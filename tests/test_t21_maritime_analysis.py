"""T21 Step 3: maritime analysis (pure functions, endpoint schema + cache, wording rules)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import re
from typing import Any

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import war_alarm.api  # noqa: F401  (import order: api.app must load before web.router)
from war_alarm.analysis import maritime as m
from war_alarm.analysis.maritime_report import build_maritime_analysis
from war_alarm.api.app import create_app
from war_alarm.api.cache import InMemoryRedisClient
from war_alarm.config import Settings
from war_alarm.db.base import Base
from war_alarm.db.models import Incident, TelemetrySnapshot
from war_alarm.domain.enums import IncidentStatus, SeverityLevel, VerificationStatus
from war_alarm.domain.keys import utc_now

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 26, 3, 0, tzinfo=timezone.utc)  # 12:00 KST


# ---------------------------------------------------------------------------
# Coverage filter
# ---------------------------------------------------------------------------
def test_flag_gaps_zero_sample_and_ninety_percent_drop() -> None:
    assert m.flag_gaps([100, 0, 100]) == [False, True, False]
    assert m.flag_gaps([1000, 100, 100]) == [False, True, False], "exactly 90% below the previous snapshot is a gap"
    assert m.flag_gaps([1000, 101]) == [False, False], "89.9% below is not"
    assert m.flag_gaps([None, 50]) == [True, False], "a missing sample count is treated as 0"
    assert m.flag_gaps([]) == []


def test_coverage_summary_reports_gap_share() -> None:
    cov = m.coverage_summary([False, False, True, False])
    assert cov == {"snapshots": 4, "gap_snapshots": 1, "rate": 0.75}
    assert m.coverage_summary([])["rate"] is None


# ---------------------------------------------------------------------------
# Baseline, ratio, robust z (fixed fixtures)
# ---------------------------------------------------------------------------
def _hourly_points(values_by_day: list[list[float]], *, gaps: set[int] | None = None) -> list[m.Point]:
    """One point per hour; day 0 is the oldest. `values_by_day[d][h]` is the value at UTC hour h of day d."""
    start = NOW - timedelta(days=len(values_by_day)) + timedelta(hours=0)
    start = start.replace(minute=0)
    points = []
    index = 0
    for d, day in enumerate(values_by_day):
        for h, v in enumerate(day):
            at = start + timedelta(days=d, hours=h)
            points.append(m.Point(at=at, value=v, gap=index in (gaps or set())))
            index += 1
    return points


def test_median_mad_and_robust_z() -> None:
    mid, mad = m.median_mad([10, 11, 12, 13, 14])
    assert (mid, mad) == (12.0, 1.0)
    assert m.robust_z(14, mid, mad) == pytest.approx(1.35, abs=0.01)
    assert m.robust_z(12, mid, mad) == 0.0
    assert m.robust_z(20, 5.0, 0.0) is None, "a flat baseline has no spread: no z"
    assert m.median_mad([]) is None


def test_snapshot_metric_insufficient_below_24_valid_snapshots() -> None:
    points = _hourly_points([[10.0] * 20])  # 20 valid snapshots
    out = m.snapshot_metric(points, now=NOW)
    assert out["status"] == m.STATUS_INSUFFICIENT
    assert out["ratio"] is None and out["robust_z"] is None and out["baseline"] is None
    assert out["valid_samples"] == 20 and out["required_samples"] == 24


def test_snapshot_metric_ratio_against_same_hour_baseline() -> None:
    # 7 days, hourly. Value at KST hour h is 100 + h (a daily pattern) with small day-to-day noise; "now" repeats the
    # pattern at twice the level, so the same-hour ratio must be ~2 even though the raw value is far from the overall median.
    noise = [0, 1, -1, 2, -2, 1, 0]
    days: list[list[float]] = []
    for d in range(7):
        day = []
        for h in range(24):
            utc_hour = h
            kst_hour = (utc_hour + 9) % 24
            day.append(100.0 + kst_hour + noise[d])
        days.append(day)
    points = _hourly_points(days)
    # replace the last 6 hours (the "current" span) by doubled values
    doubled = []
    for p in points:
        if p.at >= NOW - timedelta(hours=m.CURRENT_HOURS):
            doubled.append(m.Point(at=p.at, value=(p.value or 0) * 2, gap=False))
        else:
            doubled.append(p)
    out = m.snapshot_metric(doubled, now=NOW)
    assert out["status"] == m.STATUS_OK
    assert out["ratio"] == pytest.approx(2.0, abs=0.08)
    assert out["baseline"] == pytest.approx(out["current"] / out["ratio"], rel=0.02)
    assert out["robust_z"] is not None and out["robust_z"] > 3


def test_snapshot_metric_ignores_gap_snapshots_and_reports_gap_status() -> None:
    days = [[50.0 + (h % 3) for h in range(24)] for _ in range(7)]
    points = _hourly_points(days)
    # every snapshot of the last 6 hours is a collection gap: it must not read as "0 vessels"
    gapped = [m.Point(p.at, 0.0 if p.at >= NOW - timedelta(hours=6) else p.value, gap=p.at >= NOW - timedelta(hours=6)) for p in points]
    out = m.snapshot_metric(gapped, now=NOW)
    assert out["status"] == m.STATUS_GAP
    assert out["current"] is None and out["ratio"] is None
    # the same data without the gap flag would have produced a collapse to 0 -> the filter is what prevents that
    unflagged = [m.Point(p.at, p.value, gap=False) for p in gapped]
    assert m.snapshot_metric(unflagged, now=NOW)["current"] == 0.0


def test_snapshot_metric_needs_same_hour_baseline_samples() -> None:
    # 30 valid snapshots, all within the last 6 hours + one day: no past samples share the current hours
    points = [m.Point(NOW - timedelta(minutes=10 * i), 10.0, False) for i in range(30)]
    out = m.snapshot_metric(points, now=NOW)
    assert out["status"] == m.STATUS_INSUFFICIENT
    assert "과거 유효 표본" in out["reason"]


def test_chip_wording_has_no_causal_language() -> None:
    assert m.chip_for("ok", 1.8, 3.0) == {"kind": "notable", "text": "평시 대비 1.8×"}
    assert m.chip_for("ok", 1.1, 0.4)["text"] == "정상 범위"
    assert m.chip_for("ok", 1.8, 0.5)["text"] == "정상 범위", "a high ratio with a small z is not notable"
    assert m.chip_for("ok", 0.5, -3.0)["kind"] == "notable"
    assert m.chip_for("insufficient", 2.0, 5.0)["text"] == "표본 부족"
    assert m.chip_for("gap", None, None)["text"] == "수집 공백"


def test_bucket_series_marks_empty_buckets_as_gaps_not_zero() -> None:
    start = NOW - timedelta(hours=6)
    pts = [
        m.Point(start + timedelta(minutes=10), 4.0, False),
        m.Point(start + timedelta(minutes=40), 6.0, False),
        m.Point(start + timedelta(hours=2, minutes=5), 9.0, True),  # a gap snapshot: excluded
    ]
    series = m.bucket_series(pts, start=start, end=NOW, bucket_hours=1)
    assert len(series) == 6
    assert series[0] == {"t": start.isoformat(), "v": 5.0, "gap": False}
    assert [s["v"] for s in series[1:]] == [None] * 5 and all(s["gap"] for s in series[1:])


def test_chart_start_trims_the_axis_to_when_collection_began() -> None:
    from war_alarm.analysis.maritime_report import chart_start

    window_start = NOW - timedelta(days=30)
    early = [m.Point(window_start - timedelta(hours=1), 1.0, False)]
    late = [m.Point(NOW - timedelta(hours=50, minutes=20), 1.0, False), m.Point(NOW - timedelta(hours=2), 1.0, False)]
    assert chart_start(early, window_start=window_start, bucket_hours=6) == window_start
    assert chart_start([], window_start=window_start, bucket_hours=6) == window_start
    start = chart_start(late, window_start=window_start, bucket_hours=6)
    assert (start - window_start) % timedelta(hours=6) == timedelta(0), "stays on the bucket grid"
    assert start <= late[0].at < start + timedelta(hours=6), "the first snapshot falls in the first bucket"


def test_daily_collection_rate_per_kst_day() -> None:
    flags = [(NOW - timedelta(hours=h), h % 4 == 0) for h in range(0, 8)]  # 12:00 KST back to 05:00 KST: 2 gaps of 8
    daily = m.daily_collection_rate(flags, now=NOW, days=3)
    assert [d["date"] for d in daily] == ["2026-11-24", "2026-11-25", "2026-11-26"]
    assert daily[0]["rate"] is None and daily[-1] == {"date": "2026-11-26", "snapshots": 8, "rate": 0.75}


# ---------------------------------------------------------------------------
# GFW daily metrics
# ---------------------------------------------------------------------------
TODAY = date(2026, 11, 26)


def _gfw_rows(count: int, *, hours: list[float] | None = None, sar_total: int = 20, sar_dark: int = 6) -> list[dict[str, Any]]:
    rows = []
    for i in range(count):
        d = TODAY - timedelta(days=count - i)  # oldest first; the newest is yesterday
        rows.append(
            {
                "date": d.isoformat(),
                "chn_fishing_hours": (hours[i] if hours else 100.0 + (i % 5)),
                "sar_total_detections": sar_total,
                "sar_dark_detections": sar_dark,
            }
        )
    return rows


def test_gfw_lag_zone_is_marked_and_excluded() -> None:
    days = m.gfw_day_values(_gfw_rows(30), "chn_fishing_hours", today=TODAY)
    assert [d["lagged"] for d in days[-5:]] == [False, True, True, True, True]
    assert sum(d["lagged"] for d in days) == m.GFW_LAG_DAYS
    out = m.gfw_metric(days)
    assert out["valid_samples"] == 26


def test_gfw_metric_insufficient_below_seven_days_hides_ratio_and_z() -> None:
    days = m.gfw_day_values(_gfw_rows(10), "chn_fishing_hours", today=TODAY)  # 10 rows, 4 lagged -> 6 valid
    out = m.gfw_metric(days)
    assert out["status"] == m.STATUS_INSUFFICIENT and out["valid_samples"] == 6
    assert out["ratio"] is None and out["robust_z"] is None and out["baseline"] is None


def test_gfw_metric_ratio_against_30_day_median() -> None:
    hours = [100.0, 102.0, 98.0, 101.0, 99.0] * 6  # 30 rows
    hours[-5:-4] = [100.0]
    # the last 3 non-lagged days (rows 22..24 counting from 0 -> indexes 23, 24, 25 of valid) are 250 = 2.5x
    days = m.gfw_day_values(_gfw_rows(30, hours=hours), "chn_fishing_hours", today=TODAY)
    valid_idx = [i for i, d in enumerate(days) if not d["lagged"]]
    for i in valid_idx[-3:]:
        days[i] = {**days[i], "v": 250.0}
    out = m.gfw_metric(days)
    assert out["status"] == m.STATUS_OK
    assert out["current"] == 250.0
    assert out["baseline"] == pytest.approx(100.0, abs=1.5)
    assert out["ratio"] == pytest.approx(2.5, abs=0.1)
    assert out["robust_z"] is not None and out["robust_z"] > 3


def test_dark_ratio_definition_and_minimum_detections() -> None:
    rows = _gfw_rows(8, sar_total=20, sar_dark=5) + [
        {"date": (TODAY - timedelta(days=9)).isoformat(), "sar_total_detections": 4, "sar_dark_detections": 4},
        {"date": (TODAY - timedelta(days=10)).isoformat(), "sar_dark_detections": 3},  # legacy row without a total
    ]
    days = {d["date"]: d for d in m.dark_ratio_rows(rows, today=TODAY)}
    assert days[(TODAY - timedelta(days=8)).isoformat()]["v"] == 0.25  # 5 dark / 20 detections
    assert days[(TODAY - timedelta(days=9)).isoformat()]["v"] is None, "4 detections is below the 5/day floor"
    assert days[(TODAY - timedelta(days=10)).isoformat()]["v"] is None, "no total -> no ratio, never a guess"


def test_moving_average_and_percent_change() -> None:
    assert m.moving_average([1, 2, 3, None, 5], window=3) == [1.0, 1.5, 2.0, 2.5, 4.0]
    assert m.moving_average([None, None, None], window=3) == [None, None, None]
    assert m.percent_change_series({"2026-11-20": 80.0, "2026-11-21": 84.0, "2026-11-22": 76.0}) == [
        {"date": "2026-11-20", "pct": 0.0},
        {"date": "2026-11-21", "pct": 5.0},
        {"date": "2026-11-22", "pct": -5.0},
    ]
    assert m.percent_change_series({"2026-11-20": 80.0}) == []


# ---------------------------------------------------------------------------
# Endpoint (SQLite app): schema, insufficient/gap/ok states, events, cache
# ---------------------------------------------------------------------------
@pytest.fixture
def maritime_app(tmp_path: Path) -> Any:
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
        database_url=f"sqlite:///{tmp_path / 'm.db'}",
        test_database_url=f"sqlite:///{tmp_path / 'm_test.db'}",
        redis_cache_enabled=True,
    )
    app = create_app(settings)
    app.state.engine = engine
    app.state.session_factory = factory
    app.state.redis_client = InMemoryRedisClient()
    try:
        yield app
    finally:
        engine.dispose()
        for col, orig in modified:
            col.type = orig


def _seed_snapshots(factory: sessionmaker, *, hours: int, gap_last_hours: int = 0, scope: str = "korea_impact") -> None:
    now = utc_now()
    with factory() as session:
        for i in range(hours * 2):  # every 30 minutes
            at = now - timedelta(minutes=30 * (hours * 2 - i))
            in_gap = (now - at) <= timedelta(hours=gap_last_hours)
            session.add(
                TelemetrySnapshot(
                    scope=scope,
                    recorded_at=at,
                    aisstream_sample_count=0 if in_gap else 800 + (i % 7),
                    coastal_ais_count=0 if in_gap else 40 + (i % 5),
                    korea_tanker_count=0 if in_gap else 2 + (i % 2),
                    tanker_count=0 if in_gap else 20 + (i % 3),
                    warship_count=1,
                    brent_crude=80.0 + (i % 9) * 0.1,
                )
            )
        session.commit()


def _seed_events(factory: sessionmaker) -> dict[str, int]:
    now = utc_now()
    ids: dict[str, int] = {}
    rows = [
        ("sea_clash", "백령도 인근 NLL 교전 징후", "border_clash", "백령도", None),
        ("land_clash", "철원 전방 총격", "border_clash", "철원", None),
        ("denied", "울릉도 영공 침범 소식", "force_protection", "울릉도", "incident_denial"),
        ("misfire", "울릉도 러 군용기 접근", "force_protection", "울릉도", "alert_misfire"),
        ("other_type", "동해 풍랑주의보", "natural_disaster", "동해", None),
    ]
    with factory() as session:
        for key, title, itype, region, kind in rows:
            inc = Incident(
                representative_title=title,
                summary=title,
                incident_type=itype,
                region=region,
                report_kind="event",
                map_eligible=True,
                severity=SeverityLevel.HIGH,
                verification_status=VerificationStatus.MULTI_SOURCE_CONFIRMED,
                status=IncidentStatus.ACTIVE,
                first_observed_at=now - timedelta(hours=5),
                last_observed_at=now - timedelta(hours=5),
                event_time=now - timedelta(hours=5),
                corrected_at=(now - timedelta(hours=1)) if kind else None,
                correction_kind=kind,
                correction_note="정정" if kind else None,
            )
            session.add(inc)
            session.flush()
            ids[key] = inc.id
        session.commit()
    return ids


@pytest.mark.anyio
async def test_endpoint_schema_with_thin_data_shows_insufficient_not_zero(maritime_app: Any) -> None:
    _seed_snapshots(maritime_app.state.session_factory, hours=5)  # 10 snapshots only
    async with maritime_app.router.lifespan_context(maritime_app):
        async with AsyncClient(transport=ASGITransport(app=maritime_app), base_url="http://testserver") as client:
            resp = await client.get("/api/v1/analysis/maritime?window=7d&scope=korea_impact")
    assert resp.status_code == 200
    body = resp.json()
    assert body["window"] == "7d" and body["scope"] == "korea_impact"
    assert {k for k, v in body["metrics"].items() if v is not None} == {"fishing", "dark_ratio", "tankers", "vessels"}
    for card in (body["metrics"]["fishing"], body["metrics"]["dark_ratio"], body["metrics"]["vessels"]):
        assert {"series", "baseline", "ratio", "robust_z", "coverage", "status", "chip", "valid_samples"} <= set(card)
        assert card["status"] == "insufficient"
        assert card["ratio"] is None and card["robust_z"] is None and card["chip"]["text"] == "표본 부족"
    tankers = body["metrics"]["tankers"]
    assert {"korea", "global", "brent"} <= set(tankers)
    assert tankers["korea"]["status"] == "insufficient" and tankers["korea"]["valid_samples"] == 10
    assert body["coverage"]["snapshots"] == 10 and body["coverage"]["rate"] == 1.0
    # the chart starts where collection started: time before the first snapshot is not drawn as a "gap"
    vessels = body["metrics"]["vessels"]
    series = vessels["series"]
    assert 2 <= len(series) <= 3
    assert vessels["extra"]["data_start"] == series[0]["t"] and vessels["extra"]["window_start"] < series[0]["t"]
    assert series[0]["v"] is not None
    assert all(p["v"] is not None or p["gap"] for p in series), "an empty bucket is a gap (null), never 0"


@pytest.mark.anyio
async def test_endpoint_reports_collection_gap_and_excludes_it(maritime_app: Any) -> None:
    _seed_snapshots(maritime_app.state.session_factory, hours=72, gap_last_hours=8)
    async with maritime_app.router.lifespan_context(maritime_app):
        async with AsyncClient(transport=ASGITransport(app=maritime_app), base_url="http://testserver") as client:
            body = (await client.get("/api/v1/analysis/maritime?window=7d")).json()
    vessels = body["metrics"]["vessels"]
    assert vessels["status"] == "gap" and vessels["chip"]["text"] == "수집 공백"
    assert vessels["current"] is None
    assert body["coverage"]["gap_snapshots"] >= 14 and body["coverage"]["rate"] < 1.0
    assert min(p["v"] for p in vessels["series"] if p["v"] is not None) >= 40, "gap snapshots (0 vessels) are not averaged in"


@pytest.mark.anyio
async def test_endpoint_ok_state_has_baseline_ratio_and_z(maritime_app: Any) -> None:
    _seed_snapshots(maritime_app.state.session_factory, hours=96)
    async with maritime_app.router.lifespan_context(maritime_app):
        async with AsyncClient(transport=ASGITransport(app=maritime_app), base_url="http://testserver") as client:
            body = (await client.get("/api/v1/analysis/maritime?window=30d")).json()
    vessels = body["metrics"]["vessels"]
    assert body["window"] == "30d" and 7 <= len(vessels["series"]) <= 9  # 96h of data in 12h buckets, not 30 days of mostly empty axis
    assert vessels["status"] == "ok"
    assert vessels["baseline"] is not None and vessels["ratio"] == pytest.approx(1.0, abs=0.2)
    assert vessels["chip"]["kind"] in ("normal", "notable")
    assert vessels["extra"]["warships"]["reference_only"] is True
    assert len(vessels["extra"]["collection_by_day"]) == 7


def test_gfw_cards_follow_the_window_but_keep_the_full_baseline(maritime_app: Any) -> None:
    today = utc_now().astimezone(m.KST).date()
    rows = []
    for i in range(30):  # oldest first, newest = 5 days ago (GFW delay)
        d = today - timedelta(days=34 - i)
        rows.append({"date": d.isoformat(), "chn_fishing_hours": 100.0 + (i % 5), "sar_total_detections": 20, "sar_dark_detections": 8})
    with maritime_app.state.session_factory() as session:
        week = build_maritime_analysis(session, window="7d", gfw_daily_series=rows)["metrics"]["fishing"]
        month = build_maritime_analysis(session, window="30d", gfw_daily_series=rows)["metrics"]["fishing"]
    assert len(week["series"]) == 7 and len(month["series"]) == 30
    assert week["extra"]["display_days"] == 7 and week["extra"]["baseline_days"] == 30
    assert week["valid_samples"] == month["valid_samples"] and week["baseline"] == month["baseline"], "the window only changes what is drawn"
    assert week["series"][-1]["date"] == month["series"][-1]["date"]


@pytest.mark.anyio
async def test_endpoint_events_are_maritime_and_not_denied(maritime_app: Any) -> None:
    ids = _seed_events(maritime_app.state.session_factory)
    async with maritime_app.router.lifespan_context(maritime_app):
        async with AsyncClient(transport=ASGITransport(app=maritime_app), base_url="http://testserver") as client:
            body = (await client.get("/api/v1/analysis/maritime")).json()
    got = {e["id"] for e in body["events"]}
    assert got == {ids["sea_clash"], ids["misfire"]}, "sea/island regions, border_clash/force_protection only; a denied incident drops out"


def _seed_global_with_chokepoints(factory: sessionmaker, *, hours: int = 96) -> None:
    now = utc_now()
    with factory() as session:
        for i in range(hours * 2):
            at = now - timedelta(minutes=30 * (hours * 2 - i))
            session.add(
                TelemetrySnapshot(
                    scope="global",
                    recorded_at=at,
                    aisstream_sample_count=250 + (i % 5),
                    tanker_count=20 + (i % 3),
                    warship_count=1,
                    brent_crude=80.0,
                    metrics_json={
                        "chokepoint_tankers": {"호르무즈 해협": 8 + (i % 3), "대만해협": 3, "수에즈 운하": 2},
                        "chokepoint_vessels": {"호르무즈 해협": 40, "대만해협": 30, "수에즈 운하": 12},
                    },
                )
            )
        session.commit()


@pytest.mark.anyio
async def test_global_scope_has_its_own_cards_not_the_korea_set(maritime_app: Any) -> None:
    _seed_global_with_chokepoints(maritime_app.state.session_factory)
    async with maritime_app.router.lifespan_context(maritime_app):
        async with AsyncClient(transport=ASGITransport(app=maritime_app), base_url="http://testserver") as client:
            body = (await client.get("/api/v1/analysis/maritime?scope=global&window=7d")).json()
    metrics = body["metrics"]
    assert {k for k, v in metrics.items() if v is not None} == {"activity", "chokepoints", "tankers", "vessels"}
    assert metrics["fishing"] is None and metrics["dark_ratio"] is None, "Yellow Sea fishing / SAR dark ratio are Korea-only"
    assert metrics["tankers"]["korea"] is None and metrics["tankers"]["global"]["status"] in ("ok", "insufficient", "gap")
    assert metrics["vessels"]["label"] == "요충지 AIS 수신 선박 + 수집률"
    assert metrics["activity"]["status"] == "insufficient", "no GFW series in the test environment: withheld, not zero"
    assert metrics["chokepoints"]["extra"]["items"][0]["name"] == "호르무즈 해협"
    assert len(metrics["chokepoints"]["extra"]["items"]) == 7


@pytest.mark.anyio
async def test_korea_scope_does_not_carry_global_cards(maritime_app: Any) -> None:
    async with maritime_app.router.lifespan_context(maritime_app):
        async with AsyncClient(transport=ASGITransport(app=maritime_app), base_url="http://testserver") as client:
            metrics = (await client.get("/api/v1/analysis/maritime?scope=korea_impact")).json()["metrics"]
    assert metrics["activity"] is None and metrics["chokepoints"] is None
    assert metrics["tankers"]["korea"] is not None


def test_chokepoint_card_baseline_from_recorded_history_and_live_now(maritime_app: Any) -> None:
    _seed_global_with_chokepoints(maritime_app.state.session_factory)
    now_counts = {"호르무즈 해협": {"tankers": 21, "vessels": 60}, "대만해협": {"tankers": 3, "vessels": 30}}
    with maritime_app.state.session_factory() as session:
        out = build_maritime_analysis(session, scope="global", window="7d", chokepoint_now=now_counts)
    items = {i["name"]: i for i in out["metrics"]["chokepoints"]["extra"]["items"]}
    hormuz = items["호르무즈 해협"]
    assert hormuz["tankers_now"] == 21 and hormuz["vessels_now"] == 60
    assert hormuz["status"] == "ok" and hormuz["baseline"] == pytest.approx(9.0, abs=1.1)
    assert hormuz["current"] == pytest.approx(9.0, abs=1.1), "the snapshot history, not the live value, feeds the baseline maths"
    assert items["말라카·싱가포르 해협"]["status"] == "insufficient" and items["말라카·싱가포르 해협"]["tankers_now"] is None
    assert out["metrics"]["chokepoints"]["status"] == "ok"


def test_chokepoint_card_before_history_exists_shows_now_only(maritime_app: Any) -> None:
    with maritime_app.state.session_factory() as session:
        out = build_maritime_analysis(
            session, scope="global", chokepoint_now={"호르무즈 해협": {"tankers": 5, "vessels": 20}}
        )
    card = out["metrics"]["chokepoints"]
    assert card["status"] == "insufficient" and "쌓이는 중" in card["reason"]
    assert all(i["ratio"] is None and i["robust_z"] is None for i in card["extra"]["items"])
    assert card["extra"]["items"][0]["tankers_now"] == 5


def test_count_chokepoint_vessels_counts_each_ship_once_by_box() -> None:
    from war_alarm.monitoring.telemetry_signals import CHOKEPOINT_NAMES, count_chokepoint_vessels

    ships = [
        {"lat": 26.0, "lon": 56.0, "ship_type": "유조선·케미컬"},  # Hormuz tanker
        {"lat": 26.1, "lon": 56.1, "ship_type": "화물선"},  # Hormuz cargo
        {"lat": 2.0, "lon": 103.0, "ship_type": "유조선·케미컬"},  # Malacca tanker
        {"lat": 37.0, "lon": 127.0, "ship_type": "유조선·케미컬"},  # Korea: outside every chokepoint box
        {"lat": None, "lon": 56.0, "ship_type": "유조선·케미컬"},  # no position
    ]
    out = count_chokepoint_vessels(ships)
    assert list(out) == list(CHOKEPOINT_NAMES)
    assert out["호르무즈 해협"] == {"vessels": 2, "tankers": 1}
    assert out["말라카·싱가포르 해협"] == {"vessels": 1, "tankers": 1}
    assert sum(v["vessels"] for v in out.values()) == 3
    assert count_chokepoint_vessels(None)["호르무즈 해협"] == {"vessels": 0, "tankers": 0}


def test_global_snapshot_records_per_chokepoint_counts_and_korea_does_not() -> None:
    from war_alarm.db.repositories import _extract_telemetry_snapshot_fields

    payload = {
        "korea_telemetry": {
            "vessels": {
                "aisstream_sample_count": 3,
                "live_vessels": [
                    {"lat": 26.0, "lon": 56.0, "ship_type": "유조선·케미컬"},
                    {"lat": 30.0, "lon": 32.5, "ship_type": "유조선·케미컬"},
                ],
            }
        },
        "signals": [],
    }
    g = _extract_telemetry_snapshot_fields(payload, scope="global")["metrics_json"]
    assert g["chokepoint_tankers"]["호르무즈 해협"] == 1 and g["chokepoint_tankers"]["수에즈 운하"] == 1
    assert g["chokepoint_vessels"]["호르무즈 해협"] == 1
    k = _extract_telemetry_snapshot_fields(payload, scope="korea_impact")["metrics_json"]
    assert "chokepoint_tankers" not in k


@pytest.mark.anyio
async def test_endpoint_is_cached_300s_and_validates_query(maritime_app: Any) -> None:
    redis = maritime_app.state.redis_client
    async with maritime_app.router.lifespan_context(maritime_app):
        async with AsyncClient(transport=ASGITransport(app=maritime_app), base_url="http://testserver") as client:
            first = await client.get("/api/v1/analysis/maritime?window=7d&scope=korea_impact")
            assert first.headers["x-redis-cache"] == "miss"
            assert redis.get("analysis:maritime:v1:korea_impact:7d") is not None
            second = await client.get("/api/v1/analysis/maritime?window=7d&scope=korea_impact")
            assert second.headers["x-redis-cache"] == "hit" and second.json() == first.json()
            other = await client.get("/api/v1/analysis/maritime?window=30d&scope=korea_impact")
            assert other.headers["x-redis-cache"] == "miss", "window is part of the key"
            assert (await client.get("/api/v1/analysis/maritime?window=90d")).status_code == 422
            assert (await client.get("/api/v1/analysis/maritime?scope=mars")).status_code == 422


def test_cache_ttl_is_300_seconds() -> None:
    from war_alarm.api.v1.analysis import MARITIME_CACHE_TTL_SEC

    assert MARITIME_CACHE_TTL_SEC == 300


def test_builder_is_deterministic_for_a_fixed_clock(maritime_app: Any) -> None:
    _seed_snapshots(maritime_app.state.session_factory, hours=48)
    with maritime_app.state.session_factory() as session:
        now = utc_now()
        a = build_maritime_analysis(session, now=now)
        b = build_maritime_analysis(session, now=now)
    assert a == b


# ---------------------------------------------------------------------------
# Wording rule: no causal language in anything the panel shows
# ---------------------------------------------------------------------------
CAUSAL_TERMS = ("때문에", "원인", "로 인해", "으로 인해", "인한", "탓에", "덕분에", "야기", "초래", "영향으로", "caused by", "because of")


def _maritime_template_section() -> str:
    html = (ROOT / "src/war_alarm/web/templates/dashboard.html").read_text(encoding="utf-8")
    start = html.index('<section id="maritime-trend-panel"')
    return html[start : html.index("</section>", start)]


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("template section", _maritime_template_section()),
        ("maritime_panel.js", (ROOT / "src/war_alarm/web/static/js/maritime_panel.js").read_text(encoding="utf-8")),
        ("maritime_report.py", (ROOT / "src/war_alarm/analysis/maritime_report.py").read_text(encoding="utf-8")),
        ("maritime.py", (ROOT / "src/war_alarm/analysis/maritime.py").read_text(encoding="utf-8")),
    ],
)
def test_no_causal_wording(name: str, text: str) -> None:
    # `maritime.py` states the rule itself in its docstring; strip that one line before scanning.
    scanned = "\n".join(line for line in text.splitlines() if "인과" not in line and "원인" not in line or name != "maritime.py")
    hits = [t for t in CAUSAL_TERMS if t in scanned]
    assert not hits, f"{name}: causal wording {hits}"


def test_maritime_section_sits_directly_below_the_gps_panel_and_adds_no_cdn() -> None:
    html = (ROOT / "src/war_alarm/web/templates/dashboard.html").read_text(encoding="utf-8")
    gps = html.index('id="gps-jamming-panel"')
    maritime = html.index('id="maritime-trend-panel"')
    trend = html.index('id="domain-weekly-trend"')
    assert gps < maritime < trend
    assert 'src="{{ static_url(\'js/maritime_panel.js\') }}"' in html
    assert re.search(r'src="https?://', _maritime_template_section()) is None


# ---------------------------------------------------------------------------
# Hover info: every chart element and the weekly trend bars carry a data-tip
# ---------------------------------------------------------------------------
def test_hover_tip_script_is_loaded_and_trend_bars_use_it() -> None:
    base = (ROOT / "src/war_alarm/web/templates/base.html").read_text(encoding="utf-8")
    assert "js/hover_tips.js" in base
    html = (ROOT / "src/war_alarm/web/templates/dashboard.html").read_text(encoding="utf-8")
    bar = next(line for line in html.splitlines() if 'class="trend-bar"' in line)
    assert "data-tip=" in bar and "title=" not in bar, "native title tooltips are slow and never show on touch"
    script = (ROOT / "src/war_alarm/web/static/js/hover_tips.js").read_text(encoding="utf-8")
    assert "[data-tip]" in script and "touchstart" in script and "focusin" in script


def test_maritime_charts_attach_date_and_count_tips() -> None:
    js = (ROOT / "src/war_alarm/web/static/js/maritime_panel.js").read_text(encoding="utf-8")
    assert js.count("data-tip=") >= 7  # daily columns, line buckets, brent points, coverage bars, ranking rows, events, warships
    assert "<title>" not in js
    for needle in ("mt-hit", "수집 공백(측정값 없음)", "GFW 지연 구간", "7일 평균"):
        assert needle in js

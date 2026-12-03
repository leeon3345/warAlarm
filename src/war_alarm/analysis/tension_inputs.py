"""Assemble :class:`~war_alarm.analysis.tension_index.TensionInputs` from existing tables / live payloads (T28).

Reads ``telemetry_snapshots`` and ``incidents`` only (no schema change, no new external source). The few live-only inputs
(Yahoo market history, USGS events, the current military aircraft list) are passed in by the caller so that the same
assembly code serves the API, the worker alert hook and the 7-day local replay.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
import logging
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from war_alarm.analysis.tension_index import (
    GpsInput,
    MaritimeInput,
    MarketInput,
    MilitaryInput,
    NewsInput,
    SeismicEvent,
    SeismicInput,
    TensionInputs,
    TensionResult,
    c,
    compute_tension,
)
from war_alarm.db.models import Incident, TelemetrySnapshot
from war_alarm.db.repositories import _compute_metric_summary, list_scoped_incident_severity_events
from war_alarm.domain.enums import SeverityLevel
from war_alarm.domain.keys import ensure_utc, utc_now
from war_alarm.web.sensor_insight import summarize_gps, telemetry_scope_for

logger = logging.getLogger(__name__)

NUCLEAR_TEST_KEYWORDS = ("인공지진", "핵실험", "nuclear test", "nuclear-test", "seismic event near punggye")
_MARITIME_COLUMNS = ("warship_count", "gfw_sar_dark_detections", "coastal_ais_count")
_MARITIME_STALE_HOURS = 3
# The news indicator scores only these two severities; asking the repository for just them keeps the other ~95 % of
# incident rows out of memory (T30). Must match the keys of ``pts`` in ``news_input_from_items``.
_NEWS_SEVERITIES = (SeverityLevel.CRITICAL, SeverityLevel.HIGH)


def _utc(dt: datetime) -> datetime:
    out = ensure_utc(dt)
    assert out is not None
    return out


# ---------------------------------------------------------------------------------------------------------------------
# news
# ---------------------------------------------------------------------------------------------------------------------
def news_input_from_items(
    items: Sequence[Mapping[str, Any]], *, now: datetime, earliest: datetime | None, bounded: bool = False
) -> NewsInput:
    """Pure: score the alert-grade incidents of the last 7 days. ``bounded`` (replays) also hides anything first seen or
    dated after ``now``; live calls keep late-dated incidents so small clock skews cannot drop a fresh alert."""
    since = now - timedelta(days=c("news_baseline_days"))
    win_cut = now - timedelta(hours=c("news_window_hours"))
    pts = {"critical": c("news_points_critical"), "high": c("news_points_high")}
    window_counts = {"critical": 0, "high": 0}
    baseline_counts = {"critical": 0, "high": 0}
    window_items: list[Mapping[str, Any]] = []
    for it in items:
        sev = it["severity"]
        if sev not in pts:
            continue
        ev = it["event_at"]
        first = it.get("first_observed_at")
        if ev is None or ev <= since:
            continue
        if bounded and (ev > now or (first is not None and first > now)):
            continue
        baseline_counts[sev] += 1
        if ev >= win_cut:
            window_counts[sev] += 1
            window_items.append(it)
    window_points = sum(window_counts[k] * pts[k] for k in pts)
    coverage_days = max(0.0, (now - earliest).total_seconds() / 86400.0) if earliest is not None else 0.0
    # "7일 하루 평균": divide by the days actually collected (>=3, <=7). Dividing a 4-day collection by 7 would halve the
    # baseline and make every ordinary day look like a surge.
    base_days = min(float(c("news_baseline_days")), max(coverage_days, float(c("news_min_coverage_days"))))
    base_daily = sum(baseline_counts[k] * pts[k] for k in pts) / base_days
    window_items.sort(key=lambda i: (0 if i["severity"] == "critical" else 1, -(i["event_at"].timestamp() if i["event_at"] else 0)))
    top = [
        {"title": i["title"], "detail": f"{'심각' if i['severity'] == 'critical' else '경계'} · {i['incident_type']}", "url": f"/incidents/{i['id']}"}
        for i in window_items[:5]
    ]
    return NewsInput(
        window_points=float(window_points),
        baseline_daily_points=float(base_daily),
        window_counts=window_counts,
        baseline_counts=baseline_counts,
        coverage_days=coverage_days,
        top_incidents=top,
    )


def security_items_only(items: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Keep incidents the dashboard already classifies in the 군사·안보 risk domain (``news_domain_key``)."""
    from war_alarm.web.router import classify_risk_domain  # lazy: the web package imports the API layer

    key = c("news_domain_key")
    return [it for it in items if classify_risk_domain(it.get("incident_type"), it.get("title"), it.get("summary")).get("key") == key]


def _earliest_observed(session: Session) -> datetime | None:
    earliest = session.scalar(select(func.min(Incident.first_observed_at)))
    return _utc(earliest) if earliest is not None else None


def build_news_input(session: Session, *, scope: str, now: datetime, bounded: bool = False) -> NewsInput:
    since = now - timedelta(days=c("news_baseline_days"))
    items = security_items_only(
        list_scoped_incident_severity_events(
            session, scope=scope, since=since, until=now if bounded else None, severities=_NEWS_SEVERITIES
        )
    )
    return news_input_from_items(items, now=now, earliest=_earliest_observed(session), bounded=bounded)


# ---------------------------------------------------------------------------------------------------------------------
# snapshot-based sensors
# ---------------------------------------------------------------------------------------------------------------------
def _load_snapshot_rows(session: Session, *, scope: str, now: datetime, since: datetime | None = None) -> list[Any]:
    since = since or (now - timedelta(days=c("mil_baseline_days")))
    return list(
        session.execute(
            select(
                TelemetrySnapshot.recorded_at,
                TelemetrySnapshot.military_count,
                TelemetrySnapshot.gps_low_nacp_count,
                TelemetrySnapshot.gps_checked_count,
                TelemetrySnapshot.warship_count,
                TelemetrySnapshot.gfw_sar_dark_detections,
                TelemetrySnapshot.coastal_ais_count,
            )
            .where(
                TelemetrySnapshot.scope == telemetry_scope_for(scope),
                TelemetrySnapshot.recorded_at >= since,
                TelemetrySnapshot.recorded_at <= now,
            )
            .order_by(TelemetrySnapshot.recorded_at.asc())
        ).all()
    )


def build_military_input(rows: Sequence[Any], *, now: datetime, aircraft: Sequence[Mapping[str, Any]] = ()) -> MilitaryInput:
    from statistics import median

    cut = now - timedelta(hours=c("mil_recent_hours"))
    recent = [float(r[1] or 0) for r in rows if _utc(r[0]) >= cut]
    base = [float(r[1] or 0) for r in rows if _utc(r[0]) < cut]
    return MilitaryInput(
        recent_avg=(sum(recent) / len(recent)) if recent else None,
        recent_snapshots=len(recent),
        baseline_median=median(base) if base else None,
        baseline_snapshots=len(base),
        aircraft=list(aircraft),
        observed_at=_utc(rows[-1][0]) if rows else None,
    )


def build_gps_input(rows: Sequence[Any], *, now: datetime) -> GpsInput:
    gps_rows = [(r[0], int(r[2] or 0), int(r[3] or 0)) for r in rows]
    return GpsInput(summary=summarize_gps(gps_rows, now), observed_at=_utc(rows[-1][0]) if rows else None)


def _hourly_series(rows: Sequence[Any], col_idx: int, *, now: datetime, days: int) -> tuple[list[float], datetime | None]:
    buckets: dict[int, list[float]] = {}
    last_at: datetime | None = None
    for r in rows:
        v = r[col_idx]
        if v is None:
            continue
        at = _utc(r[0])
        h = int((now - at).total_seconds() // 3600)
        if h < 0 or h >= days * 24:
            continue
        buckets.setdefault(h, []).append(float(v))
        if last_at is None or at > last_at:
            last_at = at
    series = [sum(buckets[h]) / len(buckets[h]) for h in sorted(buckets, reverse=True)]
    return series, last_at


def build_maritime_input(rows: Sequence[Any], *, now: datetime) -> MaritimeInput:
    metrics: dict[str, dict[str, Any]] = {}
    for idx, name in enumerate(_MARITIME_COLUMNS, start=4):
        series, last_at = _hourly_series(rows, idx, now=now, days=c("mil_baseline_days"))
        if not series or last_at is None or (now - last_at) > timedelta(hours=_MARITIME_STALE_HOURS):
            continue
        metrics[name] = _compute_metric_summary(series)
    return MaritimeInput(metrics=metrics, observed_at=_utc(rows[-1][0]) if rows else None)


# ---------------------------------------------------------------------------------------------------------------------
# market
# ---------------------------------------------------------------------------------------------------------------------
def build_market_input(history: Mapping[str, Mapping[str, float]], *, now: datetime) -> MarketInput | None:
    if not history:
        return None
    cutoff = now.strftime("%Y-%m-%d")
    series: dict[str, list[tuple[str, float]]] = {"usd_krw": [], "kospi": []}
    for date in sorted(history):
        day = str(date)[:10]
        if day > cutoff:
            continue
        vals = history[date]
        for key in series:
            v = vals.get(key)
            if isinstance(v, (int, float)):
                series[key].append((str(date), float(v)))
    return MarketInput(series=series, observed_at=now)


# ---------------------------------------------------------------------------------------------------------------------
# seismic
# ---------------------------------------------------------------------------------------------------------------------
def _parse_event_time(item: Mapping[str, Any]) -> datetime | None:
    raw = item.get("time_iso")
    if isinstance(raw, str) and raw:
        try:
            return _utc(datetime.fromisoformat(raw.replace("Z", "+00:00")))
        except ValueError:
            pass
    txt = item.get("time_utc")
    if isinstance(txt, str):
        try:
            return datetime.strptime(txt.replace(" UTC", "").strip(), "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def to_seismic_events(items: Sequence[Mapping[str, Any]]) -> list[SeismicEvent]:
    out: list[SeismicEvent] = []
    for it in items:
        try:
            out.append(
                SeismicEvent(
                    event_id=str(it.get("event_id") or ""),
                    lat=float(it["lat"]),
                    lon=float(it["lon"]),
                    mag=float(it["mag"]),
                    depth_km=float(it["depth_km"]) if it.get("depth_km") is not None else None,
                    time=_parse_event_time(it),
                    place=str(it.get("place") or ""),
                    url=it.get("url") if isinstance(it.get("url"), str) else None,
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    return out


def find_nuclear_test_reports(session: Session, *, quake_time: datetime | None, now: datetime) -> list[dict[str, Any]]:
    """Incidents about an artificial earthquake / nuclear test around the quake time (used for 'confirmed by reports')."""
    ref = quake_time or now
    start = ref - timedelta(hours=c("seismic_news_confirm_before_hours"))
    end = ref + timedelta(hours=c("seismic_news_confirm_after_hours"))
    conds = []
    for kw in NUCLEAR_TEST_KEYWORDS:
        like = f"%{kw}%"
        conds.append(Incident.representative_title.ilike(like))
        conds.append(Incident.summary.ilike(like))
    rows = session.execute(
        select(Incident.id, Incident.representative_title, Incident.last_observed_at)
        .where(Incident.last_observed_at >= start, Incident.first_observed_at <= end, or_(*conds))
        .order_by(Incident.last_observed_at.desc())
        .limit(3)
    ).all()
    return [{"id": int(r[0]), "title": str(r[1]), "url": f"/incidents/{int(r[0])}"} for r in rows]


def build_seismic_input(
    session: Session,
    *,
    events: Sequence[Mapping[str, Any]] | None,
    now: datetime,
) -> SeismicInput | None:
    if events is None:
        return None
    parsed = to_seismic_events(events)
    from war_alarm.analysis.tension_index import seismic_flags

    flags = seismic_flags(parsed)
    confirmations: list[dict[str, Any]] = []
    if flags:
        confirmations = find_nuclear_test_reports(session, quake_time=flags[0][0].time, now=now)
    return SeismicInput(events=parsed, news_confirmations=confirmations, feed_ok=True, observed_at=now)


# ---------------------------------------------------------------------------------------------------------------------
# top-level
# ---------------------------------------------------------------------------------------------------------------------
def build_tension_inputs(
    session: Session,
    *,
    scope: str = "korea_impact",
    now: datetime | None = None,
    market_history: Mapping[str, Mapping[str, float]] | None = None,
    seismic_events: Sequence[Mapping[str, Any]] | None = None,
    military_aircraft: Sequence[Mapping[str, Any]] = (),
    bounded: bool = False,
) -> TensionInputs:
    """``bounded=True`` is for historical replays: news is limited to what had been observed by ``now``."""
    ref = _utc(now) if now else utc_now()
    snap_rows = _load_snapshot_rows(session, scope=scope, now=ref)
    return TensionInputs(
        scope="global" if telemetry_scope_for(scope) == "global" else "korea_impact",
        news=build_news_input(session, scope=scope, now=ref, bounded=bounded),
        military=build_military_input(snap_rows, now=ref, aircraft=military_aircraft),
        gps=build_gps_input(snap_rows, now=ref),
        maritime=build_maritime_input(snap_rows, now=ref),
        market=build_market_input(market_history or {}, now=ref),
        seismic=build_seismic_input(session, events=seismic_events, now=ref),
    )


def compute_live_tension(
    session: Session,
    *,
    settings: Any,
    scope: str = "korea_impact",
    now: datetime | None = None,
) -> TensionResult:
    """Current index from the DB + the cached live telemetry payload + Yahoo 30-day history (already-used sources)."""
    from war_alarm.monitoring.telemetry_signals import collect_live_telemetry_signals, fetch_market_history_30d

    ref = _utc(now) if now else utc_now()
    eff_scope = "global" if telemetry_scope_for(scope) == "global" else "korea_impact"
    seismic_events: list[Mapping[str, Any]] | None = None
    aircraft: list[Mapping[str, Any]] = []
    try:
        live = collect_live_telemetry_signals(settings=settings, force_refresh=False, scope=eff_scope)
        kt = live.get("korea_telemetry") or {}
        aircraft = list(kt.get("military_aircraft") or [])
        sig = next((s for s in live.get("signals", []) if s.get("key") == "usgs_seismic"), None)
        if sig is not None and sig.get("status") != "unavailable":
            seismic_events = list(kt.get("earthquakes") or [])
    except Exception as exc:  # fail-open: the index degrades to "축적 중", never errors
        logger.debug("tension: live telemetry unavailable: %s", exc)
    try:
        market = fetch_market_history_30d(settings=settings, window="30d")
    except Exception as exc:
        logger.debug("tension: market history unavailable: %s", exc)
        market = {}
    inputs = build_tension_inputs(
        session,
        scope=eff_scope,
        now=ref,
        market_history=market,
        seismic_events=seismic_events,
        military_aircraft=aircraft,
    )
    return compute_tension(inputs, now=ref)


# ---------------------------------------------------------------------------------------------------------------------
# history (computed on demand, never stored): hourly re-computation from snapshots + incidents
# ---------------------------------------------------------------------------------------------------------------------
def iter_tension_history(
    session: Session,
    *,
    scope: str = "korea_impact",
    now: datetime | None = None,
    hours: int = 168,
    step_hours: int = 1,
    market_history: Mapping[str, Mapping[str, float]] | None = None,
) -> list[tuple[datetime, TensionResult]]:
    """Re-compute the index at every ``step_hours`` over the last ``hours`` (oldest first) from stored data only.

    Seismic is left out (the USGS feed only holds 24 h, so past flags cannot be rebuilt); news uses the incident's current
    ``last_observed_at`` when it has no ``event_time``, which is a replay approximation.
    """
    from bisect import bisect_left, bisect_right

    ref = _utc(now) if now else utc_now()
    ref = ref.replace(minute=0, second=0, microsecond=0)
    lookback = timedelta(days=c("mil_baseline_days"))
    start = ref - timedelta(hours=hours)
    eff_scope = "global" if telemetry_scope_for(scope) == "global" else "korea_impact"
    rows = _load_snapshot_rows(session, scope=eff_scope, now=ref, since=start - lookback)
    stamps = [_utc(r[0]) for r in rows]
    items = security_items_only(
        list_scoped_incident_severity_events(
            session,
            scope=eff_scope,
            since=start - timedelta(days=c("news_baseline_days")),
            severities=_NEWS_SEVERITIES,
        )
    )
    earliest = _earliest_observed(session)
    out: list[tuple[datetime, TensionResult]] = []
    t = start
    while t <= ref:
        lo, hi = bisect_left(stamps, t - lookback), bisect_right(stamps, t)
        window = rows[lo:hi]
        inputs = TensionInputs(
            scope=eff_scope,
            news=news_input_from_items(items, now=t, earliest=earliest, bounded=True),
            military=build_military_input(window, now=t),
            gps=build_gps_input(window, now=t),
            maritime=build_maritime_input(window, now=t),
            market=build_market_input(market_history or {}, now=t),
            seismic=None,
        )
        out.append((t, compute_tension(inputs, now=t)))
        t += timedelta(hours=step_hours)
    return out

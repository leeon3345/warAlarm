"""Assemble the maritime analysis payload from `telemetry_snapshots`, the GFW daily series and market history (T21 Step 3)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from war_alarm.analysis import maritime as m
from war_alarm.db.models import Incident, TelemetrySnapshot
from war_alarm.domain.coordinates import GLOBAL_STRATEGIC_GAZETTEER, KOREA_THEATER_GAZETTEER
from war_alarm.domain.corrections import CORRECTION_KIND_ALERT_MISFIRE
from war_alarm.domain.enums import IncidentStatus
from war_alarm.domain.keys import ensure_utc, utc_now

WINDOW_DAYS = {"7d": 7, "30d": 30}
BUCKET_HOURS = {"7d": 1, "30d": 6}
EVENT_INCIDENT_TYPES = ("border_clash", "force_protection")
EVENT_LIMIT = 20

DEFINITIONS = {
    "fishing": "서해(한국 EEZ 인접) 중국 국적 선박의 AIS 조업시간(GFW 일별 합계). 기준선은 지연 구간(최근 4일)을 뺀 최근 30일 일별 중앙값, 현재는 지연 구간을 뺀 최근 3일 평균.",
    "dark_ratio": "다크 비율 = SAR 위성이 탐지한 선박 중 AIS 신호와 매칭되지 않은 건수 ÷ SAR 전체 탐지 건수(AIS 매칭 + 미매칭, GFW 4Wings SAR 응답의 flag 없는 탐지 / 전체 탐지). 하루 탐지 5건 미만이면 값이 없는 날로 둔다. AIS를 끄고 움직이는 선박의 비중이며, 화면에는 변화 사실만 표시한다.",
    "tankers": "유조선 수는 AIS 스냅샷 기준. 같은 시간대(한국시간 시) 최근 7일 중앙값 대비 배수. 브렌트유 변화율은 같은 기간 함께 보여줄 뿐 상관을 계산하지 않는다.",
    "vessels": "한국 연안 AIS 선박 수와 수집률. AIS 군함 수는 군함 대부분이 AIS를 끄므로 참고용이며 평시 대비 판단에 쓰지 않는다.",
}


def _maritime_regions(scope: str) -> list[str]:
    names = [name for name, e in KOREA_THEATER_GAZETTEER.items() if e.type in ("sea_area", "island")]
    if scope == "global":
        names += [name for name, e in GLOBAL_STRATEGIC_GAZETTEER.items() if e.type == "global_chokepoint"]
    return names


def _snapshots(session: Session, *, scope: str, since: datetime) -> list[TelemetrySnapshot]:
    return list(
        session.scalars(
            select(TelemetrySnapshot)
            .where(TelemetrySnapshot.scope == scope, TelemetrySnapshot.recorded_at >= since)
            .order_by(TelemetrySnapshot.recorded_at.asc())
        )
    )


def _points(rows: Sequence[TelemetrySnapshot], flags: Sequence[bool], attr: str) -> list[m.Point]:
    out: list[m.Point] = []
    for row, gap in zip(rows, flags, strict=True):
        at = ensure_utc(row.recorded_at)
        assert at is not None
        raw = getattr(row, attr)
        out.append(m.Point(at=at, value=None if raw is None else float(raw), gap=gap))
    return out


def chart_start(points: Sequence[m.Point], *, window_start: datetime, bucket_hours: int) -> datetime:
    """Where a snapshot chart begins: the window start, or the first snapshot's bucket if collection began later.

    Time before the first snapshot is "not collected yet", not a collection gap, so it is not drawn as one.
    """
    if not points:
        return window_start
    step = timedelta(hours=bucket_hours)
    first = min(p.at for p in points)
    if first <= window_start:
        return window_start
    return window_start + step * int((first - window_start) / step)


def _snapshot_card(
    key: str,
    label: str,
    unit: str,
    points: Sequence[m.Point],
    *,
    now: datetime,
    window: str,
    coverage: Mapping[str, Any],
    definition: str,
    unavailable_reason: str | None = None,
) -> dict[str, Any]:
    window_start = now - timedelta(days=WINDOW_DAYS[window])
    start = chart_start(points, window_start=window_start, bucket_hours=BUCKET_HOURS[window])
    series = m.bucket_series(points, start=start, end=now, bucket_hours=BUCKET_HOURS[window])
    if unavailable_reason is not None:
        calc: dict[str, Any] = {
            "status": m.STATUS_INSUFFICIENT,
            "reason": unavailable_reason,
            "current": None,
            "baseline": None,
            "ratio": None,
            "robust_z": None,
            "valid_samples": 0,
            "required_samples": m.MIN_VALID_SNAPSHOTS,
        }
    else:
        calc = m.snapshot_metric(points, now=now)
    chip = m.chip_for(calc["status"], calc["ratio"], calc["robust_z"], reason=calc["reason"])
    if calc["status"] == m.STATUS_INSUFFICIENT:  # numbers are withheld, never shown as 0
        calc["ratio"] = None
        calc["robust_z"] = None
    return {
        "key": key,
        "label": label,
        "unit": unit,
        "definition": definition,
        **calc,
        "chip": chip,
        "coverage": dict(coverage),
        "series": series,
        "extra": {"data_start": series[0]["t"] if series else None, "window_start": window_start.isoformat()},
    }


def _gfw_card(key: str, label: str, unit: str, days: list[dict[str, Any]], *, definition: str) -> dict[str, Any]:
    calc = m.gfw_metric(days)
    chip = m.chip_for(calc["status"], calc["ratio"], calc["robust_z"], reason=calc["reason"])
    averages = m.moving_average([d["v"] for d in days])
    series = [{**d, "ma": ma} for d, ma in zip(days, averages, strict=True)]
    return {
        "key": key,
        "label": label,
        "unit": unit,
        "definition": definition,
        **calc,
        "chip": chip,
        "coverage": {"snapshots": 0, "gap_snapshots": 0, "rate": None},
        "series": series,
        "extra": {"lag_days": m.GFW_LAG_DAYS},
    }


def _events(session: Session, *, scope: str, since: datetime, now: datetime) -> list[dict[str, Any]]:
    event_time = func.coalesce(Incident.event_time, Incident.last_observed_at)
    rows = session.scalars(
        select(Incident)
        .where(
            Incident.incident_type.in_(EVENT_INCIDENT_TYPES),
            Incident.region.in_(_maritime_regions(scope)),
            Incident.status.in_((IncidentStatus.ACTIVE, IncidentStatus.UPDATED)),
            Incident.report_kind != "correction",
            event_time >= since,
            event_time <= now,
            # an alert-text correction keeps the event; a denial removes it from the panel
            or_(Incident.corrected_at.is_(None), Incident.correction_kind == CORRECTION_KIND_ALERT_MISFIRE),
        )
        .order_by(event_time.desc())
        .limit(EVENT_LIMIT)
    ).all()
    out = []
    for inc in rows:
        at = ensure_utc(inc.event_time or inc.last_observed_at)
        assert at is not None
        out.append(
            {
                "id": inc.id,
                "title": inc.representative_title,
                "time": at.isoformat(),
                "incident_type": inc.incident_type,
                "region": inc.region,
            }
        )
    return out


def build_maritime_analysis(
    session: Session,
    *,
    scope: str = "korea_impact",
    window: str = "7d",
    now: datetime | None = None,
    gfw_daily_series: Sequence[Mapping[str, Any]] | None = None,
    market_history: Mapping[str, Mapping[str, float]] | None = None,
) -> dict[str, Any]:
    eff_scope = "global" if scope == "global" else "korea_impact"
    eff_window = window if window in WINDOW_DAYS else "7d"
    ts = ensure_utc(now) if now else utc_now()
    assert ts is not None
    since = ts - timedelta(days=max(WINDOW_DAYS[eff_window], m.BASELINE_DAYS))

    korea_rows = _snapshots(session, scope="korea_impact", since=since)
    global_rows = _snapshots(session, scope="global", since=since)
    korea_flags = m.flag_gaps([r.aisstream_sample_count for r in korea_rows])
    global_flags = m.flag_gaps([r.aisstream_sample_count for r in global_rows])

    scope_rows, scope_flags = (global_rows, global_flags) if eff_scope == "global" else (korea_rows, korea_flags)
    week_cut = ts - timedelta(days=m.BASELINE_DAYS)
    week_flags = [
        (ensure_utc(r.recorded_at), f) for r, f in zip(scope_rows, scope_flags, strict=True) if ensure_utc(r.recorded_at) >= week_cut  # type: ignore[operator]
    ]
    coverage = m.coverage_summary([f for _, f in week_flags])
    coverage["window_days"] = m.BASELINE_DAYS
    coverage["daily"] = m.daily_collection_rate([(at, f) for at, f in week_flags if at is not None], now=ts)

    today = ts.astimezone(m.KST).date()
    days = list(gfw_daily_series or [])
    korea_only = eff_scope != "global"
    gfw_reason = None if korea_only else "서해 중국어선·SAR 지표는 한반도 범위에서만 제공합니다"

    fishing_days = m.gfw_day_values(days, "chn_fishing_hours", today=today) if korea_only else []
    dark_days = m.dark_ratio_rows(days, today=today) if korea_only else []
    fishing = _gfw_card("fishing", "서해 중국어선 조업시간", "시간/일", fishing_days, definition=DEFINITIONS["fishing"])
    dark = _gfw_card("dark_ratio", "다크 선박 비율", "비율", dark_days, definition=DEFINITIONS["dark_ratio"])
    if gfw_reason:
        for card in (fishing, dark):
            card["reason"] = gfw_reason

    korea_cov = {**m.coverage_summary(korea_flags), "window_days": m.BASELINE_DAYS}
    global_cov = {**m.coverage_summary(global_flags), "window_days": m.BASELINE_DAYS}
    kt = _snapshot_card(
        "tankers_korea", "한국 주변 유조선", "척", _points(korea_rows, korea_flags, "korea_tanker_count"),
        now=ts, window=eff_window, coverage=korea_cov, definition=DEFINITIONS["tankers"],
    )
    gt = _snapshot_card(
        "tankers_global", "글로벌 요충지 유조선", "척", _points(global_rows, global_flags, "tanker_count"),
        now=ts, window=eff_window, coverage=global_cov, definition=DEFINITIONS["tankers"],
    )
    brent_daily = {d: v["brent_crude"] for d, v in (market_history or {}).items() if v.get("brent_crude")}
    if not brent_daily:  # no market history (offline / provider down): fall back to the snapshots' own Brent column
        for r in korea_rows:
            at = ensure_utc(r.recorded_at)
            if at is not None and r.brent_crude:
                brent_daily[at.astimezone(m.KST).date().isoformat()] = float(r.brent_crude)
    brent_cut = (ts - timedelta(days=WINDOW_DAYS[eff_window])).astimezone(m.KST).date().isoformat()
    brent = m.percent_change_series({d: v for d, v in brent_daily.items() if d >= brent_cut})
    tankers = {"korea": kt, "global": gt, "brent": brent, "key": "tankers", "label": "유조선 통항과 유가", "definition": DEFINITIONS["tankers"]}

    vessels = _snapshot_card(
        "vessels", "연안 선박 수 변화 + 수집률", "척", _points(korea_rows, korea_flags, "coastal_ais_count"),
        now=ts, window=eff_window, coverage=korea_cov, definition=DEFINITIONS["vessels"],
        unavailable_reason=None if korea_only else "연안 AIS는 한반도 범위에서만 집계합니다",
    )
    warship_points = _points(scope_rows, scope_flags, "warship_count")
    vessels["extra"] = {
        **vessels["extra"],
        "collection_by_day": coverage["daily"],
        "warships": {
            "reference_only": True,
            "latest": next((p.value for p in reversed(warship_points) if not p.gap and p.value is not None), None),
            "series": m.bucket_series(warship_points, start=ts - timedelta(days=WINDOW_DAYS[eff_window]), end=ts, bucket_hours=BUCKET_HOURS[eff_window] * 6),
            "note": "AIS를 켠 군함만 보입니다. 군함 대부분은 AIS를 끄므로 실제 수가 아니며 평시 대비 판단에 쓰지 않습니다.",
        },
    }

    return {
        "window": eff_window,
        "scope": eff_scope,
        "generated_at": ts.isoformat(),
        "coverage": coverage,
        "metrics": {"fishing": fishing, "dark_ratio": dark, "tankers": tankers, "vessels": vessels},
        "events": _events(session, scope=eff_scope, since=ts - timedelta(days=WINDOW_DAYS[eff_window]), now=ts),
        "notes": [
            "수집이 끊긴 구간은 0이 아니라 빈 칸(수집 공백)으로 표시하고 집계에서 뺍니다.",
            "GFW 자료는 약 4일 늦게 공개되므로 최근 4일은 흐리게 표시하고 기준선 계산에서 뺍니다.",
        ],
    }

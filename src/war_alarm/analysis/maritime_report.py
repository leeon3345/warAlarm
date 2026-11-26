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
BUCKET_HOURS = {"7d": 3, "30d": 12}  # coarse enough that sparse snapshots do not leave a bucket empty every other step
EVENT_INCIDENT_TYPES = ("border_clash", "force_protection")
EVENT_LIMIT = 20

DEFINITIONS = {
    "fishing": "서해(한국 EEZ 인접) 중국 국적 선박의 AIS 조업시간(GFW 일별 합계). 기준선은 지연 구간(최근 4일)을 뺀 최근 30일 일별 중앙값, 현재는 지연 구간을 뺀 최근 3일 평균.",
    "dark_ratio": "다크 비율 = SAR 위성이 탐지한 선박 중 AIS 신호와 매칭되지 않은 건수 ÷ SAR 전체 탐지 건수(AIS 매칭 + 미매칭, GFW 4Wings SAR 응답의 flag 없는 탐지 / 전체 탐지). 하루 탐지 5건 미만이면 값이 없는 날로 둔다. AIS를 끄고 움직이는 선박의 비중이며, 화면에는 변화 사실만 표시한다.",
    "tankers": "유조선 수는 AIS 스냅샷 기준. 같은 시간대(한국시간 시) 최근 7일 중앙값 대비 배수. 브렌트유 변화율은 같은 기간 함께 보여줄 뿐 상관을 계산하지 않는다.",
    "activity": "전 세계 주요 해상 요충지(호르무즈·말라카·대만해협·바브엘만데브·수에즈) 해역에서 GFW가 관측한 AIS 선박 출현 시간의 일별 합계(선종 구분 없음). 기준선은 지연 구간(최근 4일)을 뺀 최근 30일 일별 중앙값, 현재는 지연 구간을 뺀 최근 3일 평균.",
    "chokepoints": "AIS 수신 범위 안의 요충지 7곳별 유조선 수. 현재 값은 방금 수신한 선박 목록 기준이고, 평시 대비 배수는 요충지별 기록이 24개 이상 쌓이면 같은 시간대(한국시간) 최근 7일 중앙값과 비교해 표시한다(기록은 이번 업데이트부터 쌓이기 시작).",
    "tankers_global": "요충지 AIS 수신 범위의 유조선 수 합계. 같은 시간대(한국시간 시) 최근 7일 중앙값 대비 배수. 브렌트유 변화율은 같은 기간 함께 보여줄 뿐 상관을 계산하지 않는다.",
    "vessels_global": "요충지 AIS 수신 선박 수(표본)와 수집률. AIS 군함 수는 군함 대부분이 AIS를 끄므로 참고용이며 평시 대비 판단에 쓰지 않는다.",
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


def _gfw_card(
    key: str, label: str, unit: str, days: list[dict[str, Any]], *, definition: str, display_days: int
) -> dict[str, Any]:
    """The baseline always uses every available day (up to 30); only the drawn series follows the 7d/30d window."""
    calc = m.gfw_metric(days)
    chip = m.chip_for(calc["status"], calc["ratio"], calc["robust_z"], reason=calc["reason"])
    averages = m.moving_average([d["v"] for d in days])
    series = [{**d, "ma": ma} for d, ma in zip(days, averages, strict=True)][-display_days:]
    return {
        "key": key,
        "label": label,
        "unit": unit,
        "definition": definition,
        **calc,
        "chip": chip,
        "coverage": {"snapshots": 0, "gap_snapshots": 0, "rate": None},
        "series": series,
        "extra": {"lag_days": m.GFW_LAG_DAYS, "display_days": display_days, "baseline_days": len(days)},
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


def _brent_series(market_history: Mapping[str, Mapping[str, float]] | None, rows: Sequence[TelemetrySnapshot], *, ts: datetime, window: str) -> list[dict[str, Any]]:
    brent_daily = {d: v["brent_crude"] for d, v in (market_history or {}).items() if v.get("brent_crude")}
    if not brent_daily:  # no market history (offline / provider down): fall back to the snapshots' own Brent column
        for r in rows:
            at = ensure_utc(r.recorded_at)
            if at is not None and r.brent_crude:
                brent_daily[at.astimezone(m.KST).date().isoformat()] = float(r.brent_crude)
    brent_cut = (ts - timedelta(days=WINDOW_DAYS[window])).astimezone(m.KST).date().isoformat()
    return m.percent_change_series({d: v for d, v in brent_daily.items() if d >= brent_cut})


def _warships_extra(points: Sequence[m.Point], *, ts: datetime, window: str) -> dict[str, Any]:
    return {
        "reference_only": True,
        "latest": next((p.value for p in reversed(points) if not p.gap and p.value is not None), None),
        "series": m.bucket_series(points, start=ts - timedelta(days=WINDOW_DAYS[window]), end=ts, bucket_hours=BUCKET_HOURS[window] * 4),
        "note": "AIS를 켠 군함만 보입니다. 군함 대부분은 AIS를 끄므로 실제 수가 아니며 평시 대비 판단에 쓰지 않습니다.",
    }


def _chokepoint_card(
    rows: Sequence[TelemetrySnapshot],
    flags: Sequence[bool],
    *,
    now_counts: Mapping[str, Mapping[str, int]] | None,
    ts: datetime,
    window: str,
) -> dict[str, Any]:
    """Per-chokepoint tanker counts: live "now" value, plus history/baseline from snapshots that recorded them."""
    from war_alarm.monitoring.telemetry_signals import CHOKEPOINT_NAMES

    recorded = sum(1 for r in rows if isinstance(r.metrics_json, dict) and r.metrics_json.get("chokepoint_tankers"))
    items = []
    for name in CHOKEPOINT_NAMES:
        pts: list[m.Point] = []
        for row, gap in zip(rows, flags, strict=True):
            mj = row.metrics_json if isinstance(row.metrics_json, dict) else {}
            per = mj.get("chokepoint_tankers")
            if not isinstance(per, dict) or name not in per:
                continue
            at = ensure_utc(row.recorded_at)
            assert at is not None
            pts.append(m.Point(at=at, value=float(per[name]), gap=gap))
        calc = m.snapshot_metric(pts, now=ts) if pts else {
            "status": m.STATUS_INSUFFICIENT, "reason": "기록 없음", "current": None, "baseline": None,
            "ratio": None, "robust_z": None, "valid_samples": 0, "required_samples": m.MIN_VALID_SNAPSHOTS,
        }
        if calc["status"] != m.STATUS_OK:
            calc["ratio"], calc["robust_z"] = None, None
        now = (now_counts or {}).get(name)
        items.append(
            {
                "name": name,
                "tankers_now": None if now is None else int(now["tankers"]),
                "vessels_now": None if now is None else int(now["vessels"]),
                **calc,
                "chip": m.chip_for(calc["status"], calc["ratio"], calc["robust_z"]),
                "series": m.bucket_series(
                    pts, start=chart_start(pts, window_start=ts - timedelta(days=WINDOW_DAYS[window]), bucket_hours=BUCKET_HOURS[window]),
                    end=ts, bucket_hours=BUCKET_HOURS[window],
                ) if len(pts) >= 2 else [],
            }
        )
    ok = [i for i in items if i["status"] == m.STATUS_OK]
    have_now = any(i["tankers_now"] is not None for i in items)
    if ok:
        status, reason = m.STATUS_OK, None
    else:
        status = m.STATUS_INSUFFICIENT
        reason = f"요충지별 기록 {recorded}/{m.MIN_VALID_SNAPSHOTS}개 — 이번부터 쌓이는 중이라 현재 값만 표시" if have_now else "요충지별 기록과 현재 수신 값이 없습니다"
    notable = [i for i in ok if i["chip"]["kind"] == "notable"]
    chip = m.chip_for(status, None, None)
    if notable:
        chip = {"kind": "notable", "text": f"평시와 다른 요충지 {len(notable)}곳"}
    elif ok:
        chip = {"kind": "normal", "text": "정상 범위"}
    return {
        "key": "chokepoints",
        "label": "요충지별 유조선 현황",
        "unit": "척",
        "definition": DEFINITIONS["chokepoints"],
        "status": status,
        "reason": reason,
        "current": None, "baseline": None, "ratio": None, "robust_z": None,
        "valid_samples": recorded,
        "required_samples": m.MIN_VALID_SNAPSHOTS,
        "chip": chip,
        "coverage": {"snapshots": len(rows), "gap_snapshots": sum(1 for f in flags if f), "rate": None},
        "series": [],
        "extra": {"items": items},
    }


def _build_global(
    session: Session,
    *,
    window: str,
    ts: datetime,
    global_rows: Sequence[TelemetrySnapshot],
    global_flags: Sequence[bool],
    gfw_daily_series: Sequence[Mapping[str, Any]] | None,
    market_history: Mapping[str, Mapping[str, float]] | None,
    chokepoint_now: Mapping[str, Mapping[str, int]] | None,
) -> dict[str, Any]:
    """Global scope: chokepoint traffic, GFW vessel presence there, AIS reception - not a copy of the Korea cards."""
    week_cut = ts - timedelta(days=m.BASELINE_DAYS)
    week_flags = [(ensure_utc(r.recorded_at), f) for r, f in zip(global_rows, global_flags, strict=True)]
    week_flags = [(at, f) for at, f in week_flags if at is not None and at >= week_cut]
    coverage = m.coverage_summary([f for _, f in week_flags])
    coverage["window_days"] = m.BASELINE_DAYS
    coverage["daily"] = m.daily_collection_rate(week_flags, now=ts)
    cov_all = {**m.coverage_summary(global_flags), "window_days": m.BASELINE_DAYS}

    today = ts.astimezone(m.KST).date()
    days = m.gfw_day_values(list(gfw_daily_series or []), "presence_hours", today=today)
    activity = _gfw_card("activity", "요충지 해역 선박 활동량", "시간/일", days, definition=DEFINITIONS["activity"], display_days=WINDOW_DAYS[window])

    chokepoints = _chokepoint_card(global_rows, global_flags, now_counts=chokepoint_now, ts=ts, window=window)
    gt = _snapshot_card(
        "tankers_global", "요충지 유조선 합계", "척", _points(global_rows, global_flags, "tanker_count"),
        now=ts, window=window, coverage=cov_all, definition=DEFINITIONS["tankers_global"],
    )
    tankers = {
        "key": "tankers", "label": "유조선 통항과 유가", "definition": DEFINITIONS["tankers_global"],
        "korea": None, "global": gt, "brent": _brent_series(market_history, global_rows, ts=ts, window=window),
    }
    vessels = _snapshot_card(
        "vessels", "요충지 AIS 수신 선박 + 수집률", "척", _points(global_rows, global_flags, "aisstream_sample_count"),
        now=ts, window=window, coverage=cov_all, definition=DEFINITIONS["vessels_global"],
    )
    vessels["extra"] = {
        **vessels["extra"],
        "collection_by_day": coverage["daily"],
        "warships": _warships_extra(_points(global_rows, global_flags, "warship_count"), ts=ts, window=window),
    }
    return {
        "window": window,
        "scope": "global",
        "generated_at": ts.isoformat(),
        "coverage": coverage,
        "metrics": {"activity": activity, "chokepoints": chokepoints, "tankers": tankers, "vessels": vessels},
        "events": _events(session, scope="global", since=ts - timedelta(days=WINDOW_DAYS[window]), now=ts),
        "notes": [
            "수집이 끊긴 구간은 0이 아니라 빈 칸(수집 공백)으로 표시하고 집계에서 뺍니다.",
            "GFW 자료는 약 4일 늦게 공개되므로 최근 4일은 흐리게 표시하고 기준선 계산에서 뺍니다.",
            "AIS는 요충지 일부 해역만 수신하는 표본입니다. 실제 통항량 전체가 아닙니다.",
        ],
    }


def build_maritime_analysis(
    session: Session,
    *,
    scope: str = "korea_impact",
    window: str = "7d",
    now: datetime | None = None,
    gfw_daily_series: Sequence[Mapping[str, Any]] | None = None,
    market_history: Mapping[str, Mapping[str, float]] | None = None,
    chokepoint_now: Mapping[str, Mapping[str, int]] | None = None,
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

    if eff_scope == "global":
        return _build_global(
            session, window=eff_window, ts=ts, global_rows=global_rows, global_flags=global_flags,
            gfw_daily_series=gfw_daily_series, market_history=market_history, chokepoint_now=chokepoint_now,
        )
    scope_rows, scope_flags = korea_rows, korea_flags
    week_cut = ts - timedelta(days=m.BASELINE_DAYS)
    week_flags = [
        (ensure_utc(r.recorded_at), f) for r, f in zip(scope_rows, scope_flags, strict=True) if ensure_utc(r.recorded_at) >= week_cut  # type: ignore[operator]
    ]
    coverage = m.coverage_summary([f for _, f in week_flags])
    coverage["window_days"] = m.BASELINE_DAYS
    coverage["daily"] = m.daily_collection_rate([(at, f) for at, f in week_flags if at is not None], now=ts)

    today = ts.astimezone(m.KST).date()
    days = list(gfw_daily_series or [])
    shown_days = WINDOW_DAYS[eff_window]
    fishing = _gfw_card(
        "fishing", "서해 중국어선 조업시간", "시간/일", m.gfw_day_values(days, "chn_fishing_hours", today=today),
        definition=DEFINITIONS["fishing"], display_days=shown_days,
    )
    dark = _gfw_card(
        "dark_ratio", "다크 선박 비율", "비율", m.dark_ratio_rows(days, today=today),
        definition=DEFINITIONS["dark_ratio"], display_days=shown_days,
    )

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
    tankers = {
        "korea": kt, "global": gt, "brent": _brent_series(market_history, korea_rows, ts=ts, window=eff_window),
        "key": "tankers", "label": "유조선 통항과 유가", "definition": DEFINITIONS["tankers"],
    }

    vessels = _snapshot_card(
        "vessels", "연안 선박 수 변화 + 수집률", "척", _points(korea_rows, korea_flags, "coastal_ais_count"),
        now=ts, window=eff_window, coverage=korea_cov, definition=DEFINITIONS["vessels"],
    )
    vessels["extra"] = {
        **vessels["extra"],
        "collection_by_day": coverage["daily"],
        "warships": _warships_extra(_points(scope_rows, scope_flags, "warship_count"), ts=ts, window=eff_window),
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

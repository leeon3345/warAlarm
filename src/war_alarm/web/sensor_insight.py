"""Sensor-fusion insight for the dashboard (T20 Step 5-A / 5-B). Read-only; uses existing `telemetry_snapshots` only.

Principle: show *change against normal* and *link to incidents*, not raw numbers. Limits are stated in the UI:
Russian / Chinese / North Korean military aircraft normally do not broadcast ADS-B, so KADIZ entries by them are not
visible here; ADS-B-visible traffic is mostly US/ROK military and civil flights.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from war_alarm.db.models import Incident, TelemetrySnapshot
from war_alarm.domain.keys import ensure_utc, utc_now

GPS_MIN_SAMPLE_DISPLAY = 10  # below this the index is "표본 부족"
GPS_SUSPECT_MIN_SAMPLE = 20
GPS_SUSPECT_RATIO = 2.0
GPS_CURRENT_HOURS = 6
GPS_BASELINE_DAYS = 7
GPS_BASELINE_MIN_SNAPSHOTS = 24  # valid snapshots needed before a median is trusted
GPS_KEYWORDS = ("GPS 교란", "GPS교란", "전파 교란", "전파교란", "GPS jamming", "GNSS 교란")
_SCOPE_MAP = {"korea_impact": "korea_impact", "korea": "korea_impact", "all": "korea_impact", "global": "global"}

SENSOR_CONTEXT_HOURS = 6
SENSOR_BASELINE_DAYS = 7


def telemetry_scope_for(dashboard_scope: str | None) -> str:
    return _SCOPE_MAP.get((dashboard_scope or "korea_impact").lower(), "korea_impact")


def gps_index(low: int, checked: int) -> float | None:
    """NACp-degraded share of checked aircraft; None when the sample is below `GPS_MIN_SAMPLE_DISPLAY`."""
    if checked < GPS_MIN_SAMPLE_DISPLAY:
        return None
    return low / checked


def _pct(value: float | None, digits: int = 1) -> str:
    return "표본 부족" if value is None else f"{value * 100:.{digits}f}%"


def _utc(dt: datetime) -> datetime:
    out = ensure_utc(dt)
    assert out is not None
    return out


def spark_points(values: Sequence[float | None], width: int = 240, height: int = 48, pad: int = 3) -> str:
    """SVG polyline points for a sparkline; None entries (insufficient sample) are skipped, never interpolated."""
    present = [(i, v) for i, v in enumerate(values) if v is not None]
    if len(present) < 2:
        return ""
    top = max(v for _, v in present) or 1.0
    step = (width - 2 * pad) / max(1, len(values) - 1)
    return " ".join(
        f"{pad + i * step:.1f},{height - pad - (v / top) * (height - 2 * pad):.1f}" for i, v in present
    )


def summarize_gps(
    rows: Sequence[tuple[datetime, int, int]],
    now: datetime,
) -> dict[str, Any]:
    """Pure calculation over (recorded_at, low_nacp, checked) rows of the last 7 days."""
    current_cut = now - timedelta(hours=GPS_CURRENT_HOURS)
    current = [(low, chk) for at, low, chk in rows if _utc(at) >= current_cut]
    base = [(low, chk) for at, low, chk in rows if _utc(at) < current_cut]
    cur_low = sum(low for low, _ in current)
    cur_checked = sum(chk for _, chk in current)
    current_index = gps_index(cur_low, cur_checked)
    base_values = [v for v in (gps_index(low, chk) for low, chk in base) if v is not None]
    baseline = median(base_values) if len(base_values) >= GPS_BASELINE_MIN_SNAPSHOTS else None
    ratio = (current_index / baseline) if (current_index is not None and baseline) else None

    if current_index is None:
        state = "insufficient"
    elif ratio is not None and ratio >= GPS_SUSPECT_RATIO and cur_checked >= GPS_SUSPECT_MIN_SAMPLE:
        state = "suspect"
    else:
        state = "normal"

    hourly: list[dict[str, Any]] = []
    for h in range(23, -1, -1):
        start, end = now - timedelta(hours=h + 1), now - timedelta(hours=h)
        bucket = [(low, chk) for at, low, chk in rows if start <= _utc(at) < end]
        low_s, chk_s = sum(b[0] for b in bucket), sum(b[1] for b in bucket)
        hourly.append({"hours_ago": h, "index": gps_index(low_s, chk_s), "sample": chk_s})
    daily: list[dict[str, Any]] = []
    for d in range(GPS_BASELINE_DAYS - 1, -1, -1):
        start, end = now - timedelta(days=d + 1), now - timedelta(days=d)
        bucket = [(low, chk) for at, low, chk in rows if start <= _utc(at) < end]
        low_s, chk_s = sum(b[0] for b in bucket), sum(b[1] for b in bucket)
        daily.append({"days_ago": d, "index": gps_index(low_s, chk_s), "sample": chk_s})

    return {
        "spark_24h": spark_points([h["index"] for h in hourly]),
        "spark_7d": spark_points([d["index"] for d in daily]),
        "state": state,
        "current": current_index,
        "current_text": _pct(current_index),
        "sample": cur_checked,
        "baseline": baseline,
        "baseline_text": _pct(baseline) if baseline is not None else "기준선 수집 중",
        "baseline_snapshots": len(base_values),
        "baseline_needed": GPS_BASELINE_MIN_SNAPSHOTS,
        "ratio": ratio,
        "series_24h": hourly,
        "series_7d": daily,
    }


def find_gps_keyword_incident(session: Session, *, since: datetime) -> dict[str, Any] | None:
    """Newest incident since `since` whose title/summary mentions GPS jamming (linked next to the metric)."""
    conds = []
    for kw in GPS_KEYWORDS:
        like = f"%{kw}%"
        conds.append(Incident.representative_title.ilike(like))
        conds.append(Incident.summary.ilike(like))
    row = session.execute(
        select(Incident.id, Incident.representative_title)
        .where(Incident.last_observed_at >= since, or_(*conds))
        .order_by(Incident.last_observed_at.desc(), Incident.id.desc())
        .limit(1)
    ).first()
    return {"id": int(row[0]), "title": row[1]} if row else None


def compute_gps_jamming_index(
    session: Session,
    *,
    scope: str | None = "korea_impact",
    now: datetime | None = None,
) -> dict[str, Any]:
    ref = _utc(now) if now else utc_now()
    since = ref - timedelta(days=GPS_BASELINE_DAYS)
    rows = [
        (r[0], int(r[1] or 0), int(r[2] or 0))
        for r in session.execute(
            select(
                TelemetrySnapshot.recorded_at,
                TelemetrySnapshot.gps_low_nacp_count,
                TelemetrySnapshot.gps_checked_count,
            )
            .where(TelemetrySnapshot.scope == telemetry_scope_for(scope), TelemetrySnapshot.recorded_at >= since)
            .order_by(TelemetrySnapshot.recorded_at.asc())
        ).all()
    ]
    summary = summarize_gps(rows, ref)
    summary["snapshot_count"] = len(rows)
    summary["keyword_incident"] = find_gps_keyword_incident(session, since=ref - timedelta(days=2))
    return summary


def gps_kpi(summary: dict[str, Any]) -> dict[str, Any]:
    """The compact dict the top-strip KPI card renders (value, sub text, state, tooltip)."""
    state = summary["state"]
    if state == "insufficient":
        sub = f"표본 {summary['sample']}건 (최소 {GPS_MIN_SAMPLE_DISPLAY}건 필요)"
        value = "표본 부족"
    else:
        value = summary["current_text"]
        if summary["ratio"] is not None:
            tag = "교란 의심 · " if state == "suspect" else ""
            sub = f"{tag}평시 ×{summary['ratio']:.1f} · 표본 {summary['sample']}"
        else:
            sub = f"기준선 수집 중 {summary['baseline_snapshots']}/{summary['baseline_needed']} · 표본 {summary['sample']}"
    title = (
        "ADS-B 항공기 중 위치 정확도(NACp)가 낮은 비율. 최근 6시간 합산 / 직전 7일 중앙값 대비. "
        "러시아·중국·북한 군용기는 ADS-B를 켜지 않아 포함되지 않습니다."
    )
    return {"value": value, "sub": sub, "state": state, "title": title}


# ---------------------------------------------------------------------------
# 5-B: sensor context around an incident
# ---------------------------------------------------------------------------
def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _window(rows: Sequence[TelemetrySnapshot], start: datetime, end: datetime) -> list[TelemetrySnapshot]:
    return [r for r in rows if start <= _utc(r.recorded_at) <= end]


def _metric_values(snaps: Sequence[TelemetrySnapshot]) -> dict[str, float | None]:
    ordered = sorted(snaps, key=lambda s: _utc(s.recorded_at))

    def _col(name: str) -> list[float]:
        return [float(getattr(s, name)) for s in ordered if getattr(s, name) is not None]

    def _change(name: str) -> float | None:
        vals = _col(name)
        return (vals[-1] - vals[0]) if len(vals) >= 2 else None

    low = sum(s.gps_low_nacp_count or 0 for s in ordered)
    chk = sum(s.gps_checked_count or 0 for s in ordered)
    return {
        "military_count": _mean(_col("military_count")),
        "gps_index": gps_index(low, chk),
        "warship_count": _mean(_col("warship_count")),
        "tanker_count": _mean(_col("tanker_count")),
        "gfw_chn_fishing_hours": _mean(_col("gfw_chn_fishing_hours")),
        "usd_krw_change": _change("usd_krw"),
        "kospi_change": _change("kospi"),
    }


SENSOR_CONTEXT_ROWS: tuple[tuple[str, str, str, str], ...] = (
    ("military_count", "공개 군용기 수", "대", "avg"),
    ("gps_index", "GPS 교란 지수", "%", "pct"),
    ("warship_count", "군함 수", "척", "avg"),
    ("tanker_count", "유조선 수", "척", "avg"),
    ("gfw_chn_fishing_hours", "중국어선 조업시간", "시간", "avg"),
    ("usd_krw_change", "원/달러 변화", "원", "chg"),
    ("kospi_change", "KOSPI 변화", "pt", "chg"),
)


def _fmt(value: float | None, kind: str) -> str:
    if value is None:
        return "—"
    if kind == "pct":
        return f"{value * 100:.1f}%"
    if kind == "chg":
        return f"{value:+.2f}"
    return f"{value:.1f}"


def _diff_text(diff: float | None, kind: str) -> str:
    if diff is None:
        return "—"
    if kind == "pct":
        return f"{diff * 100:+.1f}%p"
    return f"{diff:+.2f}" if kind == "chg" else f"{diff:+.1f}"


def compute_incident_sensor_context(
    session: Session,
    incident: Incident,
    *,
    scope: str = "korea_impact",
) -> dict[str, Any]:
    """Snapshots within ±6 h of the incident vs the median of the same window on each of the previous 7 days.

    No interpolation: windows without snapshots are reported as "수집 이전" (before collection began) or "수집 없음".
    """
    center = _utc(incident.event_time or incident.last_observed_at)
    half = timedelta(hours=SENSOR_CONTEXT_HOURS)
    win_start, win_end = center - half, center + half
    first_at = session.scalar(select(func.min(TelemetrySnapshot.recorded_at)).where(TelemetrySnapshot.scope == scope))
    first_utc = _utc(first_at) if first_at else None
    rows = list(
        session.scalars(
            select(TelemetrySnapshot)
            .where(
                TelemetrySnapshot.scope == scope,
                TelemetrySnapshot.recorded_at >= win_start - timedelta(days=SENSOR_BASELINE_DAYS),
                TelemetrySnapshot.recorded_at <= win_end,
            )
            .order_by(TelemetrySnapshot.recorded_at.asc())
        ).all()
    )
    now_snaps = _window(rows, win_start, win_end)
    result: dict[str, Any] = {
        "window_start": win_start,
        "window_end": win_end,
        "snapshot_count": len(now_snaps),
        "status": "ok",
        "rows": [],
        "baseline_days_used": 0,
    }
    if not now_snaps:
        result["status"] = "before_collection" if (first_utc is None or win_end < first_utc) else "no_snapshots"
        return result

    current = _metric_values(now_snaps)
    baseline_sets: list[dict[str, float | None]] = []
    for k in range(1, SENSOR_BASELINE_DAYS + 1):
        shift = timedelta(days=k)
        past = _window(rows, win_start - shift, win_end - shift)
        if past:
            baseline_sets.append(_metric_values(past))
    result["baseline_days_used"] = len(baseline_sets)
    for key, label, unit, kind in SENSOR_CONTEXT_ROWS:
        cur = current[key]
        base_vals = [b[key] for b in baseline_sets if b[key] is not None]
        base = median(base_vals) if base_vals else None
        diff = (cur - base) if (cur is not None and base is not None) else None
        result["rows"].append(
            {
                "key": key,
                "label": label,
                "unit": unit,
                "current_text": _fmt(cur, kind),
                "baseline_text": _fmt(base, kind) if base is not None else "기준 없음",
                "diff_text": _diff_text(diff, kind),
                "diff": diff,
            }
        )
    return result

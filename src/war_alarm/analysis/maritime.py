"""Pure functions behind the maritime analysis panel (T21 Step 3). No DB, no network, no clock: everything takes `now`.

Principle: show "how different from usual", never a bare number, and never read a collection outage as "0 vessels".

- Coverage filter: a snapshot with `aisstream_sample_count == 0`, or one that fell >= 90% below the previous snapshot, is a
  collection gap. It is excluded from every aggregate and the gap share is reported.
- Baseline: median of the same hour of day (KST) over the last 7 days. Change = `current / baseline` plus a MAD-based
  robust z. With too little data the status is `insufficient` and ratio / z are withheld (None).
- No causal wording anywhere in the user-facing text: "같은 기간", "함께 변함" at most.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from statistics import median
from typing import Any

KST = timezone(timedelta(hours=9))

MIN_VALID_SNAPSHOTS = 24  # fewer valid snapshots than this -> "표본 부족"
MIN_GFW_DAYS = 7  # fewer valid GFW days than this -> "표본 부족"
SAME_HOUR_MIN_SAMPLES = 3  # same-hour baseline needs at least this many past samples
GAP_DROP_FRACTION = 0.9  # a drop of >= 90% versus the previous snapshot is a gap
CURRENT_HOURS = 6  # "now" = valid snapshots of the last 6 hours
BASELINE_DAYS = 7
GFW_LAG_DAYS = 4  # GFW publishes with a delay of about 4 days
GFW_CURRENT_DAYS = 3
MIN_SAR_DETECTIONS_PER_DAY = 5  # a dark ratio over fewer detections is noise, not a value
NOTABLE_RATIO = 1.5
NOTABLE_Z = 2.0
MAD_TO_SIGMA = 0.6745

STATUS_OK = "ok"
STATUS_INSUFFICIENT = "insufficient"
STATUS_GAP = "gap"


# ---------------------------------------------------------------------------
# Coverage filter
# ---------------------------------------------------------------------------
def flag_gaps(sample_counts: Sequence[int | None]) -> list[bool]:
    """Gap flags for snapshots in time order (`aisstream_sample_count` per snapshot)."""
    flags: list[bool] = []
    previous: int | None = None
    for raw in sample_counts:
        count = int(raw or 0)
        gap = count == 0
        if not gap and previous is not None and previous > 0 and (previous - count) / previous >= GAP_DROP_FRACTION:
            gap = True
        flags.append(gap)
        previous = count
    return flags


def coverage_summary(flags: Sequence[bool]) -> dict[str, Any]:
    total = len(flags)
    gaps = sum(1 for f in flags if f)
    return {
        "snapshots": total,
        "gap_snapshots": gaps,
        "rate": None if total == 0 else round((total - gaps) / total, 4),
    }


# ---------------------------------------------------------------------------
# Robust statistics
# ---------------------------------------------------------------------------
def median_mad(values: Sequence[float]) -> tuple[float, float] | None:
    if not values:
        return None
    mid = float(median(values))
    return mid, float(median(abs(v - mid) for v in values))


def robust_z(value: float, mid: float, mad: float) -> float | None:
    """0.6745 * (x - median) / MAD; None when the series is flat (MAD == 0) and no spread exists to compare against."""
    if mad <= 0:
        return None
    return round(MAD_TO_SIGMA * (value - mid) / mad, 2)


def ratio_to_baseline(current: float | None, baseline: float | None) -> float | None:
    if current is None or baseline is None or baseline <= 0:
        return None
    return round(current / baseline, 2)


def chip_for(status: str, ratio: float | None, z: float | None, *, reason: str | None = None) -> dict[str, str]:
    """Status chip text. Wording is descriptive only (no causal claims)."""
    if status == STATUS_GAP:
        return {"kind": "gap", "text": "수집 공백"}
    if status == STATUS_INSUFFICIENT:
        return {"kind": "insufficient", "text": "표본 부족"}
    if ratio is not None and (ratio >= NOTABLE_RATIO or ratio <= 1 / NOTABLE_RATIO) and (z is None or abs(z) >= NOTABLE_Z):
        return {"kind": "notable", "text": f"평시 대비 {ratio:.1f}×"}
    return {"kind": "normal", "text": "정상 범위"}


# ---------------------------------------------------------------------------
# Snapshot-based metrics
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Point:
    at: datetime
    value: float | None  # None when the snapshot carries no value for this metric
    gap: bool


def _kst_hour(at: datetime) -> int:
    return at.astimezone(KST).hour


def snapshot_metric(points: Sequence[Point], *, now: datetime) -> dict[str, Any]:
    """Current value vs same-hour baseline for one snapshot-derived metric.

    Returns `status`, `reason`, `current`, `baseline`, `ratio`, `robust_z`, `valid_samples`, `required_samples`.
    """
    week_start = now - timedelta(days=BASELINE_DAYS)
    in_week = [p for p in points if week_start <= p.at <= now]
    valid = [p for p in in_week if not p.gap and p.value is not None]
    out: dict[str, Any] = {
        "status": STATUS_OK,
        "reason": None,
        "current": None,
        "baseline": None,
        "ratio": None,
        "robust_z": None,
        "valid_samples": len(valid),
        "required_samples": MIN_VALID_SNAPSHOTS,
    }
    if len(valid) < MIN_VALID_SNAPSHOTS:
        out.update(status=STATUS_INSUFFICIENT, reason=f"유효 스냅샷 {len(valid)}/{MIN_VALID_SNAPSHOTS}개")
        return out

    current_cut = now - timedelta(hours=CURRENT_HOURS)
    current_points = [p for p in valid if p.at >= current_cut]
    if not current_points:
        out.update(status=STATUS_GAP, reason=f"최근 {CURRENT_HOURS}시간 유효 스냅샷 없음")
        return out

    current = float(median(p.value for p in current_points if p.value is not None))
    out["current"] = round(current, 2)
    hours = {_kst_hour(p.at) for p in current_points}
    baseline_values = [float(p.value) for p in valid if p.at < current_cut and _kst_hour(p.at) in hours and p.value is not None]
    if len(baseline_values) < SAME_HOUR_MIN_SAMPLES:
        out.update(
            status=STATUS_INSUFFICIENT,
            reason=(
                f"같은 시간대(한국시간 {min(hours)}시" + (f"~{max(hours)}시" if min(hours) != max(hours) else "") + ")의 과거 유효 표본 "
                f"{len(baseline_values)}/{SAME_HOUR_MIN_SAMPLES}개"
            ),
        )
        return out
    mid, mad = median_mad(baseline_values) or (0.0, 0.0)
    out["baseline"] = round(mid, 2)
    out["ratio"] = ratio_to_baseline(current, mid)
    out["robust_z"] = robust_z(current, mid, mad)
    return out


def bucket_series(points: Sequence[Point], *, start: datetime, end: datetime, bucket_hours: int) -> list[dict[str, Any]]:
    """Fixed buckets from `start` to `end`: median of valid values; `gap` when no valid value exists in the bucket.

    A bucket without any valid snapshot is a gap (null), never 0.
    """
    step = timedelta(hours=bucket_hours)
    series: list[dict[str, Any]] = []
    cursor = start
    ordered = sorted(points, key=lambda p: p.at)
    index = 0
    while cursor < end:
        nxt = cursor + step
        bucket_values: list[float] = []
        while index < len(ordered) and ordered[index].at < cursor:
            index += 1
        scan = index
        while scan < len(ordered) and ordered[scan].at < nxt:
            p = ordered[scan]
            if not p.gap and p.value is not None:
                bucket_values.append(float(p.value))
            scan += 1
        series.append(
            {
                "t": cursor.isoformat(),
                "v": round(float(median(bucket_values)), 2) if bucket_values else None,
                "gap": not bucket_values,
            }
        )
        cursor = nxt
    return series


def daily_collection_rate(flags_by_time: Sequence[tuple[datetime, bool]], *, now: datetime, days: int = BASELINE_DAYS) -> list[dict[str, Any]]:
    """Per KST day: share of snapshots that were not gaps (days without any snapshot report `rate: None`)."""
    today = now.astimezone(KST).date()
    wanted = [today - timedelta(days=i) for i in range(days - 1, -1, -1)]
    buckets: dict[date, list[bool]] = {d: [] for d in wanted}
    for at, gap in flags_by_time:
        d = at.astimezone(KST).date()
        if d in buckets:
            buckets[d].append(gap)
    return [
        {
            "date": d.isoformat(),
            "snapshots": len(flags),
            "rate": None if not flags else round((len(flags) - sum(flags)) / len(flags), 4),
        }
        for d, flags in buckets.items()
    ]


# ---------------------------------------------------------------------------
# GFW daily metrics
# ---------------------------------------------------------------------------
def gfw_day_values(
    rows: Sequence[Mapping[str, Any]], field: str, *, today: date
) -> list[dict[str, Any]]:
    """Daily rows -> `{date, v, lagged}`; the most recent `GFW_LAG_DAYS` days (yesterday back to today-4) are marked as the GFW delay zone."""
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            d = date.fromisoformat(str(row.get("date")))
        except ValueError:
            continue
        raw = row.get(field)
        value = None if raw is None else float(raw)
        out.append({"date": d.isoformat(), "v": value, "lagged": (today - d).days <= GFW_LAG_DAYS})
    return sorted(out, key=lambda r: r["date"])


def dark_ratio_rows(rows: Sequence[Mapping[str, Any]], *, today: date) -> list[dict[str, Any]]:
    """Daily dark ratio = SAR detections without an AIS match / all SAR detections (matched + unmatched).

    A day with fewer than `MIN_SAR_DETECTIONS_PER_DAY` detections has no ratio (None).
    """
    derived: list[dict[str, Any]] = []
    for row in rows:
        total = row.get("sar_total_detections")
        dark = row.get("sar_dark_detections")
        ratio: float | None = None
        if total is not None and dark is not None and int(total) >= MIN_SAR_DETECTIONS_PER_DAY:
            ratio = round(int(dark) / int(total), 4)
        derived.append({"date": row.get("date"), "dark": ratio})
    return gfw_day_values(derived, "dark", today=today)


def moving_average(values: Sequence[float | None], window: int = 7) -> list[float | None]:
    """Trailing moving average over the values present in the window (needs at least half the window)."""
    out: list[float | None] = []
    for i in range(len(values)):
        chunk = [v for v in values[max(0, i - window + 1) : i + 1] if v is not None]
        out.append(round(sum(chunk) / len(chunk), 3) if len(chunk) >= max(1, window // 2) else None)
    return out


def gfw_metric(days: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Recent mean vs 30-day median over days that are present and outside the GFW delay zone."""
    valid = [d for d in days if d["v"] is not None and not d["lagged"]]
    out: dict[str, Any] = {
        "status": STATUS_OK,
        "reason": None,
        "current": None,
        "baseline": None,
        "ratio": None,
        "robust_z": None,
        "valid_samples": len(valid),
        "required_samples": MIN_GFW_DAYS,
    }
    if len(valid) < MIN_GFW_DAYS:
        out.update(status=STATUS_INSUFFICIENT, reason=f"GFW 유효 일수 {len(valid)}/{MIN_GFW_DAYS}일")
        return out
    values = [float(d["v"]) for d in valid]
    mid, mad = median_mad(values) or (0.0, 0.0)
    current = sum(values[-GFW_CURRENT_DAYS:]) / min(GFW_CURRENT_DAYS, len(values))
    out["current"] = round(current, 3)
    out["baseline"] = round(mid, 3)
    out["ratio"] = ratio_to_baseline(current, mid)
    out["robust_z"] = robust_z(current, mid, mad)
    return out


def percent_change_series(values: Mapping[str, float]) -> list[dict[str, Any]]:
    """`{iso-date: price}` -> % change versus the first day (for the small oil line). No correlation is computed."""
    ordered = sorted((k, float(v)) for k, v in values.items() if v)
    if len(ordered) < 2:
        return []
    first = ordered[0][1]
    return [{"date": d, "pct": round((v / first - 1.0) * 100.0, 2)} for d, v in ordered]

"""Admin-console "데이터 상태" panel data (T27 Step 5).

Everything here is rendered only inside ``/admin`` (``require_admin``). The public dashboard never receives these
values: it distinguishes "no incidents" from "fetch failed" with neutral wording only.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from war_alarm.api.diagnostics import MapApiFailureLog
from war_alarm.db.repositories import IncidentRepository
from war_alarm.domain.keys import ensure_utc, utc_now
from war_alarm.domain.enums import SeverityLevel

STALE_WARN_SECONDS = 15 * 60  # collection older than this is shown in the warning colour
DEFAULT_WINDOW_HOURS = 24
_DEFAULT_SEVERITIES = (SeverityLevel.CRITICAL, SeverityLevel.HIGH, SeverityLevel.CAUTION)


def humanize_minutes_ago(seconds: float | None) -> str:
    if seconds is None:
        return "기록 없음"
    minutes = int(max(0.0, seconds) // 60)
    if minutes < 1:
        return "1분 미만 전"
    if minutes < 120:
        return f"{minutes}분 전"
    return f"{minutes // 60}시간 전"


def build_source_collection_rows(
    sources: Sequence[Mapping[str, Any]],
    *,
    now: datetime | None = None,
    warn_after_seconds: int = STALE_WARN_SECONDS,
) -> list[dict[str, Any]]:
    """Per-source ``last_success_at`` with "N분 전" and a warning flag after ``warn_after_seconds``."""
    now_utc = ensure_utc(now) if now else utc_now()
    assert now_utc is not None
    rows: list[dict[str, Any]] = []
    for src in sources:
        raw = src.get("last_success_at")
        age: float | None = None
        if raw:
            last = ensure_utc(datetime.fromisoformat(str(raw)))
            assert last is not None
            age = max(0.0, (now_utc - last).total_seconds())
        rows.append(
            {
                "name": src.get("name"),
                "last_success_at": raw,
                "age_label": humanize_minutes_ago(age),
                "warn": age is None or age > warn_after_seconds,
            }
        )
    return rows


def count_recent_incidents(
    session: Session,
    *,
    hours: int = DEFAULT_WINDOW_HOURS,
    now: datetime | None = None,
) -> dict[str, int]:
    """Alert-grade map incidents in the last ``hours`` — same query path as the public map (default severities)."""
    now_utc = ensure_utc(now) if now else utc_now()
    assert now_utc is not None
    since = now_utc - timedelta(hours=hours)
    repo = IncidentRepository(session)
    counts: dict[str, int] = {}
    for key, scope in (("korea", "korea_impact"), ("global", "global")):
        located, unlocated = repo.list_active_map_incidents_and_unlocated(
            since_utc=since,
            severities=list(_DEFAULT_SEVERITIES),
            now=now_utc,
            scope=scope,
        )
        counts[key] = len(located)
        counts[f"{key}_unlocated"] = len(unlocated)
    return counts


def build_data_status(
    session: Session,
    *,
    sources: Sequence[Mapping[str, Any]],
    failure_log: MapApiFailureLog | None,
    hours: int = DEFAULT_WINDOW_HOURS,
    now: datetime | None = None,
) -> dict[str, Any]:
    now_utc = ensure_utc(now) if now else utc_now()
    assert now_utc is not None
    failures = []
    for item in failure_log.recent(5) if failure_log is not None else []:
        occurred = ensure_utc(item.occurred_at)
        assert occurred is not None
        failures.append(
            {
                "status_code": item.status_code,
                "occurred_at": occurred.isoformat(),
                "age_label": humanize_minutes_ago((now_utc - occurred).total_seconds()),
                "request_id": item.request_id,
            }
        )
    rows = build_source_collection_rows(sources, now=now_utc)
    successes = [r["last_success_at"] for r in rows if r["last_success_at"]]
    latest = max(successes) if successes else None
    latest_age = (
        (now_utc - ensure_utc(datetime.fromisoformat(latest))).total_seconds()  # type: ignore[operator]
        if latest
        else None
    )
    return {
        "window_hours": hours,
        "incident_counts": count_recent_incidents(session, hours=hours, now=now_utc),
        "map_failures": failures,
        "source_rows": rows,
        "latest_success_at": latest,
        "latest_success_age_label": humanize_minutes_ago(latest_age),
        "latest_success_warn": latest_age is None or latest_age > STALE_WARN_SECONDS,
        "stale_source_count": sum(1 for r in rows if r["warn"]),
    }

"""보도 기반 국가별 위험 순위 (T28-B Step 1) — pure ranking over already-collected incidents.

The global scope has no meaningful "한반도 긴장도", so the dashboard shows this table instead: alert-grade incidents of
the selected period are grouped by country, scored with the same weights as the tension index's news indicator
(심각×25 + 경계×8) and compared with the country's own average of the 7 days before the period.

Country comes from the incident's resolved place: the existing gazetteer entry (``coordinates.py``) mapped to a country
here. Nothing new is geocoded. Sensor data (military/GPS/maritime) is Korea-centred and is NOT part of this ranking.
This is a count of what was reported, not a risk probability.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from war_alarm.domain.coordinates import (
    GLOBAL_STRATEGIC_GAZETTEER,
    KOREA_THEATER_GAZETTEER,
    GazetteerEntry,
    get_gazetteer_entry,
)

METHOD_NOTE = "보도 기반 국가별 위험 순위"
SCORE_NOTE = "경보급 사건 점수 = 심각×25 + 경계×8 (한반도 긴장도의 보도 지표와 같은 가중치)"
LIMIT_NOTE = "센서(군용 항공·GPS·해상)는 한반도 위주라 이 순위에 넣지 않았다. 보도·분류 오류가 그대로 반영된다."
POINTS = {"critical": 25.0, "high": 8.0}
SEVERITY_LABELS = {"critical": "심각", "high": "경계"}
SEVERITY_RANK = {"critical": 2, "high": 1}
TOP_N = 10
MIN_BASELINE_DAYS = 3.0
BASELINE_DAYS = 7

UNKNOWN_COUNTRY = "국가 미상"
CHOKEPOINT_GROUP = "해상 요충지"

# Global hub -> country. Chokepoints are not countries and are reported separately (CHOKEPOINT_GROUP).
HUB_COUNTRY: dict[str, str] = {
    "키이우": "우크라이나",
    "모스크바": "러시아",
    "텔아비브": "이스라엘",
    "테헤란": "이란",
    "타이베이": "대만",
    "오키나와": "일본",
    "괌": "미국",
    "워싱턴 D.C.": "미국",
    "베이징": "중국",
    "도쿄": "일본",
    "프랑크푸르트": "독일",
    "제네바": "스위스",
    "사우디아라비아": "사우디아라비아",
    "런던": "영국",
    "파리": "프랑스",
    "브뤼셀": "벨기에",
    "베를린": "독일",
    "카이로": "이집트",
    "앙카라": "튀르키예",
    "베이루트": "레바논",
    "다마스쿠스": "시리아",
    "바그다드": "이라크",
    "뉴델리": "인도",
    "캔버라": "호주",
    "바르샤바": "폴란드",
    "암스테르담": "네덜란드",
    "로마": "이탈리아",
    "마드리드": "스페인",
    "로스앤젤레스": "미국",
    "하르툼": "수단",
}

# Korea-theater entries that are not "admin_north" but lie in North Korea (the gazetteer has no country column).
_NORTH_KOREA_NON_ADMIN: frozenset[str] = frozenset(
    {
        name
        for name, e in KOREA_THEATER_GAZETTEER.items()
        if e.type in ("military_site", "facility")
        and (e.latitude >= 38.0 or name == "개성")
        and name not in ("군사분계선", "캠프 케이시", "판문점")
    }
)


def country_of_entry(key: str, entry: GazetteerEntry) -> str | None:
    """Country name for a gazetteer entry, ``CHOKEPOINT_GROUP`` for sea chokepoints, ``None`` when unmapped."""
    if entry.type == "global_chokepoint":
        return CHOKEPOINT_GROUP
    if entry.type == "global_hub":
        return HUB_COUNTRY.get(entry.name) or HUB_COUNTRY.get(key)
    if key in KOREA_THEATER_GAZETTEER or entry.name in KOREA_THEATER_GAZETTEER:
        name = entry.name
        if entry.type == "admin_north" or name in _NORTH_KOREA_NON_ADMIN:
            return "북한"
        if entry.type == "sea_area":
            return None  # 동해·서해 등은 어느 한 나라가 아니다
        return "대한민국"
    return None


def country_of_region(region: str | None) -> str | None:
    """Country for a resolved region key/alias (``None`` when it cannot be attributed)."""
    if not region or region.strip() == "위치 미상":
        return None
    entry = get_gazetteer_entry(region)
    if entry is None:
        return None
    return country_of_entry(entry.name, entry)


def resolve_event_region(region: str | None, title: str | None, summary: str | None) -> str | None:
    """Region key for a stored incident: its own ``region``, else the same text extraction the map uses."""
    if region and region.strip() and region.strip() != "위치 미상":
        return region.strip()
    from war_alarm.pipeline.normalizer import RecordNormalizer  # lazy: heavy import

    text = f"{title or ''} {summary or ''}".strip()
    if not text:
        return None
    extracted, _ = RecordNormalizer._extract_regions(text)
    if extracted:
        return str(extracted)
    overseas = RecordNormalizer.extract_overseas_region(text)
    return str(overseas) if overseas else None


def event_points(severity: str | None) -> float:
    return POINTS.get(str(severity or "").lower(), 0.0)


@dataclass
class CountryRow:
    country: str
    score: float = 0.0
    count: int = 0
    critical: int = 0
    high: int = 0
    top_severity: str = "high"
    latest_at: datetime | None = None
    top_incident: dict[str, Any] | None = None
    incident_ids: list[int] = field(default_factory=list)
    baseline_score: float | None = None

    @property
    def delta(self) -> float | None:
        if self.baseline_score is None:
            return None
        return round(self.score - self.baseline_score, 1)

    def sort_key(self) -> tuple[Any, ...]:
        # score desc, critical count desc, event count desc, latest event desc, name asc (stable tie-break)
        latest = self.latest_at.timestamp() if self.latest_at else 0.0
        return (-self.score, -self.critical, -self.count, -latest, self.country)

    def to_dict(self) -> dict[str, Any]:
        return {
            "country": self.country,
            "score": round(self.score, 1),
            "count": self.count,
            "critical": self.critical,
            "high": self.high,
            "top_severity": self.top_severity,
            "top_severity_label": SEVERITY_LABELS.get(self.top_severity, self.top_severity),
            "top_incident": self.top_incident,
            "incident_ids": list(self.incident_ids),
            "baseline_score": None if self.baseline_score is None else round(self.baseline_score, 1),
            "delta": self.delta,
        }


def _parse_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def rank_countries(
    located: Iterable[Mapping[str, Any]],
    unlocated: Iterable[Mapping[str, Any]] = (),
    *,
    baseline_events: Sequence[Mapping[str, Any]] | None = None,
    window_hours: int = 168,
    baseline_days_covered: float | None = None,
    top_n: int = TOP_N,
) -> dict[str, Any]:
    """Group alert-grade (심각·경계) incidents by country and rank them.

    ``located`` / ``unlocated`` are the map-incident records of the selected period (dicts with ``incident_id``,
    ``title``, ``severity``, ``region``, ``last_observed_at``). ``baseline_events`` are stored incidents of the
    7 days before the period (``region``, ``title``, ``summary``, ``severity``); their per-country score is scaled to the
    window length and shown as ``baseline_score`` (``None`` while less than 3 days of history exist).
    """
    rows: dict[str, CountryRow] = {}
    unknown = CountryRow(UNKNOWN_COUNTRY)
    chokepoint = CountryRow(CHOKEPOINT_GROUP)

    def feed(row: CountryRow, rec: Mapping[str, Any], sev: str) -> None:
        pts = event_points(sev)
        row.score += pts
        row.count += 1
        if sev == "critical":
            row.critical += 1
        else:
            row.high += 1
        at = _parse_dt(rec.get("last_observed_at"))
        if at and (row.latest_at is None or at > row.latest_at):
            row.latest_at = at
        iid = rec.get("incident_id")
        if isinstance(iid, int):
            row.incident_ids.append(iid)
        cand = (SEVERITY_RANK[sev], at.timestamp() if at else 0.0, -(iid if isinstance(iid, int) else 0))
        if row.top_incident is None or cand > row.top_incident["_key"]:
            row.top_incident = {
                "_key": cand,
                "incident_id": iid if isinstance(iid, int) else None,
                "title": str(rec.get("title") or ""),
                "severity": sev,
                "severity_label": SEVERITY_LABELS[sev],
                "region": rec.get("region"),
            }
        row.top_severity = "critical" if row.critical else "high"

    for rec in located:
        sev = str(rec.get("severity") or "").lower()
        if sev not in POINTS:
            continue
        country = country_of_region(rec.get("region"))
        if country == CHOKEPOINT_GROUP:
            feed(chokepoint, rec, sev)
        elif country is None:
            feed(unknown, rec, sev)
        else:
            feed(rows.setdefault(country, CountryRow(country)), rec, sev)
    for rec in unlocated:
        sev = str(rec.get("severity") or "").lower()
        if sev in POINTS:
            feed(unknown, rec, sev)

    baseline_ready = baseline_events is not None and (baseline_days_covered or 0.0) >= MIN_BASELINE_DAYS
    if baseline_ready:
        scale = max(1.0, float(window_hours)) / (BASELINE_DAYS * 24.0)
        totals: dict[str, float] = {}
        for ev in baseline_events or ():
            sev = str(ev.get("severity") or "").lower()
            if sev not in POINTS:
                continue
            region = resolve_event_region(ev.get("region"), ev.get("title"), ev.get("summary"))
            country = country_of_region(region)
            if country is None or country == CHOKEPOINT_GROUP:
                continue
            totals[country] = totals.get(country, 0.0) + POINTS[sev]
        for name, row in rows.items():
            row.baseline_score = totals.get(name, 0.0) * scale

    ordered = sorted(rows.values(), key=CountryRow.sort_key)
    out_rows = []
    for rank, row in enumerate(ordered[: max(1, top_n)], start=1):
        d = row.to_dict()
        if d["top_incident"]:
            d["top_incident"].pop("_key", None)
        d["rank"] = rank
        out_rows.append(d)
    return {
        "method_note": METHOD_NOTE,
        "score_note": SCORE_NOTE,
        "limit_note": LIMIT_NOTE,
        "window_hours": int(window_hours),
        "rows": out_rows,
        "total_countries": len(ordered),
        "unattributed": {
            "unknown_count": unknown.count,
            "chokepoint_count": chokepoint.count,
            "unknown_incident_ids": list(unknown.incident_ids),
            "chokepoint_incident_ids": list(chokepoint.incident_ids),
        },
        "baseline_ready": bool(baseline_ready),
        "baseline_note": (
            f"증감 = 기간 점수 − 직전 {BASELINE_DAYS}일 점수를 기간 길이로 환산한 평균"
            if baseline_ready
            else f"기준선 축적 중(수집 {MIN_BASELINE_DAYS:.0f}일 미만) — 증감은 표시하지 않음"
        ),
    }


def all_hub_keys_mapped() -> list[str]:
    """Hub/chokepoint gazetteer keys with no country (empty list when the table is complete). Used by a test."""
    missing = []
    for key, e in GLOBAL_STRATEGIC_GAZETTEER.items():
        if country_of_entry(key, e) is None:
            missing.append(key)
    return missing


def compute_live_country_risk(session: Any, *, hours: int = 168, now: datetime | None = None) -> dict[str, Any]:
    """Read the selected period from the database and rank countries (scope ``global``, 심각·경계 only)."""
    from datetime import timedelta

    from sqlalchemy import func, select

    from war_alarm.db.models import Incident
    from war_alarm.db.repositories import (
        list_scoped_incident_severity_events,
        query_clustered_map_incidents_and_unlocated,
    )
    from war_alarm.domain.enums import SeverityLevel
    from war_alarm.domain.keys import ensure_utc, utc_now

    now_utc = ensure_utc(now) if now else utc_now()
    assert now_utc is not None
    hours = max(1, int(hours))
    start = now_utc - timedelta(hours=hours)
    located, unlocated = query_clustered_map_incidents_and_unlocated(
        session,
        since_utc=start,
        severities=[SeverityLevel.CRITICAL, SeverityLevel.HIGH],
        now=now_utc,
        scope="global",
    )
    ref_start = start - timedelta(days=BASELINE_DAYS)
    events = [
        e
        for e in list_scoped_incident_severity_events(
            session, scope="global", since=ref_start, severities=[SeverityLevel.CRITICAL, SeverityLevel.HIGH]
        )
        if e["event_at"] is not None and e["event_at"] < start
    ]
    earliest = session.execute(select(func.min(Incident.first_observed_at))).scalar()
    earliest_utc = ensure_utc(earliest) if earliest else None
    covered = 0.0
    if earliest_utc is not None:
        covered = min(float(BASELINE_DAYS), max(0.0, (start - earliest_utc).total_seconds() / 86400.0))
    return rank_countries(
        located,
        unlocated,
        baseline_events=events,
        window_hours=hours,
        baseline_days_covered=covered,
    )

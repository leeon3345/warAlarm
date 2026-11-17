"""Web router serving SSR HTML dashboard templates (T07)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from war_alarm.api.deps import get_readonly_db_session
from war_alarm.db.models import Incident
from war_alarm.db.repositories import (
    get_alert_outbox_summary,
    get_incident_detail_with_provenance,
    get_system_status_telemetry,
    list_incidents_paginated,
    list_sources_with_freshness,
)
from war_alarm.domain.coordinates import resolve_coordinate_details

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

web_router = APIRouter(include_in_schema=False)

RISK_DOMAIN_CATALOG: tuple[dict[str, str], ...] = (
    {
        "key": "war_military",
        "label": "전쟁·군사 위협",
        "description": "미사일 발사, 공습·경계, 접경 충돌, 화생방·핵, 군사훈련·위성 발사",
    },
    {
        "key": "cyber_hacking",
        "label": "사이버·해킹·전자전",
        "description": "사이버 침해, 해킹·악성코드, 가상자산 탈취, GPS·전파 교란",
    },
    {
        "key": "financial_sanctions",
        "label": "금융·제재·경제안보",
        "description": "금융·경제 제재, 자산 동결, 자금세탁, 불법 환적·외화벌이",
    },
    {
        "key": "civil_defense",
        "label": "민방위·주민대피",
        "description": "대피령, 방공호·주민 통제, 대피 안내",
    },
    {
        "key": "diplomatic_general",
        "label": "외교·군사회담·기타 안보",
        "description": "군사회담, 외교 성명 및 일반 안보 동향",
    },
)

_RISK_DOMAIN_INDEX: dict[str, int] = {
    entry["key"]: idx for idx, entry in enumerate(RISK_DOMAIN_CATALOG)
}
_RISK_DOMAIN_BY_KEY: dict[str, dict[str, str]] = {
    entry["key"]: entry for entry in RISK_DOMAIN_CATALOG
}

_CYBER_HACKING_KEYWORDS: tuple[str, ...] = (
    "해킹",
    "사이버",
    "랜섬웨어",
    "악성코드",
    "디도스",
    "ddos",
    "라자루스",
    "lazarus",
    "김수키",
    "kimsuky",
    "안다리엘",
    "암호화폐 탈취",
    "가상자산 탈취",
    "전산망",
    "gps 교란",
    "전파 교란",
    "전파교란",
    "gps jamming",
    "cyber",
    "hacking",
)

_FINANCIAL_SANCTIONS_KEYWORDS: tuple[str, ...] = (
    "금융",
    "대북제재",
    "대북 제재",
    "경제제재",
    "독자제재",
    "자금세탁",
    "세컨더리 보이콧",
    "자산 동결",
    "자산동결",
    "외화벌이",
    "불법 환적",
    "밀수",
    "환율",
    "금융시장",
    "바이낸스",
    "제재 위반",
    "sanctions",
    "money laundering",
    "financial",
)

_WAR_MILITARY_INCIDENT_TYPES: frozenset[str] = frozenset(
    {
        "air_raid",
        "missile",
        "satellite_launch",
        "border_clash",
        "nuclear_cbrn",
        "force_protection",
        "military_exercise",
        "crisis_air",
        "military_action",
    }
)

_WAR_MILITARY_KEYWORDS: tuple[str, ...] = (
    "교전",
    "포격",
    "탄도미사일",
    "순항미사일",
    "공습",
    "무력 도발",
    "핵실험",
    "전쟁",
    "warfare",
)

_CIVIL_DEFENSE_KEYWORDS: tuple[str, ...] = (
    "대피령",
    "방공호",
    "주민 대피",
    "민방위",
)

_SEVERITY_RANK: dict[str, int] = {
    "critical": 4,
    "high": 3,
    "caution": 2,
    "info": 1,
    "none": 0,
}

_UNLOCATED_REGION_TOKENS: frozenset[str] = frozenset(
    {"", "미지정", "위치 미상", "전국/미지정", "__global_unassigned__"}
)

DASHBOARD_RISK_BOARD_SAMPLE_LIMIT: int = 30

RISK_DOMAIN_RULES: dict[str, Any] = {
    "cyber_keywords": list(_CYBER_HACKING_KEYWORDS),
    "financial_keywords": list(_FINANCIAL_SANCTIONS_KEYWORDS),
    "civil_keywords": list(_CIVIL_DEFENSE_KEYWORDS),
    "war_incident_types": sorted(_WAR_MILITARY_INCIDENT_TYPES),
    "war_keywords": list(_WAR_MILITARY_KEYWORDS),
    "labels": {entry["key"]: entry["label"] for entry in RISK_DOMAIN_CATALOG},
}


def _extract_value(item: Any, field: str, default: Any = None) -> Any:
    if isinstance(item, Mapping):
        return item.get(field, default)
    return getattr(item, field, default)


def _enum_lower(value: Any, default: str = "") -> str:
    if value is None:
        return default
    raw = value.value if hasattr(value, "value") else value
    return str(raw).strip().lower() or default


def _pct(part: int, total: int) -> float:
    if total <= 0:
        return 0.0
    return round((part / total) * 100.0, 1)


def classify_risk_domain(
    incident_type: str | None,
    title: str | None = "",
    summary: str | None = "",
) -> dict[str, str]:
    """Deterministically map an incident into one of 5 observed risk domains."""
    inc_type = (incident_type or "").strip().lower()
    haystack = f"{title or ''} {summary or ''}".lower()

    if any(kw in haystack for kw in RISK_DOMAIN_RULES["cyber_keywords"]):
        return _RISK_DOMAIN_BY_KEY["cyber_hacking"]
    if any(kw in haystack for kw in RISK_DOMAIN_RULES["financial_keywords"]):
        return _RISK_DOMAIN_BY_KEY["financial_sanctions"]
    if inc_type == "evacuation" or any(kw in haystack for kw in RISK_DOMAIN_RULES["civil_keywords"]):
        return _RISK_DOMAIN_BY_KEY["civil_defense"]
    if inc_type in RISK_DOMAIN_RULES["war_incident_types"] or any(
        kw in haystack for kw in RISK_DOMAIN_RULES["war_keywords"]
    ):
        return _RISK_DOMAIN_BY_KEY["war_military"]
    return _RISK_DOMAIN_BY_KEY["diplomatic_general"]


def build_risk_board_summary(
    incidents: Sequence[Any],
    *,
    sample_limit: int = DASHBOARD_RISK_BOARD_SAMPLE_LIMIT,
) -> dict[str, Any]:
    """Compute observed risk indicator KPIs, domain percentages, and location percentages."""
    total_count = len(incidents)
    severity_counts: dict[str, int] = {
        "critical": 0,
        "high": 0,
        "caution": 0,
        "info": 0,
    }
    verified_count = 0
    unlocated_count = 0
    highest_sev_key = "none"

    domain_counts: dict[str, int] = {entry["key"]: 0 for entry in RISK_DOMAIN_CATALOG}
    domain_highest_sev: dict[str, str] = {entry["key"]: "none" for entry in RISK_DOMAIN_CATALOG}

    region_stats: dict[str, dict[str, Any]] = {}

    for inc in incidents:
        sev = _enum_lower(_extract_value(inc, "severity"), "info")
        if sev not in severity_counts:
            sev = "info"
        severity_counts[sev] += 1
        if _SEVERITY_RANK[sev] > _SEVERITY_RANK[highest_sev_key]:
            highest_sev_key = sev

        ver = _enum_lower(_extract_value(inc, "verification_status"), "unverified")
        if ver in ("official_confirmed", "multi_source_confirmed"):
            verified_count += 1

        raw_region = (_extract_value(inc, "region") or "").strip()
        is_unlocated = raw_region in _UNLOCATED_REGION_TOKENS
        if is_unlocated:
            unlocated_count += 1
            region_label = "위치 미상/미지정"
        else:
            region_label = raw_region

        domain_meta = classify_risk_domain(
            _extract_value(inc, "incident_type"),
            _extract_value(inc, "representative_title") or _extract_value(inc, "title"),
            _extract_value(inc, "summary"),
        )
        d_key = domain_meta["key"]
        domain_counts[d_key] += 1
        if _SEVERITY_RANK[sev] > _SEVERITY_RANK[domain_highest_sev[d_key]]:
            domain_highest_sev[d_key] = sev

        reg_entry = region_stats.get(region_label)
        if reg_entry is None:
            reg_entry = {
                "region": region_label,
                "count": 0,
                "highest_severity": "none",
                "domain_counts": {},
                "is_unlocated": is_unlocated,
            }
            region_stats[region_label] = reg_entry
        reg_entry["count"] += 1
        if _SEVERITY_RANK[sev] > _SEVERITY_RANK[reg_entry["highest_severity"]]:
            reg_entry["highest_severity"] = sev
        reg_entry["domain_counts"][d_key] = reg_entry["domain_counts"].get(d_key, 0) + 1

    alert_grade_count = (
        severity_counts["critical"] + severity_counts["high"] + severity_counts["caution"]
    )
    located_count = total_count - unlocated_count

    severity_pcts = {
        key: _pct(cnt, total_count) for key, cnt in severity_counts.items()
    }

    domains: list[dict[str, Any]] = []
    for entry in RISK_DOMAIN_CATALOG:
        d_key = entry["key"]
        cnt = domain_counts[d_key]
        domains.append(
            {
                "key": d_key,
                "label": entry["label"],
                "description": entry["description"],
                "count": cnt,
                "pct": _pct(cnt, total_count),
                "highest_severity": domain_highest_sev[d_key].upper(),
            }
        )
    domains.sort(
        key=lambda d: (
            -d["count"],
            -_SEVERITY_RANK.get(d["highest_severity"].lower(), 0),
            _RISK_DOMAIN_INDEX[d["key"]],
        )
    )

    regions: list[dict[str, Any]] = []
    for reg_entry in region_stats.values():
        d_counts: dict[str, int] = reg_entry["domain_counts"]
        dominant_key = min(
            d_counts.keys(),
            key=lambda k: (-d_counts[k], _RISK_DOMAIN_INDEX[k]),
        )
        regions.append(
            {
                "region": reg_entry["region"],
                "count": reg_entry["count"],
                "pct": _pct(reg_entry["count"], total_count),
                "highest_severity": reg_entry["highest_severity"].upper(),
                "dominant_domain_label": _RISK_DOMAIN_BY_KEY[dominant_key]["label"],
                "is_unlocated": reg_entry["is_unlocated"],
            }
        )
    regions.sort(
        key=lambda r: (
            -r["count"],
            -_SEVERITY_RANK.get(r["highest_severity"].lower(), 0),
            r["region"],
        )
    )

    top_domain = (
        {
            "label": domains[0]["label"],
            "count": domains[0]["count"],
            "pct": domains[0]["pct"],
        }
        if total_count > 0 and domains and domains[0]["count"] > 0
        else {"label": "관측 없음", "count": 0, "pct": 0.0}
    )
    top_region = (
        {
            "region": regions[0]["region"],
            "count": regions[0]["count"],
            "pct": regions[0]["pct"],
        }
        if regions
        else {"region": "관측 없음", "count": 0, "pct": 0.0}
    )

    return {
        "total_count": total_count,
        "sample_limit": sample_limit,
        "alert_grade_count": alert_grade_count,
        "alert_grade_pct": _pct(alert_grade_count, total_count),
        "verified_count": verified_count,
        "verified_pct": _pct(verified_count, total_count),
        "located_count": located_count,
        "located_pct": _pct(located_count, total_count),
        "unlocated_count": unlocated_count,
        "unlocated_pct": _pct(unlocated_count, total_count),
        "highest_severity": highest_sev_key.upper(),
        "severity_counts": severity_counts,
        "severity_pcts": severity_pcts,
        "domains": domains,
        "regions": regions,
        "top_domain": top_domain,
        "top_region": top_region,
    }


@web_router.get("/", response_class=HTMLResponse)
def render_dashboard(
    request: Request,
    session: Session = Depends(get_readonly_db_session),
) -> HTMLResponse:
    """Render the Situation Room live operations dashboard."""
    system_status = get_system_status_telemetry(session)
    incidents, next_cursor, has_more = list_incidents_paginated(
        session, limit=DASHBOARD_RISK_BOARD_SAMPLE_LIMIT
    )
    sources = list_sources_with_freshness(session)
    alert_summary = get_alert_outbox_summary(session)
    risk_board = build_risk_board_summary(
        incidents, sample_limit=DASHBOARD_RISK_BOARD_SAMPLE_LIMIT
    )

    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "system_status": system_status,
            "incidents": incidents,
            "incidents_next_cursor": next_cursor,
            "incidents_has_more": has_more,
            "sources": sources,
            "alert_summary": alert_summary,
            "risk_board": risk_board,
            "risk_domain_rules": RISK_DOMAIN_RULES,
        },
    )


_REPORT_KIND_LABELS: dict[str, str] = {
    "event": "실제 발생 사건 (event)",
    "reaction": "반응·입장 담화 (reaction)",
    "analysis": "분석·해설 (analysis)",
}

_MAP_EXCLUSION_LABELS: dict[str, str] = {
    "non_security_type": "비안보 일반 유형",
    "non_event_report": "비사건성 보도",
    "location_unknown": "구체 지명 미상 (위치 미상 패널 분리)",
    "no_location": "지명 정보 없음",
    "dateline_only": "바이라인 지명만 존재",
    "digest_article": "종합·요약형 기사",
    "stale_article": "발행 시점 기준 경과",
    "published_at_missing": "발행 시각 누락",
}

_PRECISION_LABELS: dict[str, str] = {
    "exact": "지점 좌표 (exact) — 특정 시설·지점 좌표",
    "representative": "대표 좌표 (representative) — 행정구역 중심이나 해역 대표점",
    "area": "영역 임시 대표 좌표 (area) — 선·구역 등 영역을 나타내는 임시 대표 좌표",
}


def _format_coord_source_label(coord_source: str | None) -> str:
    raw = (coord_source or "").strip()
    if not raw:
        return "해당 없음"
    if raw == "official_gazetteer":
        return "가제티어 기준 (official_gazetteer)"
    if raw == "unverified":
        return "미검증 근사 (unverified)"
    if raw.startswith("wikidata/"):
        return f"Wikidata 기준 ({raw})"
    return raw


def build_incident_geo_meta(
    detail: Mapping[str, Any],
    inc_row: Incident | None = None,
) -> dict[str, Any]:
    """Build Task S-03 explainability metadata for map eligibility and coordinate precision."""
    title = str(detail.get("representative_title") or "")
    summary = str(detail.get("summary") or "")
    incident_type = str(detail.get("incident_type") or "")
    region = detail.get("region")

    domain_meta = classify_risk_domain(incident_type, title, summary)
    report_kind = (
        getattr(inc_row, "report_kind", None)
        or detail.get("report_kind")
        or "event"
    )
    map_eligible = bool(
        getattr(inc_row, "map_eligible", detail.get("map_eligible", False))
    )
    map_exclusion_reason = (
        getattr(inc_row, "map_exclusion_reason", None)
        if inc_row is not None
        else detail.get("map_exclusion_reason")
    )

    text_hint = f"{title} {summary}".strip()
    coords = resolve_coordinate_details(
        region,
        text_hint=text_hint or None,
        fallback_to_default=False,
    )
    if coords is not None:
        lat, lon, precision, needs_review, coord_source = coords
        has_coordinates = True
        precision_label = _PRECISION_LABELS.get(precision, precision)
        coord_source_label = _format_coord_source_label(coord_source)
        review_status_label = (
            "좌표 미검증 (검토 필요)" if needs_review else "검토 필요 플래그 없음"
        )
    else:
        lat = None
        lon = None
        precision = None
        needs_review = False
        coord_source = None
        has_coordinates = False
        precision_label = "좌표 미지정 (구체 지명 없음)"
        coord_source_label = "해당 없음"
        review_status_label = "좌표 없음"

    return {
        "risk_domain_label": domain_meta["label"],
        "report_kind": report_kind,
        "report_kind_label": _REPORT_KIND_LABELS.get(report_kind, report_kind),
        "map_eligible": map_eligible,
        "map_exclusion_reason": map_exclusion_reason,
        "map_exclusion_reason_label": (
            _MAP_EXCLUSION_LABELS.get(map_exclusion_reason, map_exclusion_reason)
            if map_exclusion_reason
            else None
        ),
        "has_coordinates": has_coordinates,
        "latitude": lat,
        "longitude": lon,
        "precision": precision,
        "precision_label": precision_label,
        "coord_source": coord_source,
        "coord_source_label": coord_source_label,
        "needs_review": needs_review,
        "review_status_label": review_status_label,
    }


@web_router.get("/incidents/{id}", response_class=HTMLResponse)
def render_incident_detail(
    id: int,
    request: Request,
    session: Session = Depends(get_readonly_db_session),
) -> HTMLResponse:
    """Render incident detail with provenance timeline and 3-axis assessments."""
    detail = get_incident_detail_with_provenance(session, id)
    if detail is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Incident #{id} was not found",
        )

    inc_row = session.get(Incident, id)
    geo_meta = build_incident_geo_meta(detail, inc_row)
    system_status = get_system_status_telemetry(session)

    return templates.TemplateResponse(
        request=request,
        name="incident_detail.html",
        context={
            "system_status": system_status,
            "incident": detail,
            "geo_meta": geo_meta,
        },
    )

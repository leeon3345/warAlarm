"""Web router serving SSR HTML dashboard templates (T07)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import timedelta, timezone
import os
from pathlib import Path
import socket
from typing import Any, Literal
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from war_alarm.api.deps import get_readonly_db_session, require_admin
from war_alarm.monitoring.ops_log import (
    AiStatusStore,
    IngestFailureLog,
    build_ingest_failure_view,
    evaluate_ai_state,
    resolve_ops_redis_client,
)
from war_alarm.web.display import (
    DISPLAY_NOISE_RULES,
    card_status,
    clean_display_text,
    display_value,
    format_kst,
    format_relative,
    group_incident_items,
    incident_type_label,
    same_incident_group,
    verification_label,
)
from war_alarm.config import get_settings
from war_alarm.web.static_assets import StaticUrlResolver
from war_alarm.db.models import Incident
from war_alarm.domain.keys import utc_now as utc_now_local
from war_alarm.db.repositories import (
    get_alert_outbox_summary,
    get_all_notification_preferences,
    get_incident_detail_with_provenance,
    get_incident_overview_counts,
    get_notification_preferences,
    get_risk_baseline_telemetry,
    get_system_status_telemetry,
    list_corrected_incident_ids,
    list_group_candidate_items,
    list_incidents_paginated,
    list_sources_with_freshness,
)
from war_alarm.domain.coordinates import resolve_coordinate_details
from war_alarm.pipeline.classifier.base import CLASSIFIER_PROMPT_VERSION
from war_alarm.pipeline.normalizer import split_accidental_compounds
from war_alarm.web import about as about_data
from war_alarm.web.data_status import build_data_status
from war_alarm.web.sensor_insight import (
    compute_gps_jamming_index,
    compute_incident_sensor_context,
    gps_kpi,
    telemetry_scope_for,
)

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"

def _map_tile_context(request: Request) -> dict[str, str]:
    settings = getattr(request.app.state, "settings", None) or get_settings()
    return {"url": settings.map_tile_url, "attribution": settings.map_tile_attribution}


STATIC_DIR = BASE_DIR / "static"
static_url = StaticUrlResolver(STATIC_DIR)

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.globals["static_url"] = static_url
templates.env.filters["display_text"] = clean_display_text
templates.env.filters["display_value"] = display_value
templates.env.filters["kst_time"] = format_kst
templates.env.filters["relative_time"] = format_relative
templates.env.filters["type_label"] = incident_type_label
templates.env.filters["verification_label"] = verification_label
templates.env.filters["card_status"] = card_status
templates.env.globals["DISPLAY_NOISE_RULES"] = [list(rule) for rule in DISPLAY_NOISE_RULES]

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
    {
        "key": "disease_health",
        "label": "질병·보건·전염병",
        "description": "감염병 유행, WHO 공중보건 경보, 검역·방역 비상사태",
    },
    {
        "key": "disaster_safety",
        "label": "재난·기상·대형사고",
        "description": "지진, 기상특보(대설·호우·태풍), 대형 화재·산불, 재난 경보",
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
    "사이버공격",
    "랜섬웨어",
    "악성코드",
    "디도스",
    "ddos",
    "개인정보 유출",
    "개인정보유출",
    "정보 유출",
    "정보유출",
    "데이터 유출",
    "데이터유출",
    "고객정보 유출",
    "계정 탈취",
    "침해사고",
    "침해 사고",
    "보안 사고",
    "보안사고",
    "전산 마비",
    "전산마비",
    "시스템 마비",
    "라자루스",
    "lazarus",
    "김수키",
    "kimsuky",
    "안다리엘",
    "andariel",
    "암호화폐 탈취",
    "가상자산 탈취",
    "전산망",
    "gps 교란",
    "전파 교란",
    "전파교란",
    "gps jamming",
    "data breach",
    "credential theft",
    "cyber intrusion",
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

_DISEASE_HEALTH_KEYWORDS: tuple[str, ...] = (
    "감염병",
    "전염병",
    "확진",
    "팬데믹",
    "조류인플루엔자",
    "독감",
    "콜레라",
    "에볼라",
    "질병관리청",
    "who 경보",
    "공중보건 비상",
    "epidemic",
    "pandemic",
    "outbreak",
    "pathogen",
    "quarantine",
    "disease",
)

_DISASTER_SAFETY_KEYWORDS: tuple[str, ...] = (
    "산불",
    "대형 화재",
    "대형화재",
    "화재 대응",
    "지진",
    "지진해일",
    "쓰나미",
    "대설",
    "호우",
    "태풍",
    "산사태",
    "홍수",
    "한파주의보",
    "한파경보",
    "강풍주의보",
    "강풍경보",
    "긴급재난문자",
    "화학물질 유출",
    "가스 폭발",
    "재난안전",
)

_AI_RISK_DOMAIN_TO_CATALOG_KEY: dict[str, str] = {
    "war_geopolitics": "war_military",
    "cyber_security": "cyber_hacking",
    "finance_macro": "financial_sanctions",
    "disease_health": "disease_health",
    "disaster_safety": "disaster_safety",
    "irrelevant": "diplomatic_general",
}

_SEVERITY_RANK: dict[str, int] = {
    "critical": 5,
    "high": 4,
    "caution": 3,
    "low": 2,
    "info": 1,
    "none": 0,
}

_UNLOCATED_REGION_TOKENS: frozenset[str] = frozenset(
    {"", "미지정", "위치 미상", "전국/미지정", "__global_unassigned__"}
)

DASHBOARD_RISK_BOARD_SAMPLE_LIMIT: int = 30
DASHBOARD_FEED_PAGE_SIZE: int = 10

RISK_DOMAIN_RULES: dict[str, Any] = {
    "cyber_incident_types": ["cyber_attack"],
    "cyber_keywords": list(_CYBER_HACKING_KEYWORDS),
    "financial_incident_types": ["market_shock"],
    "financial_keywords": list(_FINANCIAL_SANCTIONS_KEYWORDS),
    "disease_incident_types": ["disease_outbreak"],
    "disease_keywords": list(_DISEASE_HEALTH_KEYWORDS),
    "disaster_incident_types": ["natural_disaster", "major_fire"],
    "disaster_keywords": list(_DISASTER_SAFETY_KEYWORDS),
    "civil_keywords": list(_CIVIL_DEFENSE_KEYWORDS),
    "war_incident_types": sorted(_WAR_MILITARY_INCIDENT_TYPES),
    "war_keywords": list(_WAR_MILITARY_KEYWORDS),
    "ai_domain_map": dict(_AI_RISK_DOMAIN_TO_CATALOG_KEY),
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
    *,
    ai_risk_domain: str | None = None,
) -> dict[str, str]:
    """Map an incident into observed risk domains, preferring persisted AI classification when available."""
    inc_type = (incident_type or "").strip().lower()
    ai_dom = (ai_risk_domain or "").strip().lower()
    mapped_key = RISK_DOMAIN_RULES["ai_domain_map"].get(ai_dom)
    if mapped_key and mapped_key in _RISK_DOMAIN_BY_KEY:
        if ai_dom == "war_geopolitics" and inc_type in ("natural_disaster", "major_fire"):
            return _RISK_DOMAIN_BY_KEY["disaster_safety"]
        if ai_dom == "war_geopolitics" and inc_type == "evacuation":
            return _RISK_DOMAIN_BY_KEY["civil_defense"]
        return _RISK_DOMAIN_BY_KEY[mapped_key]

    haystack = split_accidental_compounds(f"{title or ''} {summary or ''}").lower()

    if inc_type in RISK_DOMAIN_RULES["cyber_incident_types"] or any(
        kw in haystack for kw in RISK_DOMAIN_RULES["cyber_keywords"]
    ):
        return _RISK_DOMAIN_BY_KEY["cyber_hacking"]
    if inc_type in RISK_DOMAIN_RULES["financial_incident_types"] or any(
        kw in haystack for kw in RISK_DOMAIN_RULES["financial_keywords"]
    ):
        return _RISK_DOMAIN_BY_KEY["financial_sanctions"]
    if inc_type in RISK_DOMAIN_RULES["disease_incident_types"] or any(
        kw in haystack for kw in RISK_DOMAIN_RULES["disease_keywords"]
    ):
        return _RISK_DOMAIN_BY_KEY["disease_health"]
    if inc_type in RISK_DOMAIN_RULES["disaster_incident_types"] or any(
        kw in haystack for kw in RISK_DOMAIN_RULES["disaster_keywords"]
    ):
        return _RISK_DOMAIN_BY_KEY["disaster_safety"]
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
    baseline_stats: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute observed risk indicator KPIs, safety score baseline, domain percentages, and location percentages."""
    total_count = len(incidents)
    severity_counts: dict[str, int] = {
        "critical": 0,
        "high": 0,
        "caution": 0,
        "low": 0,
        "info": 0,
    }
    verified_count = 0
    unlocated_count = 0
    highest_sev_key = "none"

    domain_counts: dict[str, int] = {entry["key"]: 0 for entry in RISK_DOMAIN_CATALOG}
    domain_highest_sev: dict[str, str] = {entry["key"]: "none" for entry in RISK_DOMAIN_CATALOG}
    theater_counts: dict[str, int] = {
        "korea_peninsula": 0,
        "global": 0,
        "both": 0,
        "unclassified": 0,
    }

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

        theater_val = _enum_lower(_extract_value(inc, "theater"), "")
        if theater_val in ("korea_peninsula", "global", "both"):
            theater_counts[theater_val] += 1
        else:
            theater_counts["unclassified"] += 1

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
            ai_risk_domain=_extract_value(inc, "risk_domain"),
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

    if baseline_stats is not None:
        all_window_total = int(baseline_stats.get("all_window_total") or 0)
        all_7d_total = int(baseline_stats.get("all_7d_total") or 0)
        info_count = int(baseline_stats.get("info_count") or 0)
        normal_or_info_count = int(baseline_stats.get("normal_or_info_count") or 0)
        normal_traffic_pct = float(baseline_stats.get("normal_traffic_pct") or 100.0)
        safety_score = float(baseline_stats.get("safety_score") or 100.0)
        avg_7d_safety_score = float(baseline_stats.get("avg_7d_safety_score") or 100.0)
        coverage_days = float(baseline_stats.get("coverage_days") or 0.0)
        score_confidence = str(baseline_stats.get("score_confidence") or "low")
    else:
        coverage_days = 0.0
        score_confidence = "low"
        all_window_total = total_count
        all_7d_total = total_count
        info_count = severity_counts["info"]
        normal_or_info_count = severity_counts["info"] + severity_counts["low"] + severity_counts["caution"]
        normal_traffic_pct = _pct(normal_or_info_count, total_count) if total_count > 0 else 100.0
        weighted_pts = (
            severity_counts["critical"] * 25.0
            + severity_counts["high"] * 8.0
            + severity_counts["caution"] * 1.0
        )
        daily_pts = weighted_pts / 3.0
        safety_score = round(100.0 * (60.0 / (60.0 + daily_pts)), 1)
        avg_7d_daily_pts = weighted_pts / 7.0
        avg_7d_safety_score = round(100.0 * (60.0 / (60.0 + avg_7d_daily_pts)), 1)

    if safety_score >= 80.0:
        safety_grade = "SAFE"
        safety_label = "안전 (평시 수준)"
    elif safety_score >= 60.0:
        safety_grade = "GUARDED"
        safety_label = "관심 (국지적 주의)"
    elif safety_score >= 40.0:
        safety_grade = "ELEVATED"
        safety_label = "주의 (경보 다수)"
    else:
        safety_grade = "HIGH_RISK"
        safety_label = "위험 (고위험 경보)"

    score_delta = round(safety_score - avg_7d_safety_score, 1)
    if all_7d_total == 0 and all_window_total == 0:
        baseline_trend_label = "표본 축적 중 (관측 없음)"
    elif baseline_stats is not None and coverage_days < 3.0:
        # 수집 기간이 짧으면 '현재'와 '7일 평균'이 사실상 같은 표본이라 비교 자체가 무의미하다.
        baseline_trend_label = f"기준선 축적 중 (수집 {coverage_days:.1f}일째, 3일 이후 비교)"
    elif score_delta >= 5.0:
        baseline_trend_label = f"7일 평균 대비 +{score_delta:.1f}점 양호"
    elif score_delta <= -5.0:
        baseline_trend_label = f"7일 평균 대비 {score_delta:.1f}점 하락 (주의)"
    else:
        baseline_trend_label = "7일 누적 평균과 유사 수준"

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
        "theater_counts": theater_counts,
        "top_domain": top_domain,
        "top_region": top_region,
        "safety_score": safety_score,
        "safety_grade": safety_grade,
        "safety_label": safety_label,
        "avg_7d_safety_score": avg_7d_safety_score,
        "baseline_trend_label": baseline_trend_label,
        "coverage_days": coverage_days,
        "score_confidence": score_confidence,
        "score_confidence_label": {
            "high": "신뢰도 높음",
            "medium": "신뢰도 보통",
            "low": "신뢰도 낮음 (표본 부족)",
        }.get(score_confidence, "신뢰도 낮음 (표본 부족)"),
        "normal_traffic_pct": normal_traffic_pct,
        "all_window_total": all_window_total,
        "all_7d_total": all_7d_total,
        "info_count": info_count,
        "normal_or_info_count": normal_or_info_count,
    }


_NON_GEO_DOMAIN_CARD_SPECS: tuple[dict[str, str], ...] = (
    {
        "key": "cyber_hacking",
        "icon": "shield",
        "label": "사이버·보안 주요 경보",
        "description": "사이버 침해, 취약점·보안 업데이트, 가상자산 탈취",
    },
    {
        "key": "disease_health",
        "icon": "virus",
        "label": "질병·보건·방역 주요 경보",
        "description": "감염병 유행, 공중보건 경보, 검역·방역 조치",
    },
    {
        "key": "financial_sanctions",
        "icon": "chart",
        "label": "금융·제재·경제안보 주요 경보",
        "description": "대북제재, 금융시장 충격, 긴급 유동성 경보",
    },
)


def build_non_geo_domain_cards(
    incidents: Sequence[Any],
    *,
    per_domain_limit: int = 4,
) -> list[dict[str, Any]]:
    """Build structured summary cards for non-map domains (cyber, health, finance)."""
    grouped: dict[str, list[dict[str, Any]]] = {
        spec["key"]: [] for spec in _NON_GEO_DOMAIN_CARD_SPECS
    }
    highest: dict[str, str] = {spec["key"]: "none" for spec in _NON_GEO_DOMAIN_CARD_SPECS}

    for inc in incidents:
        domain_meta = classify_risk_domain(
            _extract_value(inc, "incident_type"),
            _extract_value(inc, "representative_title") or _extract_value(inc, "title"),
            _extract_value(inc, "summary"),
            ai_risk_domain=_extract_value(inc, "risk_domain"),
        )
        d_key = domain_meta["key"]
        if d_key not in grouped:
            continue

        sev = _enum_lower(_extract_value(inc, "severity"), "info")
        if sev not in _SEVERITY_RANK:
            sev = "info"
        if _SEVERITY_RANK[sev] > _SEVERITY_RANK[highest[d_key]]:
            highest[d_key] = sev

        ai_cls = _extract_value(inc, "ai_classification")
        reason_ko = ""
        if isinstance(ai_cls, Mapping) and ai_cls.get("reason_ko"):
            reason_ko = str(ai_cls.get("reason_ko")).strip()
        if not reason_ko:
            reason_ko = str(_extract_value(inc, "summary") or "").strip()

        grouped[d_key].append(
            {
                "id": _extract_value(inc, "id"),
                "title": _extract_value(inc, "representative_title")
                or _extract_value(inc, "title")
                or "",
                "severity": sev.upper(),
                "region": (_extract_value(inc, "region") or "").strip() or "전국/분야별",
                "event_time": _extract_value(inc, "event_time")
                or _extract_value(inc, "last_observed_at")
                or "",
                "reason_ko": reason_ko,
            }
        )

    cards: list[dict[str, Any]] = []
    for spec in _NON_GEO_DOMAIN_CARD_SPECS:
        items = grouped[spec["key"]]
        cards.append(
            {
                "key": spec["key"],
                "icon": spec["icon"],
                "label": spec["label"],
                "description": spec["description"],
                "count": len(items),
                "highest_severity": highest[spec["key"]].upper(),
                "items": items[:per_domain_limit],
            }
        )
    return cards


_WINDOW_CONFIG: dict[str, tuple[int, int, str]] = {
    "1h": (1, 1, "최근 1시간"),
    "6h": (6, 1, "최근 6시간"),
    "12h": (12, 1, "최근 12시간"),
    "24h": (24, 1, "최근 24시간"),
    "3d": (72, 3, "최근 3일"),
    "72h": (72, 3, "최근 3일"),
    "7d": (168, 7, "최근 7일"),
}
# Dashboard-only default (T20 Step 1). The JSON API keeps its own defaults so k6 / client contracts do not move.
DASHBOARD_DEFAULT_WINDOW: str = "24h"
_SCOPE_LABELS: dict[str, str] = {
    "korea_impact": "한반도",
    "korea": "한반도",
    "global": "글로벌",
    "all": "전체",
}


def _group_domain_key(item: Mapping[str, Any]) -> str:
    return classify_risk_domain(
        _extract_value(item, "incident_type"),
        _extract_value(item, "representative_title"),
        _extract_value(item, "summary"),
        ai_risk_domain=_extract_value(item, "risk_domain"),
    )["key"]


def build_feed_groups(items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Fold one feed page into cards (display only; the DB and the JSON API are untouched, T20 Step 3)."""
    groups = group_incident_items(items, domain_of=_group_domain_key)
    for group in groups:
        group["domain_key"] = _group_domain_key(group["rep"])
    return groups


@web_router.get("/ui/incident-feed")
def render_incident_feed_fragment(
    request: Request,
    severity: str | None = Query(None),
    verification: str | None = Query(None),
    region: str | None = Query(None),
    domain: str | None = Query(None),
    window_hours: int | None = Query(None, ge=1, le=720),
    exclude_info: bool = Query(False),
    exclude_low: bool = Query(False),
    scope: Literal["all", "korea_impact", "korea", "global"] | None = Query(None),
    sort: Literal["observed", "event_priority"] = Query("event_priority"),
    cursor: str | None = Query(None),
    limit: int = Query(30, ge=1, le=100),
    session: Session = Depends(get_readonly_db_session),
) -> JSONResponse:
    """Server-rendered feed cards for "더 보기" and the filter bar (one markup, grouped per page; T20 Step 3)."""
    from war_alarm.api.v1.incidents import _parse_enum_list
    from war_alarm.api.errors import BadRequestError
    from war_alarm.domain.enums import SeverityLevel, VerificationStatus

    try:
        items, next_cursor, has_more = list_incidents_paginated(
            session,
            severity=_parse_enum_list(severity, SeverityLevel, "severity"),
            verification=_parse_enum_list(verification, VerificationStatus, "verification"),
            region=region,
            domain=domain,
            window_hours=window_hours,
            exclude_info=exclude_info,
            exclude_low=exclude_low,
            scope=scope,
            sort=sort,
            cursor=cursor,
            limit=limit,
        )
    except ValueError as exc:
        raise BadRequestError(str(exc), code="INVALID_CURSOR") from exc
    groups = build_feed_groups(items)
    html = templates.get_template("_feed_cards.html").module.feed_groups(groups)
    return JSONResponse(
        {
            "html": str(html),
            "incident_count": len(items),
            "card_count": len(groups),
            "next_cursor": next_cursor,
            "has_more": has_more,
        }
    )


def build_related_incident_reports(session: Session, incident_id: int) -> list[dict[str, Any]]:
    """Other reports of the same story as `incident_id`, using the feed's grouping rule (T20 Step 3)."""
    items = list_group_candidate_items(session, incident_id)
    target = next((i for i in items if i["id"] == incident_id), None)
    if target is None:
        return []
    related = [
        item
        for item in items
        if item["id"] != incident_id
        and same_incident_group(target, item, domain_of=_group_domain_key)
    ]
    # Transitive members (single linkage, as in the feed): extend once through the direct neighbours.
    seen = {incident_id, *(r["id"] for r in related)}
    for neighbour in list(related):
        for item in items:
            if item["id"] not in seen and same_incident_group(neighbour, item, domain_of=_group_domain_key):
                related.append(item)
                seen.add(item["id"])
    return related


_SEVERITY_KO: dict[str, str] = {
    "critical": "심각",
    "high": "경계",
    "caution": "주의",
    "low": "경미",
    "info": "참고",
}


def build_dashboard_kpis(
    risk_sample: Sequence[Any],
    system_status: Mapping[str, Any],
    *,
    sample_saturated: bool,
    gps: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The four numbers of the top summary strip (T20 Step 4): highest severity, CRITICAL/HIGH count, GPS index, last collection.

    Counts come from the severity-sorted risk sample, so CRITICAL/HIGH are complete unless the sample is saturated by
    them (then the UI shows "N+").
    """
    crit = high = 0
    highest = "none"
    for inc in risk_sample:
        sev = _enum_lower(_extract_value(inc, "severity"), "info")
        if sev == "critical":
            crit += 1
        elif sev == "high":
            high += 1
        if _SEVERITY_RANK.get(sev, 0) > _SEVERITY_RANK[highest]:
            highest = sev
    collectors = system_status.get("collectors") if isinstance(system_status, Mapping) else None
    last_collected = collectors.get("last_collected_at") if isinstance(collectors, Mapping) else None
    return {
        "highest_key": highest,
        "highest_label": _SEVERITY_KO.get(highest, "없음"),
        "alert_count": crit + high,
        "critical_count": crit,
        "high_count": high,
        "count_is_lower_bound": bool(sample_saturated),
        "gps": dict(gps) if gps else None,
        "last_collected_at": last_collected,
    }


def build_domain_weekly_trend(session: Session, *, days: int = 7) -> dict[str, Any]:
    """Alert-grade incidents per risk domain per day for the last `days` days (title/type based; no AI overlay).

    One light column-only query (T20 Step 5 analysis tab); days are KST calendar days, oldest first.
    """
    from sqlalchemy import select as _select

    from war_alarm.domain.enums import SeverityLevel as _Sev

    now = utc_now_local()
    since = now - timedelta(days=days)
    rows = session.execute(
        _select(
            Incident.incident_type,
            Incident.representative_title,
            Incident.summary,
            Incident.event_time,
            Incident.last_observed_at,
        )
        .where(
            Incident.severity.in_([_Sev.CRITICAL, _Sev.HIGH, _Sev.CAUTION]),
            Incident.last_observed_at >= since,
        )
        .limit(3000)
    ).all()
    kst = timezone(timedelta(hours=9))
    today = now.astimezone(kst).date()
    day_list = [today - timedelta(days=i) for i in range(days - 1, -1, -1)]
    counts: dict[str, list[int]] = {e["key"]: [0] * days for e in RISK_DOMAIN_CATALOG}
    for inc_type, title, summary, event_time, last_obs in rows:
        when = (event_time or last_obs)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        day = when.astimezone(kst).date()
        if day not in day_list:
            continue
        key = classify_risk_domain(inc_type, title, summary)["key"]
        counts[key][day_list.index(day)] += 1
    series = [
        {
            "key": e["key"],
            "label": e["label"],
            "counts": counts[e["key"]],
            "total": sum(counts[e["key"]]),
            "max": max(counts[e["key"]] or [0]),
        }
        for e in RISK_DOMAIN_CATALOG
    ]
    series = [s for s in series if s["total"] > 0]
    series.sort(key=lambda s: s["total"], reverse=True)
    return {"days": [d.strftime("%m/%d") for d in day_list], "series": series}


@web_router.get("/", response_class=HTMLResponse)
def render_dashboard(
    request: Request,
    window: Literal["1h", "6h", "12h", "24h", "3d", "72h", "7d"] = Query(DASHBOARD_DEFAULT_WINDOW),
    scope: Literal["korea_impact", "global", "korea", "all"] = Query("korea_impact"),
    include_info: bool = Query(False),
    include_low: bool = Query(False),
    session: Session = Depends(get_readonly_db_session),
) -> HTMLResponse:
    """Render the user-facing Situation Room live operations dashboard."""
    window_hours, map_days, window_label = _WINDOW_CONFIG[window]
    scope_label = _SCOPE_LABELS[scope]
    system_status = get_system_status_telemetry(session)
    feed_filters: dict[str, Any] = {
        "window_hours": window_hours,
        "exclude_info": (not include_info),
        "exclude_low": (not include_low),
        "scope": scope,
        "sort": "event_priority",
    }
    # The feed shows one short page (more via the cursor-based "더 보기"); the risk board / hybrid cards keep
    # summarising the larger sample so the default tab stays about three screens tall (T19 Step 7).
    incidents, next_cursor, has_more = list_incidents_paginated(
        session, limit=DASHBOARD_FEED_PAGE_SIZE, **feed_filters
    )
    risk_sample, _, risk_sample_has_more = list_incidents_paginated(
        session, limit=DASHBOARD_RISK_BOARD_SAMPLE_LIMIT, **feed_filters
    )
    baseline_stats = get_risk_baseline_telemetry(
        session,
        window_hours=window_hours,
        scope=scope,
    )
    risk_board = build_risk_board_summary(
        risk_sample,
        sample_limit=DASHBOARD_RISK_BOARD_SAMPLE_LIMIT,
        baseline_stats=baseline_stats,
    )
    non_geo_domain_cards = build_non_geo_domain_cards(risk_sample)
    gps_summary = compute_gps_jamming_index(session, scope=scope)
    domain_trend = build_domain_weekly_trend(session)
    corrected_incident_ids = list_corrected_incident_ids(session, window_hours=max(window_hours, map_days * 24))
    dashboard_filters = {
        "window": window,
        "window_hours": window_hours,
        "window_label": window_label,
        "map_days": map_days,
        "scope": scope,
        "scope_label": scope_label,
        "include_info": bool(include_info),
        "include_low": bool(include_low),
    }

    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "system_status": system_status,
            "incidents": incidents,
            "feed_groups": build_feed_groups(incidents),
            "gps_summary": gps_summary,
            "domain_trend": domain_trend,
            "kpis": build_dashboard_kpis(
                risk_sample,
                system_status,
                gps=gps_kpi(gps_summary),
                sample_saturated=bool(
                    risk_sample_has_more
                    and _enum_lower(_extract_value(risk_sample[-1], "severity")) in ("critical", "high")
                ),
            ),
            "incidents_next_cursor": next_cursor,
            "incidents_has_more": has_more,
            "risk_board": risk_board,
            "non_geo_domain_cards": non_geo_domain_cards,
            "dashboard_filters": dashboard_filters,
            "risk_domain_rules": RISK_DOMAIN_RULES,
            "corrected_incident_ids": corrected_incident_ids,
            "map_tile": _map_tile_context(request),
        },
    )


@web_router.get("/about", response_class=HTMLResponse)
def render_about(
    request: Request,
    session: Session = Depends(get_readonly_db_session),
) -> HTMLResponse:
    """Public, read-only service intro page (T20 Step 6): no auth, no DB writes, no external requests."""
    settings = getattr(request.app.state, "settings", None) or get_settings()
    cards = about_data.build_about_cards(
        session,
        snapshot_interval_sec=int(settings.telemetry_snapshot_interval_sec),
        benchmark_path=about_data.BENCHMARK_PATH,
    )
    return templates.TemplateResponse(
        request=request,
        name="about.html",
        context={
            "cards": cards,
            "tension_doc": about_data.build_tension_doc(),
            "system_status": get_system_status_telemetry(session),
        },
    )


@web_router.get("/admin", response_class=HTMLResponse)
def render_admin_dashboard(
    request: Request,
    _operator: str = Depends(require_admin),  # first: authenticate before opening a DB session
    session: Session = Depends(get_readonly_db_session),
) -> HTMLResponse:
    """Render the operator-only Admin Console (sources freshness, outbox queue, AI telemetry, alert prefs)."""
    settings = getattr(request.app.state, "settings", None) or get_settings()
    system_status = get_system_status_telemetry(session)
    sources = list_sources_with_freshness(session, is_enabled=True)
    alert_summary = get_alert_outbox_summary(session)
    incident_overview = get_incident_overview_counts(session)
    sample_incidents, _, _ = list_incidents_paginated(
        session, limit=DASHBOARD_RISK_BOARD_SAMPLE_LIMIT
    )
    llm_status = {
        "enabled": bool(settings.llm_enabled),
        "model": settings.gemini_model,
        "prompt_version": CLASSIFIER_PROMPT_VERSION,
        "ai_evaluated_count": sum(
            1 for inc in sample_incidents if isinstance(inc.get("ai_classification"), dict)
        ),
        "sample_count": len(sample_incidents),
    }
    discord_topics = {
        "default": settings.discord_webhook_url is not None,
        "korea_security": getattr(settings, "discord_korea_security_webhook_url", None) is not None,
        "disaster": getattr(settings, "discord_disaster_webhook_url", None) is not None,
        "hybrid": getattr(settings, "discord_hybrid_webhook_url", None) is not None,
        "global": getattr(settings, "discord_global_webhook_url", None) is not None,
    }
    alert_preferences = {
        **get_notification_preferences(session),
        "discord_configured": any(discord_topics.values()) and ("discord" in settings.alert_channels),
        "discord_topics": discord_topics,
        "active_channels": list(settings.alert_channels),
        "channel_preferences": get_all_notification_preferences(session),
    }

    data_status = build_data_status(
        session,
        sources=sources,
        failure_log=getattr(request.app.state, "map_api_failures", None),
    )

    # T28B Steps 5-7: operator-only observability (Redis; every read is fail-open)
    ops_client = resolve_ops_redis_client(settings, getattr(request.app.state, "redis_client", None))
    ingest_view = build_ingest_failure_view(sources, IngestFailureLog(ops_client))
    ai_summary = AiStatusStore(ops_client).summary()
    ai_info = evaluate_ai_state(ai_summary, llm_enabled=bool(settings.llm_enabled))
    non_fresh = sum(
        1 for src in sources if getattr(src.get("health_status"), "value", src.get("health_status")) in ("degraded", "down")
    )
    tab_badges: dict[str, dict[str, str]] = {}
    if data_status["map_failures"]:
        tab_badges["maperr"] = {"text": f"{len(data_status['map_failures'])}건", "level": "warn"}
    if data_status["stale_source_count"]:
        tab_badges["success"] = {"text": f"15분 초과 {data_status['stale_source_count']}곳", "level": "warn"}
    if non_fresh:
        tab_badges["freshness"] = {"text": f"{non_fresh}곳", "level": "warn"}
    if ingest_view["broken_count"]:
        tab_badges["ingest"] = {"text": f"장애 {ingest_view['broken_count']}곳", "level": "crit"}
    if ai_info["state"] in ("degraded", "down"):
        tab_badges["ai"] = {
            "text": f"{ai_info['label']} · 오류 {ai_summary['fail_24h']}건",
            "level": "crit" if ai_info["state"] == "down" else "warn",
        }
    instance_name = os.environ.get("WAR_ALARM_INSTANCE_NAME") or socket.gethostname()

    response = templates.TemplateResponse(
        request=request,
        name="admin.html",
        context={
            "ingest_view": ingest_view,
            "ai_view": {"info": ai_info, "summary": ai_summary},
            "tab_badges": tab_badges,
            "instance_name": instance_name,
            "system_status": system_status,
            "data_status": data_status,
            "sources": sources,
            "alert_summary": alert_summary,
            "incident_overview": incident_overview,
            "llm_status": llm_status,
            "alert_preferences": alert_preferences,
            "risk_domain_catalog": RISK_DOMAIN_CATALOG,
        },
    )
    response.headers["X-War-Alarm-Instance"] = instance_name  # which web instance answered (web01/web02)
    response.headers["Cache-Control"] = "no-store"
    return response


_REPORT_KIND_LABELS: dict[str, str] = {
    "correction": "정정·오발령 보도 (correction)",
    "event": "실제 발생 사건 (event)",
    "reaction": "반응·입장 담화 (reaction)",
    "analysis": "분석·해설 (analysis)",
    "other": "비사건·일반 보도 (other)",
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
    "historical_event": "과거사·추모·사후 재판/수사 보도",
    "non_security_lifestyle": "비안보 인물·생활·체육·관광 보도",
    "individual_accident": "개별 산업재해·단순 사고·행정 점검",
    "mentioned_only": "단순 배경 언급 지명 (발생지 아님)",
    "ai_excluded_historical": "AI 판정 제외 (과거사·사후 후속)",
    "ai_excluded_non_risk": "AI 판정 제외 (비위협 보도)",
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

    domain_meta = classify_risk_domain(
        incident_type,
        title,
        summary,
        ai_risk_domain=detail.get("risk_domain"),
    )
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


_THEATER_LABELS: dict[str, str] = {
    "korea_peninsula": "한반도 전구",
    "global": "국제·글로벌",
    "both": "글로벌·한반도 연계",
}

_LOCATION_ROLE_LABELS: dict[str, str] = {
    "occurred_at": "실제 발생지 (occurred_at)",
    "targeted": "표적·방향 (targeted)",
    "affected": "직접 영향권 (affected)",
    "mentioned": "단순 배경 언급 (mentioned)",
    "none": "위치 없음 (none)",
}

_AI_EXCLUDE_REASON_LABELS: dict[str, str] = {
    "none": "활성 위험 사건",
    "historical_event": "과거사·전사자 유해·회고 보도",
    "human_interest_lifestyle": "비안보 인물·생활·관광 보도",
    "ceremony_memorial": "기념식·추모 행사",
    "sports_entertainment": "스포츠·문화·연예",
    "routine_politics_diplomacy": "일상 정치·의례적 외교",
    "opinion_commentary": "일반 칼럼·사설·평론",
    "digest_roundup": "다주제 헤드라인 요약 모음",
    "out_of_scope_foreign": "한국 무관 해외 내정·시위",
    "individual_accident": "개별 산업재해·단순 사고·행정 점검",
}

_MARKET_RELEVANCE_LABELS: dict[str, str] = {
    "none": "없음",
    "low": "낮음",
    "medium": "보통",
    "high": "높음",
}


def build_incident_ai_meta(detail: Mapping[str, Any]) -> dict[str, Any]:
    """Build explainable AI semantic classification metadata for incident detail UI (T14-3)."""
    ai_cls = detail.get("ai_classification")
    has_ai = isinstance(ai_cls, dict) and bool(ai_cls)
    ai_dict = ai_cls if isinstance(ai_cls, dict) else {}

    theater = str(detail.get("theater") or ai_dict.get("theater") or "").strip().lower() or None
    location_role = (
        str(detail.get("location_role") or ai_dict.get("location_role") or "").strip().lower() or None
    )
    risk_domain = str(detail.get("risk_domain") or ai_dict.get("risk_domain") or "").strip().lower() or None
    domain_meta = classify_risk_domain(
        str(detail.get("incident_type") or ""),
        str(detail.get("representative_title") or ""),
        str(detail.get("summary") or ""),
        ai_risk_domain=risk_domain,
    )

    excl_raw = str(ai_dict.get("exclude_reason") or "none").strip().lower()
    mkt_rel = str(ai_dict.get("market_relevance") or "none").strip().lower()

    return {
        "ai_evaluated": has_ai,
        "provider": ai_dict.get("provider"),
        "model": ai_dict.get("model"),
        "prompt_version": ai_dict.get("prompt_version"),
        "cached": bool(ai_dict.get("cached", False)),
        "is_active_risk": ai_dict.get("is_active_risk"),
        "exclude_reason": excl_raw,
        "exclude_reason_label": _AI_EXCLUDE_REASON_LABELS.get(excl_raw, excl_raw),
        "risk_domain": risk_domain,
        "risk_domain_label": domain_meta["label"],
        "theater": theater,
        "theater_label": _THEATER_LABELS.get(theater, "미분류") if theater else "미분류",
        "location_role": location_role,
        "location_role_label": (
            _LOCATION_ROLE_LABELS.get(location_role, location_role)
            if location_role
            else "미평가"
        ),
        "severity_hint": str(ai_dict.get("severity_hint") or "").upper() or None,
        "market_relevance": mkt_rel,
        "market_relevance_label": _MARKET_RELEVANCE_LABELS.get(mkt_rel, mkt_rel),
        "affected_sectors": list(ai_dict.get("affected_sectors") or []),
        "reason_ko": ai_dict.get("reason_ko"),
    }


@web_router.get("/admin/incidents/{id}", response_class=HTMLResponse)
def render_admin_incident_assessments(
    id: int,
    request: Request,
    _operator: str = Depends(require_admin),  # first: authenticate before opening a DB session
    session: Session = Depends(get_readonly_db_session),
) -> HTMLResponse:
    """Operator-only view of the 3-axis assessment history (moved out of the public detail page)."""
    detail = get_incident_detail_with_provenance(session, id)
    if detail is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Incident #{id} was not found",
        )
    return templates.TemplateResponse(
        request=request,
        name="admin_incident.html",
        context={"system_status": get_system_status_telemetry(session), "incident": detail},
    )


@web_router.get("/incidents/{id}", response_class=HTMLResponse)
def render_incident_detail(
    id: int,
    request: Request,
    session: Session = Depends(get_readonly_db_session),
) -> HTMLResponse:
    """Render the public incident detail with provenance timeline (3-axis history lives under /admin)."""
    detail = get_incident_detail_with_provenance(session, id)
    if detail is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Incident #{id} was not found",
        )

    detail.pop("assessments", None)  # T28B: 3-axis history is operator-only
    inc_row = session.get(Incident, id)
    geo_meta = build_incident_geo_meta(detail, inc_row)
    ai_meta = build_incident_ai_meta(detail)
    system_status = get_system_status_telemetry(session)
    related_reports = build_related_incident_reports(session, id)
    sensor_context = (
        compute_incident_sensor_context(session, inc_row, scope=telemetry_scope_for(str(detail.get("theater") or "")))
        if inc_row is not None
        else None
    )

    return templates.TemplateResponse(
        request=request,
        name="incident_detail.html",
        context={
            "system_status": system_status,
            "related_reports": related_reports,
            "sensor_context": sensor_context,
            "incident": detail,
            "geo_meta": geo_meta,
            "ai_meta": ai_meta,
        },
    )

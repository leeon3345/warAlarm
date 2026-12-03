"""Read-only analysis endpoints (T21)."""

from __future__ import annotations

import logging
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.orm import Session

from war_alarm.analysis.country_risk import compute_live_country_risk
from war_alarm.analysis.maritime_report import build_maritime_analysis
from war_alarm.analysis.tension_index import METHOD_VERSION
from war_alarm.analysis.tension_inputs import compute_live_tension, iter_tension_history
from war_alarm.api.cache import read_map_cache_json, write_map_cache_json
from war_alarm.api.deps import get_readonly_db_session
from war_alarm.api.schemas.analysis import (
    CountryRiskResponse,
    MaritimeAnalysisResponse,
    TensionHistoryResponse,
    TensionResponse,
)
from war_alarm.config import get_settings
from war_alarm.web.sensor_insight import spark_points
from war_alarm.monitoring.telemetry_signals import (
    collect_live_telemetry_signals,
    count_chokepoint_vessels,
    fetch_market_history_30d,
)

logger = logging.getLogger(__name__)
router = APIRouter()

MARITIME_CACHE_TTL_SEC = 300


@router.get(
    "/analysis/maritime",
    response_model=MaritimeAnalysisResponse,
    summary="Maritime trend analysis: change versus usual, with collection coverage (read-only, cached 300s)",
)
def get_maritime_analysis(
    request: Request,
    response: Response,
    window: Literal["7d", "30d"] = Query("7d", description="Lookback window for snapshot-based cards"),
    scope: Literal["korea_impact", "global"] = Query("korea_impact", description="korea_impact (Yellow Sea/coast) or global"),
    session: Session = Depends(get_readonly_db_session),
) -> MaritimeAnalysisResponse:
    """Per-card `series`, `baseline`, `ratio`, `robust_z`, `coverage`, `status` (ok / insufficient / gap)."""
    cfg = getattr(request.app.state, "settings", None) or get_settings()
    client = getattr(request.app.state, "redis_client", None) if cfg.redis_cache_enabled else None
    cache_key = f"analysis:maritime:v1:{scope}:{window}"
    cached_json, outcome = read_map_cache_json(client, cache_key)
    if cached_json is not None:
        try:
            cached = MaritimeAnalysisResponse.model_validate_json(cached_json)
            response.headers["X-Redis-Cache"] = "hit"
            return cached
        except Exception:
            logger.warning("Invalid cached maritime payload for %s; recomputing.", cache_key)
            outcome = "error"

    live = collect_live_telemetry_signals(
        settings=cfg, force_refresh=False, scope=scope, vessel_area="chokepoints"
    )
    vessels = (live.get("korea_telemetry") or {}).get("vessels") or {}
    gfw_daily = list(vessels.get("gfw_daily_series") or [])
    chokepoint_now = count_chokepoint_vessels(vessels.get("live_vessels")) if scope == "global" and vessels.get("live_vessels") else None
    market = fetch_market_history_30d(settings=cfg, window="30d")

    payload = build_maritime_analysis(
        session, scope=scope, window=window, gfw_daily_series=gfw_daily, market_history=market,
        chokepoint_now=chokepoint_now,
    )
    result = MaritimeAnalysisResponse.model_validate(payload)
    if client is not None:
        write_map_cache_json(client, cache_key, result.model_dump_json(by_alias=True), ttl_sec=MARITIME_CACHE_TTL_SEC)
    response.headers["X-Redis-Cache"] = outcome if client is not None else "disabled"
    return result


TENSION_CACHE_TTL_SEC = 60


@router.get(
    "/analysis/tension",
    response_model=TensionResponse,
    summary="한반도 긴장도 지수 v1: unusual-signal cross-check, level 0-4 (read-only, cached 60s; not a probability)",
)
def get_tension_index(
    request: Request,
    response: Response,
    scope: Literal["korea_impact", "global"] = Query("korea_impact", description="korea_impact or global"),
    session: Session = Depends(get_readonly_db_session),
) -> TensionResponse:
    """Level, top-3 reasons, six sub-indicator states with evidence, and the indicators still accumulating a baseline.

    Public and diagnostics-free: no HTTP errors or internal state are included. Indicators without a baseline are
    reported as ``insufficient`` and excluded from the level.
    """
    cfg = getattr(request.app.state, "settings", None) or get_settings()
    client = getattr(request.app.state, "redis_client", None) if cfg.redis_cache_enabled else None
    cache_key = f"analysis:tension:v1:{scope}"
    cached_json, outcome = read_map_cache_json(client, cache_key)
    if cached_json is not None:
        try:
            cached = TensionResponse.model_validate_json(cached_json)
            response.headers["X-Redis-Cache"] = "hit"
            return cached
        except Exception:
            logger.warning("Invalid cached tension payload for %s; recomputing.", cache_key)
            outcome = "error"

    result = TensionResponse.model_validate(compute_live_tension(session, settings=cfg, scope=scope).to_dict())
    if client is not None:
        write_map_cache_json(client, cache_key, result.model_dump_json(), ttl_sec=TENSION_CACHE_TTL_SEC)
    response.headers["X-Redis-Cache"] = outcome if client is not None else "disabled"
    return result


TENSION_HISTORY_CACHE_TTL_SEC = 600
TENSION_HISTORY_NOTE = (
    "저장된 센서 스냅샷·사건으로 1시간 간격 재계산한 단계(지진 플래그는 24시간 피드만 있어 제외). 예측이 아닙니다."
)


@router.get(
    "/analysis/tension/history",
    response_model=TensionHistoryResponse,
    summary="한반도 긴장도 지수 7-day trend: hourly re-computation, not stored (read-only, cached 600s)",
)
def get_tension_history(
    request: Request,
    response: Response,
    scope: Literal["korea_impact", "global"] = Query("korea_impact"),
    hours: int = Query(168, ge=24, le=336, description="Look-back hours (default 7 days)"),
    session: Session = Depends(get_readonly_db_session),
) -> TensionHistoryResponse:
    cfg = getattr(request.app.state, "settings", None) or get_settings()
    client = getattr(request.app.state, "redis_client", None) if cfg.redis_cache_enabled else None
    cache_key = f"analysis:tension:history:v1:{scope}:{hours}"
    cached_json, outcome = read_map_cache_json(client, cache_key)
    if cached_json is not None:
        try:
            cached = TensionHistoryResponse.model_validate_json(cached_json)
            response.headers["X-Redis-Cache"] = "hit"
            return cached
        except Exception:
            logger.warning("Invalid cached tension history for %s; recomputing.", cache_key)
            outcome = "error"

    try:
        market = fetch_market_history_30d(settings=cfg, window="30d")
    except Exception:
        market = {}
    series = iter_tension_history(session, scope=scope, hours=hours, market_history=market)
    levels = [float(r.level) for _, r in series]
    # Fixed 0-4 scale: add a dummy 4.0 so spark_points (which scales to the max) never inflates a calm week, then drop it.
    pts = spark_points([*levels, 4.0]) if len(levels) >= 2 else ""
    pts = " ".join(pts.split(" ")[:-1]) if pts else ""
    result = TensionHistoryResponse(
        scope=scope,
        hours=hours,
        step_hours=1,
        points=[{"t": t.isoformat().replace("+00:00", "Z"), "level": r.level} for t, r in series],
        spark=pts,
        max_level=int(max(levels)) if levels else 0,
        note=TENSION_HISTORY_NOTE,
        method_version=METHOD_VERSION,
    )
    if client is not None:
        write_map_cache_json(client, cache_key, result.model_dump_json(), ttl_sec=TENSION_HISTORY_CACHE_TTL_SEC)
    response.headers["X-Redis-Cache"] = outcome if client is not None else "disabled"
    return result


COUNTRY_RISK_CACHE_TTL_SEC = 60


@router.get(
    "/analysis/country-risk",
    response_model=CountryRiskResponse,
    summary="보도 기반 국가별 위험 순위 (global scope, 상위 10개국, read-only, cached 60s; not a probability)",
)
def get_country_risk(
    request: Request,
    response: Response,
    hours: int = Query(168, ge=1, le=720, description="Selected period in hours (same as the dashboard filter)"),
    session: Session = Depends(get_readonly_db_session),
) -> CountryRiskResponse:
    """Top countries by alert-grade (심각·경계) incident score, with the count of incidents that have no country."""
    cfg = getattr(request.app.state, "settings", None) or get_settings()
    client = getattr(request.app.state, "redis_client", None) if cfg.redis_cache_enabled else None
    cache_key = f"analysis:country-risk:v1:{hours}"
    cached_json, outcome = read_map_cache_json(client, cache_key)
    if cached_json is not None:
        try:
            cached = CountryRiskResponse.model_validate_json(cached_json)
            response.headers["X-Redis-Cache"] = "hit"
            return cached
        except Exception:
            logger.warning("Invalid cached country-risk payload for %s; recomputing.", cache_key)
            outcome = "error"
    result = CountryRiskResponse.model_validate(compute_live_country_risk(session, hours=hours))
    if client is not None:
        write_map_cache_json(client, cache_key, result.model_dump_json(), ttl_sec=COUNTRY_RISK_CACHE_TTL_SEC)
    response.headers["X-Redis-Cache"] = outcome if client is not None else "disabled"
    return result

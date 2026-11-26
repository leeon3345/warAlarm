"""Read-only analysis endpoints (T21)."""

from __future__ import annotations

import logging
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.orm import Session

from war_alarm.analysis.maritime_report import build_maritime_analysis
from war_alarm.api.cache import read_map_cache_json, write_map_cache_json
from war_alarm.api.deps import get_readonly_db_session
from war_alarm.api.schemas.analysis import MaritimeAnalysisResponse
from war_alarm.config import get_settings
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

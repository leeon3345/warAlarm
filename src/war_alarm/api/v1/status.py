"""Health, readiness, and monitoring telemetry endpoints (T07)."""

from __future__ import annotations

import logging
from typing import Literal
from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from war_alarm.api.deps import get_readonly_db_session, optional_admin
from war_alarm.api.errors import DatabaseUnavailableError
from war_alarm.api.schemas.status import (
    HealthProbeResponse,
    LiveTelemetrySignalsResponse,
    ReadyProbeResponse,
    SystemStatusResponse,
    TelemetryTimeseriesResponse,
)
from war_alarm.config import get_settings
from war_alarm.db.repositories import (
    get_system_status_telemetry,
    query_telemetry_timeseries,
    record_telemetry_snapshot_if_due,
)
from war_alarm.db.session import session_scope
from war_alarm.domain.keys import utc_now
from war_alarm.monitoring.telemetry_signals import (
    collect_live_telemetry_signals,
    fetch_market_history_30d,
)
from war_alarm.notifier.base import sanitize_error_message

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get(
    "/healthz",
    response_model=HealthProbeResponse,
    summary="Liveness probe",
    description="Ultra-lightweight process liveness probe. Returns 200 without touching the database.",
)
@router.get(
    "/health/live",
    response_model=HealthProbeResponse,
    summary="Liveness probe alias",
    description="Alias for /healthz. Returns 200 without touching the database.",
    include_in_schema=True,
)
def get_liveness() -> HealthProbeResponse:
    """Return process alive status."""
    return HealthProbeResponse(status="alive", timestamp=utc_now().isoformat())


@router.get(
    "/readyz",
    response_model=ReadyProbeResponse,
    summary="Readiness probe",
    description="Database connectivity readiness probe. Returns 200 on success or 503 on database failure.",
)
@router.get(
    "/health/ready",
    response_model=ReadyProbeResponse,
    summary="Readiness probe alias",
    description="Alias for /readyz. Returns 200 on success or 503 on database failure.",
    include_in_schema=True,
)
def get_readiness(session: Session = Depends(get_readonly_db_session)) -> ReadyProbeResponse:
    """Check database connectivity."""
    try:
        session.execute(text("SELECT 1"))
        return ReadyProbeResponse(
            status="ready",
            database="connected",
            timestamp=utc_now().isoformat(),
        )
    except Exception as exc:
        sanitized = sanitize_error_message(str(exc))
        logger.error("Readiness check failed: %s", sanitized)
        raise DatabaseUnavailableError(
            detail="Database connectivity probe failed. System is not ready for traffic."
        ) from None


@router.get(
    "/status",
    response_model=SystemStatusResponse,
    summary="Comprehensive system monitoring telemetry",
    description="Evaluates database latency, source freshness SLA, and alert outbox queue health (3-tier).",
)
def get_status(
    response: Response,
    session: Session = Depends(get_readonly_db_session),
) -> SystemStatusResponse:
    """Return comprehensive system health and SLA metrics."""
    data = get_system_status_telemetry(session)
    if data["status"] == "unhealthy":
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    else:
        response.status_code = status.HTTP_200_OK

    return SystemStatusResponse(**data)


@router.get(
    "/status/signals",
    response_model=LiveTelemetrySignalsResponse,
    summary="Retrieve free live quantitative OSINT signals (oil, FX, KOSPI, ADS-B, seismic, space weather)",
)
def get_live_telemetry_signals(
    request: Request,
    refresh: bool = Query(False, description="Bypass 180s in-memory TTL cache"),
    scope: Literal["korea_impact", "global", "korea", "all"] = Query(
        "korea_impact",
        description="Scope used for seismic alert threshold (korea_impact vs global)",
    ),
    vessel_area: Literal["chokepoints", "world"] = Query(
        "chokepoints",
        description="Global vessel coverage area when scope=global (chokepoints vs world)",
    ),
    is_operator: bool = Depends(optional_admin),
) -> LiveTelemetrySignalsResponse:
    """Return cached or freshly fetched quantitative market/sensor early-warning signals.

    ``refresh=true`` bypasses the cache and calls external APIs synchronously, so it is honoured
    only for authenticated operators; anonymous callers silently receive the cached payload.
    """
    cfg = getattr(request.app.state, "settings", None) or get_settings()
    payload = collect_live_telemetry_signals(
        settings=cfg,
        force_refresh=bool(refresh and is_operator),
        scope=scope,
        vessel_area=vessel_area,
    )
    if getattr(cfg, "telemetry_snapshot_enabled", True) and getattr(cfg, "environment", "development") != "testing":
        sf = getattr(request.app.state, "session_factory", None)
        if sf is not None:
            try:
                with session_scope(sf) as snap_session:
                    record_telemetry_snapshot_if_due(
                        snap_session,
                        scope=scope,
                        payload=payload,
                        min_interval_sec=int(getattr(cfg, "telemetry_snapshot_interval_sec", 600) or 600),
                    )
            except Exception as exc:
                logger.debug("Telemetry snapshot write skipped (fail-open): %s", sanitize_error_message(str(exc)))
    return LiveTelemetrySignalsResponse(**payload)


@router.get(
    "/status/signals/history",
    response_model=TelemetryTimeseriesResponse,
    summary="Retrieve processed 24h/48h/7d/30d telemetry time-series and baseline anomaly summaries",
)
def get_telemetry_signals_history(
    request: Request,
    scope: Literal["korea_impact", "global", "korea", "all"] = Query(
        "korea_impact",
        description="Scope for time-series lookup (korea_impact vs global)",
    ),
    window: Literal["24h", "48h", "7d", "30d"] = Query(
        "24h",
        description="Lookback time window (24h, 48h, 7d, 30d)",
    ),
    vessel_area: Literal["chokepoints", "world"] = Query(
        "chokepoints",
        description="Global vessel coverage area when scope=global (chokepoints vs world)",
    ),
    session: Session = Depends(get_readonly_db_session),
) -> TelemetryTimeseriesResponse:
    """Return bucketed telemetry trends, GFW 30-day history, market curves, and anomaly summaries."""
    cfg = getattr(request.app.state, "settings", None) or get_settings()
    live_payload = collect_live_telemetry_signals(
        settings=cfg,
        force_refresh=False,
        scope=scope,
        vessel_area=vessel_area,
    )
    if getattr(cfg, "telemetry_snapshot_enabled", True) and getattr(cfg, "environment", "development") != "testing":
        sf = getattr(request.app.state, "session_factory", None)
        if sf is not None:
            try:
                with session_scope(sf) as snap_session:
                    record_telemetry_snapshot_if_due(
                        snap_session,
                        scope=scope,
                        payload=live_payload,
                        min_interval_sec=int(getattr(cfg, "telemetry_snapshot_interval_sec", 600) or 600),
                    )
            except Exception as exc:
                logger.debug("Telemetry snapshot write skipped (fail-open): %s", sanitize_error_message(str(exc)))
    kt = live_payload.get("korea_telemetry") or {}
    vessels = kt.get("vessels") or {}
    gfw_daily = list(vessels.get("gfw_daily_series") or [])
    market_hist = fetch_market_history_30d(settings=cfg, window=window)
    if not market_hist and window in ("24h", "48h"):
        market_hist = fetch_market_history_30d(settings=cfg, window="30d")
    result = query_telemetry_timeseries(
        session,
        scope=scope,
        window=window,
        gfw_daily_series=gfw_daily,
        market_history_30d=market_hist,
    )
    return TelemetryTimeseriesResponse(**result)

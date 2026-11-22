"""Health, readiness, and monitoring telemetry endpoints (T07)."""

from __future__ import annotations

import logging
from typing import Literal
from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from war_alarm.api.deps import get_readonly_db_session
from war_alarm.api.errors import DatabaseUnavailableError
from war_alarm.api.schemas.status import (
    HealthProbeResponse,
    LiveTelemetrySignalsResponse,
    ReadyProbeResponse,
    SystemStatusResponse,
)
from war_alarm.config import get_settings
from war_alarm.db.repositories import get_system_status_telemetry
from war_alarm.domain.keys import utc_now
from war_alarm.monitoring.telemetry_signals import collect_live_telemetry_signals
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
) -> LiveTelemetrySignalsResponse:
    """Return cached or freshly fetched quantitative market/sensor early-warning signals."""
    cfg = getattr(request.app.state, "settings", None) or get_settings()
    payload = collect_live_telemetry_signals(
        settings=cfg,
        force_refresh=refresh,
        scope=scope,
        vessel_area=vessel_area,
    )
    return LiveTelemetrySignalsResponse(**payload)

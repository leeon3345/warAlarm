"""Upstream OSINT sources health and freshness telemetry endpoints (T07)."""

from __future__ import annotations

import logging
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from war_alarm.api.deps import get_readonly_db_session
from war_alarm.api.schemas.sources import SourceListResponse
from war_alarm.db.repositories import list_sources_with_freshness
from war_alarm.domain.enums import SourceHealthStatus

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get(
    "",
    response_model=SourceListResponse,
    summary="List all registered sources with staleness, failure counts, and health",
)
def list_sources(
    is_enabled: bool | None = Query(None, description="Filter by active/disabled status"),
    health_status: SourceHealthStatus | None = Query(None, description="Filter by health status (healthy,degraded,down,disabled)"),
    is_official: bool | None = Query(None, description="Filter by official feed flag"),
    session: Session = Depends(get_readonly_db_session),
) -> SourceListResponse:
    """Return upstream sources telemetry and freshness status."""
    items = list_sources_with_freshness(
        session,
        is_enabled=is_enabled,
        health_status=health_status,
        is_official=is_official,
    )
    return SourceListResponse(sources=items)  # type: ignore[arg-type]

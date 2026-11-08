"""Korean Peninsula Situation Room Crisis Map API routes and schemas (T13).

Provides `GET /api/v1/map/incidents` returning 7-day geo-spatial crisis intelligence
for interactive Leaflet dark-map visualization without external paid map API keys.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from war_alarm.api.deps import get_readonly_db_session
from war_alarm.api.errors import BadRequestError
from war_alarm.domain.enums import SeverityLevel
from war_alarm.domain.keys import utc_now
from war_alarm.repositories import (
    DEFAULT_MAP_RETENTION_DAYS,
    DEFAULT_MAP_SEVERITIES,
    IncidentRepository,
)


class GeoIncidentArticleItem(BaseModel):
    """Article metadata within a crisis incident cluster for multi-source attribution (B-2)."""

    model_config = ConfigDict(frozen=True)

    source_id: str
    source_name: str
    title: str
    url: str | None = None
    published_at: str | None = None
    severity: str | None = None
    report_kind: str = "event"


class GeoIncidentFeature(BaseModel):
    """Geo-spatial crisis incident feature for map marker and popup rendering (T13, B'-3, B''-4)."""

    model_config = ConfigDict(frozen=True)

    incident_id: int
    title: str
    severity: str
    severity_label: str
    verification_status: str
    verification_label: str
    region: str
    latitude: float
    longitude: float
    precision: str = "representative"
    needs_review: bool = False
    coord_source: str = "official_gazetteer"
    summary: str = ""
    first_observed_at: str
    last_observed_at: str
    article_count: int = Field(ge=0, default=0)
    source_count: int = Field(ge=0, default=1)
    article_url: str | None = None
    report_kind: str = "event"
    articles: list[GeoIncidentArticleItem] = Field(default_factory=list)


class UnlocatedEventFeature(BaseModel):
    """Security event cluster whose specific geographic location is unknown ('location_unknown', B'-6)."""

    model_config = ConfigDict(frozen=True)

    incident_id: int
    title: str
    incident_type: str = "general_alert"
    severity: str
    severity_label: str
    verification_status: str
    verification_label: str
    region: str = "위치 미상"
    map_exclusion_reason: str = "location_unknown"
    summary: str = ""
    first_observed_at: str
    last_observed_at: str
    article_count: int = Field(ge=0, default=0)
    source_count: int = Field(ge=0, default=1)
    article_url: str | None = None
    report_kind: str = "event"
    articles: list[GeoIncidentArticleItem] = Field(default_factory=list)


class MapIncidentsResponse(BaseModel):
    """Envelope response for `GET /api/v1/map/incidents` (T13, B'-6)."""

    model_config = ConfigDict(frozen=True)

    status: str = "success"
    count: int = Field(ge=0)
    retention_days: int = DEFAULT_MAP_RETENTION_DAYS
    incidents: list[GeoIncidentFeature] = Field(default_factory=list)
    unlocated_events: list[UnlocatedEventFeature] = Field(default_factory=list)


def _parse_map_severities(raw_severity: str | None) -> list[SeverityLevel]:
    """Parse optional comma-separated severity query parameter; defaults to CRITICAL, HIGH, CAUTION."""
    if not raw_severity or not raw_severity.strip():
        return list(DEFAULT_MAP_SEVERITIES)
    results: list[SeverityLevel] = []
    for token in raw_severity.split(","):
        clean = token.strip().lower()
        if not clean:
            continue
        try:
            results.append(SeverityLevel(clean))
        except ValueError as exc:
            valid = [s.value for s in SeverityLevel]
            raise BadRequestError(
                f"Invalid severity value {token!r}. Allowed values: {valid}",
                code="INVALID_ENUM_VALUE",
            ) from exc
    return results or list(DEFAULT_MAP_SEVERITIES)


def _query_map_incidents_payload(
    session: Session,
    *,
    days: int = DEFAULT_MAP_RETENTION_DAYS,
    severity: str | None = None,
    include_resolved: bool = False,
) -> MapIncidentsResponse:
    """Execute 7-day map incident query and construct `MapIncidentsResponse`."""
    now_utc = utc_now()
    since_utc = now_utc - timedelta(days=days)
    severities = _parse_map_severities(severity)

    repo = IncidentRepository(session)
    records, unlocated_records = repo.list_active_map_incidents_and_unlocated(
        since_utc=since_utc,
        severities=severities,
        include_resolved=include_resolved,
        now=now_utc,
    )
    features = [GeoIncidentFeature(**rec) for rec in records]
    unlocated = [UnlocatedEventFeature(**rec) for rec in unlocated_records]
    return MapIncidentsResponse(
        status="success",
        count=len(features),
        retention_days=days,
        incidents=features,
        unlocated_events=unlocated,
    )


# Sub-router mounted under `/api/v1/map` in `war_alarm.api.v1.router`
map_router = APIRouter()


@map_router.get(
    "/incidents",
    response_model=MapIncidentsResponse,
    summary="List active 7-day Korean Peninsula crisis incidents with WGS84 coordinates",
)
def get_map_incidents(
    days: int = Query(
        DEFAULT_MAP_RETENTION_DAYS,
        ge=1,
        le=30,
        description="Retention window in days (default: 7)",
    ),
    severity: str | None = Query(
        None,
        description="Comma-separated severity filter (defaults to critical,high,caution)",
    ),
    include_resolved: bool = Query(
        False,
        description="Include resolved incidents when true",
    ),
    session: Session = Depends(get_readonly_db_session),
) -> MapIncidentsResponse:
    """Return active alert-grade crisis incidents within the 7-day retention window for map markers."""
    return _query_map_incidents_payload(
        session,
        days=days,
        severity=severity,
        include_resolved=include_resolved,
    )


# Standalone router with full `/api/v1/map/incidents` path for direct router mounting in tests
router = APIRouter()
router.include_router(map_router, prefix="/api/v1/map", tags=["map"])

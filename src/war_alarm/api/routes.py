"""Korean Peninsula Situation Room Crisis Map API routes and schemas (T13).

Provides `GET /api/v1/map/incidents` returning 7-day geo-spatial crisis intelligence
for interactive Leaflet dark-map visualization without external paid map API keys.
"""

from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any, Literal

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from war_alarm.api.cache import (
    build_map_incidents_cache_key,
    read_map_cache_json,
    write_map_cache_json,
)
from war_alarm.api.deps import readonly_session_context
from war_alarm.api.errors import BadRequestError
from war_alarm.domain.enums import SeverityLevel
from war_alarm.domain.keys import utc_now
from war_alarm.notifier.base import sanitize_error_message
from war_alarm.repositories import (
    DEFAULT_MAP_RETENTION_DAYS,
    DEFAULT_MAP_SEVERITIES,
    IncidentRepository,
)

logger = logging.getLogger(__name__)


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
    incident_type: str = "general_alert"
    risk_domain: str | None = None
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
    risk_domain: str | None = None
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
    hours: int | None = None,
    severity: str | None = None,
    include_resolved: bool = False,
    scope: str | None = None,
) -> MapIncidentsResponse:
    """Execute map incident query within `hours` (if specified) or `days` and construct `MapIncidentsResponse`."""
    now_utc = utc_now()
    since_utc = now_utc - (timedelta(hours=hours) if hours is not None else timedelta(days=days))
    severities = _parse_map_severities(severity)

    repo = IncidentRepository(session)
    records, unlocated_records = repo.list_active_map_incidents_and_unlocated(
        since_utc=since_utc,
        severities=severities,
        include_resolved=include_resolved,
        now=now_utc,
        scope=scope,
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
    summary="List active 7-day crisis incidents with WGS84 coordinates",
)
def get_map_incidents(
    request: Request,
    response: Response,
    days: int = Query(
        DEFAULT_MAP_RETENTION_DAYS,
        ge=1,
        le=30,
        description="Retention window in days (default: 7)",
    ),
    hours: int | None = Query(
        None,
        ge=1,
        le=720,
        description="Optional exact lookback window in hours (overrides days when provided)",
    ),
    severity: str | None = Query(
        None,
        description="Comma-separated severity filter (defaults to critical,high,caution)",
    ),
    include_resolved: bool = Query(
        False,
        description="Include resolved incidents when true",
    ),
    scope: Literal["all", "korea_impact", "korea", "global"] | None = Query(
        None,
        description="Optional theater scope filter (all, korea_impact, korea, global)",
    ),
) -> MapIncidentsResponse:
    """Return active alert-grade crisis incidents within the retention window for map markers."""
    # Validate severity query parameter before cache lookup or DB session checkout.
    severities = _parse_map_severities(severity)

    app_state = request.app.state
    settings = getattr(app_state, "settings", None)
    redis_client = getattr(app_state, "redis_client", None)
    metrics = getattr(app_state, "metrics", None)

    use_cache = settings.redis_cache_enabled if settings is not None else (redis_client is not None)
    cache_key: str | None = None
    redis_cache_status = "disabled"

    if use_cache:
        cache_key = build_map_incidents_cache_key(
            days=days,
            hours=hours,
            severities=severities,
            include_resolved=include_resolved,
            scope=scope,
        )
        cached_json, outcome = read_map_cache_json(redis_client, cache_key)
        if cached_json is not None:
            try:
                cached_payload = MapIncidentsResponse.model_validate_json(cached_json)
            except Exception as exc:
                logger.warning(
                    "Invalid cached payload for key %s (%s); falling back to PostgreSQL.",
                    cache_key,
                    sanitize_error_message(str(exc)),
                )
                redis_cache_status = "error"
                if metrics is not None:
                    metrics.record_map_cache_outcome("error")
            else:
                if metrics is not None:
                    metrics.record_map_cache_outcome("hit")
                response.headers["X-Redis-Cache"] = "hit"
                return cached_payload
        else:
            redis_cache_status = outcome
            if metrics is not None:
                metrics.record_map_cache_outcome(outcome)

    with readonly_session_context(request) as session:
        payload = _query_map_incidents_payload(
            session,
            days=days,
            hours=hours,
            severity=severity,
            include_resolved=include_resolved,
            scope=scope,
        )

    if use_cache and cache_key is not None and redis_client is not None:
        ttl_sec = settings.map_cache_ttl_sec if settings is not None else 30
        write_map_cache_json(
            redis_client,
            cache_key,
            payload.model_dump_json(),
            ttl_sec=ttl_sec,
        )

    response.headers["X-Redis-Cache"] = redis_cache_status
    return payload


# Standalone router with full `/api/v1/map/incidents` path for direct router mounting in tests
router = APIRouter()
router.include_router(map_router, prefix="/api/v1/map", tags=["map"])

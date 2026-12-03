"""Incident listing and explainable detail endpoints (T07)."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, Query
from sqlalchemy.orm import Session

from war_alarm.api.deps import get_readonly_db_session, require_admin
from war_alarm.api.errors import BadRequestError, NotFoundError
from war_alarm.api.schemas.incidents import (
    AdminIncidentAssessmentsResponse,
    IncidentDetailResponse,
    IncidentListResponse,
)
from war_alarm.db.repositories import (
    get_incident_detail_with_provenance,
    list_incidents_paginated,
)
from war_alarm.domain.enums import (
    AssessmentAction,
    IncidentStatus,
    SeverityLevel,
    VerificationStatus,
)

logger = logging.getLogger(__name__)

router = APIRouter()


def _parse_iso_datetime(value: str | None, param_name: str) -> datetime | None:
    if not value or not value.strip():
        return None
    raw = value.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception as exc:
        raise BadRequestError(
            f"Invalid ISO datetime format for parameter {param_name!r}: {value!r}",
            code="INVALID_DATETIME",
        ) from exc


def _parse_enum_list[E](raw: str | None, enum_cls: type[E], param_name: str) -> list[E] | None:
    if not raw or not raw.strip():
        return None
    results = []
    tokens = [t.strip() for t in raw.split(",") if t.strip()]
    for token in tokens:
        try:
            results.append(enum_cls(token))  # type: ignore[call-arg]
        except ValueError as exc:
            valid_vals = [e.value for e in enum_cls]  # type: ignore[attr-defined]
            raise BadRequestError(
                f"Invalid value {token!r} for parameter {param_name!r}. Allowed values: {valid_vals}",
                code="INVALID_ENUM_VALUE",
            ) from exc
    return results


@router.get(
    "",
    response_model=IncidentListResponse,
    summary="List crisis incidents with multi-axis filtering and keyset cursor pagination",
)
def list_incidents(
    severity: str | None = Query(None, description="Comma-separated severity levels (info,caution,high,critical)"),
    verification: str | None = Query(None, description="Comma-separated verification statuses"),
    action: str | None = Query(None, description="Comma-separated assessment actions"),
    region: str | None = Query(None, description="Geographic region name"),
    domain: str | None = Query(
        None,
        description="Risk domain filter (e.g. war_military, cyber_hacking, disaster_safety, financial_sanctions, disease_health, civil_defense, diplomatic_general)",
    ),
    status: str | None = Query(None, description="Comma-separated incident statuses (active,updated,resolved,superseded)"),
    since: str | None = Query(None, description="Earliest observed timestamp (ISO 8601 UTC)"),
    until: str | None = Query(None, description="Latest observed timestamp (ISO 8601 UTC)"),
    window_hours: int | None = Query(None, ge=1, le=720, description="Lookback window in hours relative to event/observed time"),
    exclude_info: bool = Query(False, description="Exclude INFO severity when true (ignored if explicit severity filter is provided)"),
    exclude_low: bool = Query(False, description="Exclude LOW minor-accident severity when true (ignored if explicit severity filter is provided)"),
    scope: Literal["all", "korea_impact", "korea", "global"] | None = Query(
        None,
        description="Geographic theater scope filter",
    ),
    sort: Literal["observed", "event_priority"] = Query(
        "observed",
        description="Sort order ('observed' or 'event_priority')",
    ),
    cursor: str | None = Query(None, description="Opaque cursor token from previous page"),
    limit: int = Query(20, ge=1, le=100, description="Page size"),
    session: Session = Depends(get_readonly_db_session),
) -> IncidentListResponse:
    """Retrieve filtered incidents ordered by last_observed_at DESC or severity+event_time priority."""
    parsed_severity = _parse_enum_list(severity, SeverityLevel, "severity")
    parsed_verification = _parse_enum_list(verification, VerificationStatus, "verification")
    parsed_action = _parse_enum_list(action, AssessmentAction, "action")
    parsed_status = _parse_enum_list(status, IncidentStatus, "status")
    parsed_since = _parse_iso_datetime(since, "since")
    parsed_until = _parse_iso_datetime(until, "until")

    try:
        items, next_cursor, has_more = list_incidents_paginated(
            session,
            severity=parsed_severity,
            verification=parsed_verification,
            action=parsed_action,
            region=region,
            domain=domain,
            status=parsed_status,
            since=parsed_since,
            until=parsed_until,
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

    return IncidentListResponse(
        items=items,  # type: ignore[arg-type]
        next_cursor=next_cursor,
        has_more=has_more,
    )


@router.get(
    "/{id}",
    response_model=IncidentDetailResponse,
    summary="Retrieve incident detail with provenance records (3-axis assessments are operator-only)",
)
def get_incident(
    id: Annotated[int, Path(ge=1, description="Incident numeric ID")],
    session: Session = Depends(get_readonly_db_session),
) -> IncidentDetailResponse:
    """Return complete incident details including provenance timeline and explainability."""
    detail = get_incident_detail_with_provenance(session, id)
    if detail is None:
        raise NotFoundError(f"Incident with ID {id} was not found.", code="INCIDENT_NOT_FOUND")

    detail.pop("assessments", None)  # T28B: explainability history is operator-only
    return IncidentDetailResponse(**detail)


@router.get(
    "/{id}/assessments",
    response_model=AdminIncidentAssessmentsResponse,
    summary="Operator-only: 3-axis rule-engine assessment history of one incident",
)
def get_incident_assessments(
    id: Annotated[int, Path(ge=1, description="Incident numeric ID")],
    _operator: str = Depends(require_admin),  # first: authenticate before opening a DB session
    session: Session = Depends(get_readonly_db_session),
) -> AdminIncidentAssessmentsResponse:
    detail = get_incident_detail_with_provenance(session, id)
    if detail is None:
        raise NotFoundError(f"Incident with ID {id} was not found.", code="INCIDENT_NOT_FOUND")
    return AdminIncidentAssessmentsResponse(incident_id=id, assessments=detail["assessments"])

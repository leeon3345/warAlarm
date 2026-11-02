"""Web router serving SSR HTML dashboard templates (T07)."""

from __future__ import annotations

from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from war_alarm.api.deps import get_readonly_db_session
from war_alarm.db.repositories import (
    get_alert_outbox_summary,
    get_incident_detail_with_provenance,
    get_system_status_telemetry,
    list_incidents_paginated,
    list_sources_with_freshness,
)

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

web_router = APIRouter(include_in_schema=False)


@web_router.get("/", response_class=HTMLResponse)
def render_dashboard(
    request: Request,
    session: Session = Depends(get_readonly_db_session),
) -> HTMLResponse:
    """Render the Situation Room live operations dashboard."""
    system_status = get_system_status_telemetry(session)
    incidents, _, _ = list_incidents_paginated(session, limit=30)
    sources = list_sources_with_freshness(session)
    alert_summary = get_alert_outbox_summary(session)

    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "system_status": system_status,
            "incidents": incidents,
            "sources": sources,
            "alert_summary": alert_summary,
        },
    )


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

    system_status = get_system_status_telemetry(session)

    return templates.TemplateResponse(
        request=request,
        name="incident_detail.html",
        context={
            "system_status": system_status,
            "incident": detail,
        },
    )

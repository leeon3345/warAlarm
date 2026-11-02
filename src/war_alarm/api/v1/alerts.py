"""Alert outbox queue status and delivery forensics endpoints (T07)."""

from __future__ import annotations

import logging
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from war_alarm.api.deps import get_readonly_db_session
from war_alarm.api.schemas.alerts import (
    AlertDeliveryItemResponse,
    AlertOutboxItemResponse,
    AlertStatusSummaryResponse,
)
from war_alarm.db.repositories import (
    get_alert_outbox_summary,
    list_alert_deliveries_records,
    list_alert_outbox_records,
)
from war_alarm.domain.enums import AlertDeliveryResult, AlertOutboxStatus

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get(
    "/status",
    response_model=AlertStatusSummaryResponse,
    summary="Retrieve alert outbox queue distribution and 24h channel statistics",
)
def get_alert_status(
    session: Session = Depends(get_readonly_db_session),
) -> AlertStatusSummaryResponse:
    """Return alert queue metrics and channel delivery success/failure counts."""
    summary = get_alert_outbox_summary(session)
    return AlertStatusSummaryResponse(**summary)


@router.get(
    "/outbox",
    response_model=list[AlertOutboxItemResponse],
    summary="List alert outbox items with sanitized error messages",
)
def list_outbox_items(
    status: AlertOutboxStatus | None = Query(None, description="Filter by queue status"),
    channel: str | None = Query(None, description="Filter by notification channel"),
    limit: int = Query(50, ge=1, le=100, description="Page limit"),
    offset: int = Query(0, ge=0, description="Page offset"),
    session: Session = Depends(get_readonly_db_session),
) -> list[AlertOutboxItemResponse]:
    """Return alert outbox queue items."""
    items = list_alert_outbox_records(
        session,
        status=status,
        channel=channel,
        limit=limit,
        offset=offset,
    )
    return [AlertOutboxItemResponse(**it) for it in items]


@router.get(
    "/deliveries",
    response_model=list[AlertDeliveryItemResponse],
    summary="List alert delivery attempt history with sanitized forensic errors",
)
def list_deliveries(
    channel: str | None = Query(None, description="Filter by delivery channel"),
    result: AlertDeliveryResult | None = Query(None, description="Filter by delivery result"),
    outbox_id: int | None = Query(None, description="Filter by specific outbox record ID"),
    limit: int = Query(50, ge=1, le=100, description="Page limit"),
    offset: int = Query(0, ge=0, description="Page offset"),
    session: Session = Depends(get_readonly_db_session),
) -> list[AlertDeliveryItemResponse]:
    """Return external notification delivery attempts and telemetry."""
    items = list_alert_deliveries_records(
        session,
        channel=channel,
        result=result,
        outbox_id=outbox_id,
        limit=limit,
        offset=offset,
    )
    return [AlertDeliveryItemResponse(**it) for it in items]

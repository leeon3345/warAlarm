"""Alert outbox queue status and delivery forensics endpoints (T07)."""

from __future__ import annotations

import logging
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from war_alarm.api.deps import (
    get_app_settings,
    get_readonly_db_session,
    get_writable_db_session,
    require_admin,
)
from war_alarm.api.schemas.alerts import (
    AlertDeliveryItemResponse,
    AlertOutboxItemResponse,
    AlertStatusSummaryResponse,
    NotificationChannelPreferenceItem,
    NotificationPreferenceChannel,
    NotificationPreferencesResponse,
    NotificationPreferencesUpdateRequest,
)
from war_alarm.config import Settings
from war_alarm.db.repositories import (
    get_alert_outbox_summary,
    get_all_notification_preferences,
    get_notification_preferences,
    list_alert_deliveries_records,
    list_alert_outbox_records,
    normalize_preference_channel,
    upsert_notification_preferences,
)
from war_alarm.domain.enums import AlertDeliveryResult, AlertOutboxStatus
from war_alarm.notifier.base import sanitize_error_message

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


def _build_discord_status(settings: Settings) -> tuple[bool, dict[str, bool]]:
    topics = {
        "default": settings.discord_webhook_url is not None,
        "korea_security": getattr(settings, "discord_korea_security_webhook_url", None) is not None,
        "disaster": getattr(settings, "discord_disaster_webhook_url", None) is not None,
        "hybrid": getattr(settings, "discord_hybrid_webhook_url", None) is not None,
        "global": getattr(settings, "discord_global_webhook_url", None) is not None,
    }
    configured = any(topics.values()) and ("discord" in settings.alert_channels)
    return configured, topics


def _build_preferences_response(
    session: Session,
    settings: Settings,
    *,
    channel: str,
) -> NotificationPreferencesResponse:
    norm_channel = normalize_preference_channel(channel)
    prefs = get_notification_preferences(session, channel_id=norm_channel)
    all_prefs = get_all_notification_preferences(session)
    discord_ok, topics = _build_discord_status(settings)
    channel_models = {
        ch: NotificationChannelPreferenceItem(**vals)
        for ch, vals in all_prefs.items()
    }
    return NotificationPreferencesResponse(
        **prefs,
        discord_configured=discord_ok,
        discord_topics=topics,
        active_channels=list(settings.alert_channels),
        channel_preferences=channel_models,
    )


@router.get(
    "/preferences",
    response_model=NotificationPreferencesResponse,
    summary="Retrieve outbound notification filter preferences (Discord/channels)",
)
def read_notification_preferences(
    channel: NotificationPreferenceChannel = Query(
        "default",
        description="Channel preference slot ('default', 'korea_security', 'disaster', 'hybrid', 'global')",
    ),
    session: Session = Depends(get_readonly_db_session),
    settings: Settings = Depends(get_app_settings),
) -> NotificationPreferencesResponse:
    """Return current notification filter preferences and per-channel configurations."""
    return _build_preferences_response(session, settings, channel=channel)


@router.put(
    "/preferences",
    response_model=NotificationPreferencesResponse,
    summary="Update outbound notification filter preferences (Discord/channels)",
)
def update_notification_preferences(
    body: NotificationPreferencesUpdateRequest,
    operator: str = Depends(require_admin),  # first: authenticate before opening a writable session
    session: Session = Depends(get_writable_db_session),
    settings: Settings = Depends(get_app_settings),
) -> NotificationPreferencesResponse:
    """Persist operator outbound alert filter preferences for the selected channel (operator-only)."""
    changed = (
        f"enabled={body.enabled},scope={body.scope},min_severity={body.min_severity},"
        f"allowed_domains={list(body.allowed_domains or [])},"
        f"muted_keywords={list(body.muted_keywords or [])},"
        f"allow_single_source_high={body.allow_single_source_high}"
    )
    logger.warning(
        "PREFS_CHANGED channel=%s by=%s fields=%s",
        sanitize_error_message(str(body.channel)),
        sanitize_error_message(operator),
        sanitize_error_message(changed),
    )
    upsert_notification_preferences(
        session,
        channel_id=body.channel,
        enabled=body.enabled,
        scope=body.scope,
        min_severity=body.min_severity,
        allowed_domains=body.allowed_domains,
        muted_keywords=body.muted_keywords,
        allow_single_source_high=body.allow_single_source_high,
    )
    return _build_preferences_response(session, settings, channel=body.channel)

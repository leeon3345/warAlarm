"""Pydantic v2 schemas for alert outbox queue and delivery telemetry (T07)."""

from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field

from war_alarm.domain.enums import AlertDeliveryResult, AlertOutboxStatus


class ChannelStats(BaseModel):
    model_config = ConfigDict(frozen=True)

    success_count: int = Field(default=0, ge=0)
    transient_failure_count: int = Field(default=0, ge=0)
    permanent_failure_count: int = Field(default=0, ge=0)
    avg_duration_ms: float = Field(default=0.0, ge=0.0)


class AlertStatusSummaryResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    queue_status: dict[str, int]
    channels_24h: dict[str, ChannelStats]
    stale_locks_count: int = Field(default=0, ge=0)
    timestamp: str


class AlertOutboxItemResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: int
    incident_id: int
    assessment_id: int | None = None
    channel: str
    idempotency_key: str
    status: AlertOutboxStatus
    claim_generation: int
    attempt_count: int
    next_attempt_at: str
    locked_until: str | None = None
    last_error: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    sent_at: str | None = None
    created_at: str
    updated_at: str


class AlertDeliveryItemResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: int
    outbox_id: int
    channel: str
    attempted_at: str
    result: AlertDeliveryResult
    external_message_id: str | None = None
    http_status: int | None = None
    duration_ms: int | None = None
    error_message: str | None = None


NotificationPreferenceChannel = Literal[
    "default",
    "korea_security",
    "disaster",
    "hybrid",
    "global",
]


class NotificationChannelPreferenceItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = "default"
    enabled: bool = True
    scope: Literal["all", "korea_impact", "global"] = "all"
    min_severity: Literal["critical", "high", "caution"] = "caution"
    allowed_domains: list[str] = Field(default_factory=list)
    muted_keywords: list[str] = Field(default_factory=list)
    allow_single_source_high: bool = False
    updated_at: str | None = None
    is_custom: bool = False


class NotificationPreferencesResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = "default"
    enabled: bool = True
    scope: Literal["all", "korea_impact", "global"] = "all"
    min_severity: Literal["critical", "high", "caution"] = "caution"
    allowed_domains: list[str] = Field(default_factory=list)
    muted_keywords: list[str] = Field(default_factory=list)
    allow_single_source_high: bool = False
    updated_at: str | None = None
    discord_configured: bool = False
    discord_topics: dict[str, bool] = Field(default_factory=dict)
    active_channels: list[str] = Field(default_factory=list)
    channel_preferences: dict[str, NotificationChannelPreferenceItem] = Field(default_factory=dict)


class NotificationPreferencesUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel: NotificationPreferenceChannel = "default"
    enabled: bool = True
    scope: Literal["all", "korea_impact", "global"] = "all"
    min_severity: Literal["critical", "high", "caution"] = "caution"
    allowed_domains: list[str] = Field(default_factory=list)
    muted_keywords: list[str] = Field(default_factory=list)
    allow_single_source_high: bool = False

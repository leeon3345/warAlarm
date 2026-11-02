"""Pydantic v2 schemas for sources status and freshness telemetry (T07)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from war_alarm.domain.enums import ParserType, SourceHealthStatus, SourceType


class SourceStatusItemResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    name: str
    url: str
    source_type: SourceType
    parser_type: ParserType
    poll_interval_seconds: int
    is_enabled: bool
    is_official: bool
    default_region: str | None = None
    health_status: SourceHealthStatus
    staleness_seconds: int = Field(ge=0)
    last_attempt_at: str | None = None
    last_success_at: str | None = None
    consecutive_failures: int = Field(ge=0)
    consecutive_empty_count: int = Field(ge=0)
    last_error: str | None = None
    next_poll_at: str | None = None


class SourceListResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    sources: list[SourceStatusItemResponse]

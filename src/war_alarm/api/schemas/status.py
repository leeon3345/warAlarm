"""Pydantic v2 schemas for health, readiness, and monitoring telemetry (T07)."""

from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field


class DatabaseHealthStatus(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: str = Field(description="Database connectivity status (connected/disconnected).")
    latency_ms: float | None = Field(default=None, description="Ping round-trip latency in milliseconds.")


class CollectorHealthSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    total_sources: int = Field(ge=0)
    active_sources: int = Field(ge=0)
    healthy_sources: int = Field(ge=0)
    degraded_sources: int = Field(ge=0)
    down_sources: int = Field(ge=0)


class AlertPipelineSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    pending_count: int = Field(ge=0)
    processing_count: int = Field(ge=0)
    retry_wait_count: int = Field(ge=0)
    dead_letter_count: int = Field(ge=0)
    sent_24h_count: int = Field(ge=0)
    stale_locks_count: int = Field(default=0, ge=0)


class SystemStatusResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: Literal["healthy", "degraded", "unhealthy"] = Field(
        description="Unified 3-tier health status."
    )
    timestamp: str = Field(description="ISO 8601 UTC timestamp of evaluation.")
    database: DatabaseHealthStatus
    collectors: CollectorHealthSummary
    alert_pipeline: AlertPipelineSummary


class HealthProbeResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: Literal["alive"] = "alive"
    timestamp: str


class ReadyProbeResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: Literal["ready"] = "ready"
    database: str = "connected"
    timestamp: str

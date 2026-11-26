"""Pydantic v2 schemas for the read-only analysis endpoints (T21)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

MetricStatus = Literal["ok", "insufficient", "gap"]


class Chip(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: Literal["normal", "notable", "insufficient", "gap"]
    text: str


class Coverage(BaseModel):
    snapshots: int = Field(ge=0)
    gap_snapshots: int = Field(ge=0)
    rate: float | None = Field(default=None, ge=0.0, le=1.0, description="Share of snapshots that were not collection gaps.")
    window_days: int | None = None
    daily: list[dict[str, Any]] | None = None


class MetricCard(BaseModel):
    """One analysis card. `ratio` / `robust_z` are None unless status == 'ok' (never shown for thin samples)."""

    key: str
    label: str
    unit: str
    definition: str
    status: MetricStatus
    reason: str | None = None
    current: float | None = None
    baseline: float | None = None
    ratio: float | None = None
    robust_z: float | None = None
    valid_samples: int = Field(ge=0)
    required_samples: int = Field(ge=0)
    chip: Chip
    coverage: Coverage
    series: list[dict[str, Any]]
    extra: dict[str, Any] = Field(default_factory=dict)


class TankerCard(BaseModel):
    key: Literal["tankers"]
    label: str
    definition: str
    korea: MetricCard | None = Field(default=None, description="Absent in the global scope.")
    global_: MetricCard = Field(alias="global")
    brent: list[dict[str, Any]] = Field(description="Brent % change vs the first day of the window (no correlation is computed).")

    model_config = ConfigDict(populate_by_name=True)


class MaritimeMetrics(BaseModel):
    """korea_impact: fishing, dark_ratio, tankers, vessels. global: activity, chokepoints, tankers, vessels."""

    fishing: MetricCard | None = None
    dark_ratio: MetricCard | None = None
    activity: MetricCard | None = None
    chokepoints: MetricCard | None = None
    tankers: TankerCard
    vessels: MetricCard


class MaritimeEvent(BaseModel):
    id: int
    title: str
    time: str
    incident_type: str
    region: str | None = None


class MaritimeAnalysisResponse(BaseModel):
    window: Literal["7d", "30d"]
    scope: Literal["korea_impact", "global"]
    generated_at: str
    coverage: Coverage
    metrics: MaritimeMetrics
    events: list[MaritimeEvent]
    notes: list[str]

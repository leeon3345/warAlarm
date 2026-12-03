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


# ---------------------------------------------------------------------------
# T28: 한반도 긴장도 지수 (read-only; not a probability or prediction)
# ---------------------------------------------------------------------------
TensionState = Literal["normal", "elevated", "spike", "insufficient"]


class TensionReason(BaseModel):
    model_config = ConfigDict(frozen=True)

    key: str
    state: Literal["elevated", "spike"]
    state_label: str
    text: str


class TensionSubindicator(BaseModel):
    model_config = ConfigDict(frozen=True)

    key: Literal["news", "military", "gps", "maritime", "market", "seismic"]
    label: str
    state: TensionState
    state_label: str
    headline: str
    reason: str
    evidence: dict[str, Any] = Field(default_factory=dict, description='"근거 보기": source_name/source_url/observed_at/facts/records')
    metrics: dict[str, Any] = Field(default_factory=dict)


class TensionGap(BaseModel):
    model_config = ConfigDict(frozen=True)

    key: str
    label: str
    why: str


class TensionResponse(BaseModel):
    """Rule-based level 0-4 from cross-checking unusual signals. Explicitly NOT a probability or a prediction."""

    model_config = ConfigDict(frozen=True)

    level: int = Field(ge=0, le=4)
    label: str
    reasons: list[TensionReason] = Field(default_factory=list, description="At most 3, strongest first.")
    subindicators: list[TensionSubindicator]
    data_gaps: list[TensionGap] = Field(default_factory=list, description="Indicators left out for lack of a baseline.")
    computed_at: str
    method_version: str
    scope: Literal["korea_impact", "global"]
    rule: str = ""
    disclaimer: str


class TensionHistoryPoint(BaseModel):
    model_config = ConfigDict(frozen=True)

    t: str
    level: int = Field(ge=0, le=4)


class TensionHistoryResponse(BaseModel):
    """Hourly re-computation of the index over the last days (computed on demand, never stored)."""

    model_config = ConfigDict(frozen=True)

    scope: Literal["korea_impact", "global"]
    hours: int
    step_hours: int
    points: list[TensionHistoryPoint]
    spark: str = Field(description="SVG polyline points on a fixed 0-4 scale (240x40); empty when fewer than 2 points.")
    max_level: int = Field(ge=0, le=4)
    note: str
    method_version: str


class CountryRiskTopIncident(BaseModel):
    incident_id: int | None = None
    title: str
    severity: str
    severity_label: str
    region: str | None = None


class CountryRiskRow(BaseModel):
    rank: int
    country: str
    score: float
    count: int
    critical: int
    high: int
    top_severity: str
    top_severity_label: str
    top_incident: CountryRiskTopIncident | None = None
    incident_ids: list[int] = Field(default_factory=list)
    baseline_score: float | None = None
    delta: float | None = None


class CountryRiskUnattributed(BaseModel):
    unknown_count: int
    chokepoint_count: int
    unknown_incident_ids: list[int] = Field(default_factory=list)
    chokepoint_incident_ids: list[int] = Field(default_factory=list)


class CountryRiskResponse(BaseModel):
    """보도 기반 국가별 위험 순위 (global scope). Public: incident counts and titles only, no diagnostics."""

    method_note: str
    score_note: str
    limit_note: str
    window_hours: int
    rows: list[CountryRiskRow]
    total_countries: int
    unattributed: CountryRiskUnattributed
    baseline_ready: bool
    baseline_note: str

"""Pydantic v2 schemas for incidents querying and explainability details (T07)."""

from __future__ import annotations

from typing import Any
from pydantic import BaseModel, ConfigDict, Field

from war_alarm.domain.enums import (
    AssessmentAction,
    IncidentStatus,
    SeverityLevel,
    VerificationStatus,
)


class IncidentListItemResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: int
    representative_title: str
    summary: str | None = None
    incident_type: str
    region: str | None = None
    risk_domain: str | None = None
    theater: str | None = None
    location_role: str | None = None
    ai_classification: dict[str, Any] | None = None
    severity: SeverityLevel
    report_kind: str | None = None
    verification_status: VerificationStatus
    status: IncidentStatus
    first_observed_at: str
    last_observed_at: str
    event_time: str | None = None
    sources_count: int = Field(ge=0)
    latest_action: AssessmentAction | None = None
    correction_note: str | None = None
    corrected_at: str | None = None
    correction_kind: str | None = None
    created_at: str
    updated_at: str


class IncidentListResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    items: list[IncidentListItemResponse]
    next_cursor: str | None = None
    has_more: bool = False
    total_count: int | None = None


class IncidentProvenanceItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    source_id: str
    source_name: str
    is_official: bool
    source_record_id: int
    external_id: str | None = None
    url: str | None = None
    original_title: str
    published_at: str | None = None
    observed_at: str
    link_reason: str


class IncidentAssessmentItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: int
    rule_id: str
    rule_version: str
    action: AssessmentAction
    severity: SeverityLevel
    verification_status: VerificationStatus
    decision_reason: str
    matched_conditions: dict[str, Any] = Field(default_factory=dict)
    assessed_at: str


class IncidentDetailResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: int
    representative_title: str
    summary: str | None = None
    incident_type: str
    region: str | None = None
    risk_domain: str | None = None
    theater: str | None = None
    location_role: str | None = None
    ai_classification: dict[str, Any] | None = None
    severity: SeverityLevel
    verification_status: VerificationStatus
    status: IncidentStatus
    first_observed_at: str
    last_observed_at: str
    event_time: str | None = None
    correction_note: str | None = None
    corrected_at: str | None = None
    correction_kind: str | None = None
    created_at: str
    updated_at: str
    provenance: list[IncidentProvenanceItem] = Field(default_factory=list)


class AdminIncidentAssessmentsResponse(BaseModel):
    """3-axis assessment history (T28B Step 3): operator-only, never part of the public detail."""

    model_config = ConfigDict(frozen=True)

    incident_id: int
    assessments: list[IncidentAssessmentItem] = Field(default_factory=list)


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
    retention_days: int = 7
    incidents: list[GeoIncidentFeature] = Field(default_factory=list)
    unlocated_events: list[UnlocatedEventFeature] = Field(default_factory=list)

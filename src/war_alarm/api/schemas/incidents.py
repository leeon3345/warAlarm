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
    severity: SeverityLevel
    verification_status: VerificationStatus
    status: IncidentStatus
    first_observed_at: str
    last_observed_at: str
    event_time: str | None = None
    sources_count: int = Field(ge=0)
    latest_action: AssessmentAction | None = None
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
    severity: SeverityLevel
    verification_status: VerificationStatus
    status: IncidentStatus
    first_observed_at: str
    last_observed_at: str
    event_time: str | None = None
    created_at: str
    updated_at: str
    provenance: list[IncidentProvenanceItem] = Field(default_factory=list)
    assessments: list[IncidentAssessmentItem] = Field(default_factory=list)

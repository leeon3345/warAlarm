"""Core data models, interfaces, and exceptions for the normalization pipeline (T04).

Defines:
- `NormalizedIncidentCandidate`: Standard DTO consumed by downstream Incident Linking
  and Rule Engine (T05).
- `NormalizationError`, `PermanentRecordError`, `RetryablePipelineError`: Typed exceptions
  differentiating unrecoverable/corrupted items from transient operational failures.
- `BaseNormalizer`: Abstract normalization pipeline contract.
- `WorkerBatchResult`: Telemetry model for batch execution cycles.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from war_alarm.domain.keys import ensure_utc, utc_now

LocationRole = Literal["occurred_at", "targeted", "affected", "mentioned", "none"]
RiskDomain = Literal[
    "war_geopolitics",
    "finance_macro",
    "cyber_security",
    "disease_health",
    "disaster_safety",
    "irrelevant",
]
TheaterScope = Literal["korea_peninsula", "global", "both"]


class NormalizedIncidentCandidate(BaseModel):
    """Standard DTO passed from T04 normalization pipeline to T05 Incident Linking and Rule Engine.

    Enforces clean, normalized text fields, explicit UTC timestamps, verified region/keywords,
    and source metadata strictly grounded in available source configuration.
    """

    model_config = ConfigDict(frozen=True)

    record_id: int = Field(gt=0, description="Foreign key reference to source_records.id")
    source_id: str = Field(min_length=1, max_length=64, description="Upstream source identifier")
    title: str = Field(min_length=1, description="Cleaned, unescaped, and NFC-normalized title")
    summary: str | None = Field(default=None, description="Cleaned summary or body text")
    content_text: str = Field(min_length=1, description="Combined cleaned text used for keyword and entity matching")
    published_at: datetime | None = Field(default=None, description="Original publication UTC timestamp")
    observed_at: datetime = Field(description="First observation UTC timestamp")
    event_time: datetime | None = Field(default=None, description="Inferred crisis event occurrence UTC timestamp")
    url: str | None = Field(default=None, description="Original item URL")
    normalized_url: str | None = Field(default=None, description="Normalized canonical URL")
    is_official: bool = Field(default=False, description="Whether source is designated official")
    source_reliability: float | None = Field(default=None, ge=0.0, le=1.0, description="Configured source reliability score from source config, or None if unconfirmed")
    incident_type: str = Field(default="general_alert", min_length=1, max_length=64, description="Heuristic incident type classification")
    primary_region: str | None = Field(default=None, max_length=128, description="Primary detected geographic region")
    regions: list[str] = Field(default_factory=list, description="All detected geographic regions")
    dateline_location: str | None = Field(default=None, max_length=128, description="Extracted press dateline location (excluded from crisis map marking)")
    location_role: LocationRole | None = Field(
        default=None,
        description="Geographic role of primary_region ('occurred_at'/'targeted'/'affected' vs 'mentioned'/'none', C-stage / T14-1)",
    )
    report_kind: Literal["event", "reaction", "analysis", "other", "correction"] = Field(
        default="event",
        description="Article reporting kind ('event' occurrence vs 'reaction' commentary vs 'analysis' outlook vs 'other' vs 'correction' false-alarm/retraction notice, B'-5 / T14-1 / T19)",
    )
    is_digest: bool = Field(
        default=False,
        description="Whether this article is a multi-topic news digest/headline roundup (B'-3)",
    )
    risk_domain: RiskDomain | None = Field(
        default=None,
        description="4-domain risk classification ('war_geopolitics', 'finance_macro', 'cyber_security', 'disease_health', 'irrelevant', T14)",
    )
    theater: TheaterScope | None = Field(
        default=None,
        description="Geographic theater scope ('korea_peninsula', 'global', 'both', T14)",
    )
    ai_classification: dict[str, Any] | None = Field(
        default=None,
        description="Structured AI classifier audit payload when LLM gate ran (T14)",
    )
    needs_ai_review: bool = Field(
        default=False,
        description="True when Priority-1 AI dual-check was required but fell back to deterministic rules due to LLM quota/outage (T18)",
    )
    map_eligible: bool = Field(default=False, description="Whether this candidate passes the crisis map marking gate (B-3)")
    map_exclusion_reason: str | None = Field(
        default=None,
        max_length=64,
        description="Exclusion reason when map_eligible is False ('digest_article', 'non_security_type', 'non_event_report', 'location_unknown', 'mentioned_only', 'historical_event', 'non_security_lifestyle', 'ai_excluded_historical', 'ai_excluded_non_risk')",
    )
    keywords: list[str] = Field(default_factory=list, description="Extracted crisis keywords")
    normalized_at: datetime = Field(default_factory=utc_now, description="UTC timestamp when normalization occurred")

    @model_validator(mode="before")
    @classmethod
    def _populate_map_eligibility_defaults(cls, data: Any) -> Any:
        if isinstance(data, dict) and "map_eligible" not in data and "map_exclusion_reason" not in data:
            from war_alarm.pipeline.normalizer import evaluate_map_eligibility

            inc_type = str(data.get("incident_type") or "general_alert")
            primary_reg = data.get("primary_region")
            dateline_loc = data.get("dateline_location")
            location_role = data.get("location_role")
            rep_kind = str(data.get("report_kind") or "event")
            digest_flag = bool(data.get("is_digest") or False)
            ai_cls = data.get("ai_classification")
            ai_exclude_reason: str | None = None
            if isinstance(ai_cls, dict) and ai_cls.get("is_active_risk") is False:
                ai_exclude_reason = str(ai_cls.get("exclude_reason") or "non_risk")
            eligible, reason = evaluate_map_eligibility(
                incident_type=inc_type,
                primary_region=primary_reg,
                dateline_location=dateline_loc,
                location_role=location_role,
                report_kind=rep_kind,
                is_digest=digest_flag,
                ai_exclude_reason=ai_exclude_reason,
                check_age_gate=False,
            )
            data = dict(data)
            data["map_eligible"] = eligible
            data["map_exclusion_reason"] = reason
        return data

    @field_validator("published_at", "observed_at", "event_time", "normalized_at", mode="before")
    @classmethod
    def _validate_utc_timestamps(cls, value: datetime | None, info: Any) -> datetime | None:
        if value is None:
            return None
        return ensure_utc(value, field_name=info.field_name)


class NormalizationError(Exception):
    """Base exception for errors during normalization."""

    def __init__(self, message: str, *, record_id: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.record_id = record_id


class PermanentRecordError(NormalizationError):
    """Raised when record data is irrecoverably malformed, empty, or unparseable.

    Causes state machine transition:
    `normalization_status = 'failed'`, `processing_status = 'failed'` (quarantine).
    """


class RetryablePipelineError(NormalizationError):
    """Raised when a transient failure occurs during normalization or persistence.

    Causes state machine transition:
    `processing_status = 'pending'`, with exponential backoff delay applied.
    """


class BaseNormalizer(ABC):
    """Abstract interface for raw record normalization pipelines."""

    @abstractmethod
    def normalize(
        self,
        record: Any,
        source: Any | None = None,
        *,
        now: datetime | None = None,
    ) -> NormalizedIncidentCandidate:
        """Transform a raw `SourceRecord` into a validated `NormalizedIncidentCandidate`."""
        raise NotImplementedError


class WorkerBatchResult(BaseModel):
    """Execution telemetry returned by `RecordProcessingWorker.run_once`."""

    model_config = ConfigDict(frozen=True)

    claimed_count: int = 0
    processed_count: int = 0
    failed_count: int = 0
    retry_count: int = 0
    duration_ms: int = 0

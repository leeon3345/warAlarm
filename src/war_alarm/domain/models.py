"""Shared domain models and value objects for T02-T06 (T01).

Provides strongly typed Pydantic v2 models for:
- Collector adapter outputs (`RawRecordCandidate`, `FetchResult`)
- Rule engine assessment outputs (`AssessmentDecision`)
- Alert outbox creation inputs (`AlertOutboxItemInput`)
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from war_alarm.domain.enums import (
    AssessmentAction,
    CollectionFailureType,
    SeverityLevel,
    VerificationStatus,
)
from war_alarm.domain.keys import (
    compute_alert_idempotency_key,
    compute_dedupe_key,
    ensure_utc,
    normalize_url,
    utc_now,
)


class RawRecordCandidate(BaseModel):
    """Normalized representation of a collected raw item prior to DB persistence.

    Enforces Blueprint Section 3.4 (deduplication key hierarchy) and Section 3.5
    (distinct UTC timestamps for `published_at`, `observed_at`, `event_time`).
    """

    model_config = ConfigDict(frozen=True)

    source_id: str = Field(min_length=1, max_length=64)
    external_id: str | None = Field(default=None, max_length=512)
    url: str | None = None
    title: str = Field(min_length=1)
    body_or_summary: str | None = None
    published_at: datetime | None = None
    observed_at: datetime = Field(default_factory=utc_now)
    event_time: datetime | None = None
    raw_payload: dict[str, Any] | None = None
    dedupe_key: str | None = None

    @field_validator("published_at", "observed_at", "event_time", mode="before")
    @classmethod
    def _validate_utc_timestamps(cls, value: datetime | None, info: Any) -> datetime | None:
        return ensure_utc(value, field_name=info.field_name)

    @property
    def normalized_url(self) -> str | None:
        return normalize_url(self.url)

    def resolved_dedupe_key(self) -> str:
        if self.dedupe_key:
            return self.dedupe_key
        return compute_dedupe_key(
            source_id=self.source_id,
            external_id=self.external_id,
            url=self.url,
            title=self.title,
            published_at=self.published_at,
            body_or_summary=self.body_or_summary,
        )


class FetchResult(BaseModel):
    """Unified return contract for all source collector adapters (Blueprint Section 3.1).

    Explicitly separates a legitimate empty response (`ok=True, records=[]`)
    from a collection/parsing failure (`ok=False, failure_type != NONE`),
    preventing failures from being mistaken for normal 0-record responses.
    """

    model_config = ConfigDict(frozen=True)

    ok: bool = True
    failure_type: CollectionFailureType = CollectionFailureType.NONE
    records: list[RawRecordCandidate] = Field(default_factory=list)
    next_checkpoint: str | None = None
    pagination_cursor: str | None = None
    etag: str | None = None
    last_modified: str | None = None
    fetched_at: datetime = Field(default_factory=utc_now)
    has_more: bool = False
    retry_after_seconds: int | None = Field(default=None, ge=0)
    error_message: str | None = None
    raw_sample: str | None = None

    @field_validator("fetched_at", mode="before")
    @classmethod
    def _validate_fetched_at(cls, value: datetime) -> datetime:
        res = ensure_utc(value, field_name="fetched_at")
        assert res is not None
        return res

    @model_validator(mode="after")
    def _validate_outcome_consistency(self) -> "FetchResult":
        if self.ok and self.failure_type != CollectionFailureType.NONE:
            raise ValueError(
                f"FetchResult with ok=True must have failure_type=NONE, got {self.failure_type}"
            )
        if not self.ok and self.failure_type == CollectionFailureType.NONE:
            raise ValueError(
                "FetchResult with ok=False must specify a non-NONE failure_type"
            )
        return self


class AssessmentDecision(BaseModel):
    """Explainable rule evaluation output (Blueprint Section 6.1 & 6.2)."""

    model_config = ConfigDict(frozen=True)

    incident_id: int = Field(gt=0)
    rule_id: str = Field(min_length=1, max_length=32)
    rule_version: str = Field(min_length=1, max_length=32)
    verification_status: VerificationStatus
    severity: SeverityLevel
    action: AssessmentAction
    decision_reason: str = Field(min_length=1)
    matched_conditions: dict[str, Any] = Field(default_factory=dict)
    assessed_at: datetime = Field(default_factory=utc_now)

    @field_validator("assessed_at", mode="before")
    @classmethod
    def _validate_assessed_at(cls, value: datetime) -> datetime:
        res = ensure_utc(value, field_name="assessed_at")
        assert res is not None
        return res


class AlertOutboxItemInput(BaseModel):
    """Input model for enqueueing an alert job in the same transaction as an assessment."""

    model_config = ConfigDict(frozen=True)

    incident_id: int = Field(gt=0)
    channel: str = Field(min_length=1, max_length=64)
    action: AssessmentAction
    policy_version: str = Field(min_length=1, max_length=64)
    change_identifier: str = Field(default="initial", min_length=1, max_length=128)
    payload: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str | None = None

    def resolved_idempotency_key(self) -> str:
        if self.idempotency_key:
            return self.idempotency_key
        return compute_alert_idempotency_key(
            incident_id=self.incident_id,
            channel=self.channel,
            action=self.action.value,
            policy_version=self.policy_version,
            change_identifier=self.change_identifier,
        )

"""Base data models, interfaces, and exceptions for T05 Incident Linking and Rule Engine.

Implements Blueprint Section 5.1, 5.2, 6.1, and Section 14 requirements:
- Explicit DTO contracts for linking decisions and telemetry
- Strictly typed exceptions differentiating Fencing token loss, unconfigured channels, and fatal errors
- Abstract interface for rule evaluation engines
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from war_alarm.domain.models import AssessmentDecision
from war_alarm.pipeline.base import NormalizedIncidentCandidate


class LinkDecision(StrEnum):
    """Decision outcome of the incident linking heuristic."""

    MERGE = "merge"
    CREATE_NEW = "create_new"


class ClaimedRecordContext(BaseModel):
    """In-memory lease and fencing token context captured by worker upon claim."""

    model_config = ConfigDict(frozen=True)

    record_id: int = Field(gt=0)
    claim_generation: int = Field(ge=0)
    link_locked_until: datetime
    link_attempt_count: int = Field(ge=0)


class LinkEvaluationResult(BaseModel):
    """Detailed score and decision breakdown for linking candidate to active incidents."""

    model_config = ConfigDict(frozen=True)

    decision: LinkDecision
    target_incident_id: int | None = None
    canonical_root: str
    score: float = Field(default=0.0, ge=0.0, le=1.0)
    score_breakdown: dict[str, float] = Field(default_factory=dict)
    link_reason: str = Field(default="")


class EngineBatchResult(BaseModel):
    """Execution telemetry returned by IncidentEngineService.run_once."""

    model_config = ConfigDict(frozen=True)

    claimed_count: int = 0
    merged_count: int = 0
    created_count: int = 0
    failed_count: int = 0
    config_blocked_count: int = 0
    duration_ms: int = 0


class LinkingError(Exception):
    """Base exception for incident linking and rule engine failures."""

    def __init__(self, message: str, *, record_id: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.record_id = record_id


class FencingTokenLostError(LinkingError):
    """Raised when lease expired or another worker advanced claim_generation, aborting TX2."""


class UnconfiguredAlertChannelError(LinkingError):
    """Raised when an alert action is determined but no active alert channels are configured."""


class PermanentLinkingError(LinkingError):
    """Raised when record data or normalized payload is irrecoverably corrupt or invalid."""


class TransientLinkingError(LinkingError):
    """Raised when a retryable operational failure (e.g. transient DB lock contention) occurs."""


class BaseRuleEvaluator(ABC):
    """Abstract interface for 3-axis crisis rule evaluation."""

    @abstractmethod
    def evaluate(
        self,
        incident_id: int,
        records: list[NormalizedIncidentCandidate],
        sources: dict[str, Any],
        *,
        now: datetime | None = None,
    ) -> AssessmentDecision:
        """Evaluate incident and linked records across the 3 axes to produce an AssessmentDecision."""
        raise NotImplementedError

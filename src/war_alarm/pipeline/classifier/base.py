"""Contracts, DTOs, and exceptions for batch article classification (T14-2)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from war_alarm.pipeline.base import LocationRole, RiskDomain, TheaterScope

CLASSIFIER_PROMPT_VERSION = "t15-v3"

CLASSIFIER_ALLOWED_INCIDENT_TYPES: frozenset[str] = frozenset(
    {
        "air_raid",
        "missile",
        "satellite_launch",
        "evacuation",
        "border_clash",
        "nuclear_cbrn",
        "force_protection",
        "military_exercise",
        "military_talks",
        "cyber_attack",
        "disease_outbreak",
        "market_shock",
        "natural_disaster",
        "major_fire",
        "general_alert",
    }
)

ExcludeReason = Literal[
    "none",
    "historical_event",
    "human_interest_lifestyle",
    "ceremony_memorial",
    "sports_entertainment",
    "routine_politics_diplomacy",
    "opinion_commentary",
    "digest_roundup",
    "out_of_scope_foreign",
    "individual_accident",
]
ClassifierReportKind = Literal["event", "reaction", "analysis", "other"]
SeverityHint = Literal["info", "caution", "high", "critical"]
MarketRelevance = Literal["none", "low", "medium", "high"]

_EMPTY_LOCATION_VALUES: frozenset[str] = frozenset(
    {"", "none", "null", "n/a", "unknown", "미상", "미지정", "없음"}
)


class ArticleClassificationInput(BaseModel):
    """Minimal compact input sent per article in a batch LLM classification call."""

    model_config = ConfigDict(frozen=True)

    id: int = Field(gt=0)
    source_id: str = Field(min_length=1, max_length=64)
    published_at: str | None = None
    title: str = Field(min_length=1)
    lead: str = ""

    @field_validator("title", mode="before")
    @classmethod
    def _clean_title(cls, value: object) -> str:
        return " ".join(str(value or "").split())[:240]

    @field_validator("lead", mode="before")
    @classmethod
    def _clean_lead(cls, value: object) -> str:
        return " ".join(str(value or "").split())[:220]


class ArticleClassificationResult(BaseModel):
    """Structured per-article classification result returned by an LLM provider."""

    model_config = ConfigDict(frozen=True)

    id: int = Field(gt=0)
    is_active_risk: bool
    exclude_reason: ExcludeReason = "none"
    report_kind: ClassifierReportKind = "other"
    risk_domain: RiskDomain = "irrelevant"
    incident_type: str = "general_alert"
    theater: TheaterScope = "global"
    event_location: str | None = None
    location_role: LocationRole = "none"
    severity_hint: SeverityHint = "info"
    market_relevance: MarketRelevance = "none"
    affected_sectors: list[str] = Field(default_factory=list)
    reason_ko: str = ""
    provider: str | None = None
    model: str | None = None
    prompt_version: str = CLASSIFIER_PROMPT_VERSION
    cached: bool = False

    @field_validator("event_location", mode="before")
    @classmethod
    def _normalize_event_location(cls, value: object) -> str | None:
        if value is None:
            return None
        cleaned = " ".join(str(value).split())
        if cleaned.lower() in _EMPTY_LOCATION_VALUES:
            return None
        return cleaned[:128]

    @field_validator("incident_type", mode="before")
    @classmethod
    def _normalize_incident_type(cls, value: object) -> str:
        cleaned = str(value or "").strip().lower()
        if cleaned in CLASSIFIER_ALLOWED_INCIDENT_TYPES:
            return cleaned
        return "general_alert"

    @field_validator("affected_sectors", mode="before")
    @classmethod
    def _normalize_affected_sectors(cls, value: object) -> list[str]:
        if not isinstance(value, (list, tuple)):
            return []
        result: list[str] = []
        seen: set[str] = set()
        for item in value:
            cleaned = " ".join(str(item or "").split())[:48]
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                result.append(cleaned)
            if len(result) >= 8:
                break
        return result

    @field_validator("reason_ko", mode="before")
    @classmethod
    def _normalize_reason_ko(cls, value: object) -> str:
        return " ".join(str(value or "").split())[:240]


class ClassifierError(Exception):
    """Base error raised by an article classification provider."""

    def __init__(
        self,
        message: str,
        *,
        provider: str | None = None,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.provider = provider
        self.status_code = status_code


class QuotaExhaustedError(ClassifierError):
    """Raised on HTTP 429 or upstream quota exhaustion; triggers provider cooldown."""

    def __init__(
        self,
        message: str,
        *,
        provider: str | None = None,
        status_code: int | None = 429,
        retry_after_sec: float | None = None,
    ) -> None:
        super().__init__(message, provider=provider, status_code=status_code)
        self.retry_after_sec = retry_after_sec


class ClassifierTransientError(ClassifierError):
    """Raised on timeouts, connection errors, 5xx responses, or unparseable payloads."""


class BaseArticleClassifier(ABC):
    """Abstract interface for free/fallback article batch classification providers."""

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """Canonical provider identifier (e.g. 'gemini', 'groq')."""
        raise NotImplementedError

    @property
    @abstractmethod
    def model_name(self) -> str:
        """Model identifier used for audit attribution."""
        raise NotImplementedError

    @abstractmethod
    def classify_batch(
        self,
        items: list[ArticleClassificationInput],
    ) -> dict[int, ArticleClassificationResult]:
        """Classify a batch of articles and return a mapping keyed by `ArticleClassificationInput.id`."""
        raise NotImplementedError

    def close(self) -> None:
        """Release any owned network resources."""
        return None

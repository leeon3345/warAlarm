"""Domain enumerations for state machines and classifications (T01).

Defines explicit enums corresponding to Sections 3, 4, 5, 6, and 7 of the blueprint.
"""

from __future__ import annotations

from enum import StrEnum


class SourceType(StrEnum):
    """Supported public source feed types (Blueprint Section 3.1)."""

    RSS = "rss"
    ATOM = "atom"
    JSON_API = "json_api"
    HTML_PAGE = "html_page"
    OFFICIAL_FEED = "official_feed"


class ParserType(StrEnum):
    """Adapter/parser implementation types (Blueprint Section 3.1 & 5.1)."""

    RSS_ATOM = "rss_atom"
    JSON = "json"
    HTML = "html"
    OFFICIAL = "official"


class SourceHealthStatus(StrEnum):
    """Health state of an upstream source (Blueprint Section 4.3)."""

    HEALTHY = "healthy"
    DEGRADED = "degraded"
    DOWN = "down"
    DISABLED = "disabled"


class NormalizationStatus(StrEnum):
    """Normalization status of a raw source record (Blueprint Section 5.1)."""

    PENDING = "pending"
    NORMALIZED = "normalized"
    FAILED = "failed"


class RecordProcessingStatus(StrEnum):
    """Persistent queue processing status of a source record (Blueprint Section 4.4 & 5.1)."""

    PENDING = "pending"
    PROCESSING = "processing"
    PROCESSED = "processed"
    SKIPPED = "skipped"
    FAILED = "failed"


class LinkStatus(StrEnum):
    """Persistent queue linking status of a normalized source record (T05)."""

    PENDING = "pending"
    LINKING = "linking"
    LINKED = "linked"
    FAILED = "failed"


class VerificationStatus(StrEnum):
    """Axis 1 of rule engine: factual verification status (Blueprint Section 6.1)."""

    OFFICIAL_CONFIRMED = "official_confirmed"
    MULTI_SOURCE_CONFIRMED = "multi_source_confirmed"
    SINGLE_SOURCE = "single_source"
    UNVERIFIED = "unverified"


class SeverityLevel(StrEnum):
    """Axis 2 of rule engine: incident/assessment severity (Blueprint Section 6.1)."""

    INFO = "info"
    LOW = "low"
    CAUTION = "caution"
    HIGH = "high"
    CRITICAL = "critical"


class AssessmentAction(StrEnum):
    """Axis 3 of rule engine: action determined by a rule (Blueprint Section 6.1)."""

    LOG_ONLY = "log_only"
    STANDARD_ALERT = "standard_alert"
    URGENT_ALERT = "urgent_alert"
    OPERATOR_REVIEW = "operator_review"


class IncidentStatus(StrEnum):
    """Lifecycle status of an aggregated incident (Blueprint Section 5.1)."""

    ACTIVE = "active"
    UPDATED = "updated"
    RESOLVED = "resolved"
    SUPERSEDED = "superseded"


class AlertOutboxStatus(StrEnum):
    """State transitions for alert outbox jobs (Blueprint Section 7.1)."""

    PENDING = "pending"
    PROCESSING = "processing"
    RETRY_WAIT = "retry_wait"
    SENT = "sent"
    DEAD_LETTER = "dead_letter"


class AlertDeliveryResult(StrEnum):
    """Outcome of an individual alert delivery attempt (Blueprint Section 5.1 & 7.1)."""

    SUCCESS = "success"
    TRANSIENT_FAILURE = "transient_failure"
    PERMANENT_FAILURE = "permanent_failure"


class CollectionFailureType(StrEnum):
    """Classification of collection run outcomes and errors (Blueprint Section 4.1 & 5.1)."""

    NONE = "none"
    TIMEOUT = "timeout"
    NETWORK_ERROR = "network_error"
    HTTP_5XX = "http_5xx"
    HTTP_429 = "http_429"
    HTTP_401_403 = "http_401_403"
    HTTP_404 = "http_404"
    PARSE_ERROR = "parse_error"
    DB_ERROR = "db_error"
    EMPTY_ANOMALY = "empty_anomaly"
    UNKNOWN = "unknown"


class HeartbeatProvider(StrEnum):
    """Supported external heartbeat and dead-man's switch providers (T08)."""

    DISABLED = "disabled"
    HEALTHCHECKS_IO = "healthchecks_io"
    BETTER_STACK = "better_stack"
    GENERIC_WEBHOOK = "generic_webhook"


class HeartbeatOverflowPolicy(StrEnum):
    """Queue overflow behavior when heartbeat queue is full (T08)."""

    DROP_OLDEST = "drop_oldest"
    DROP_NEWEST = "drop_newest"

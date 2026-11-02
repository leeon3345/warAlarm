"""Domain package exports."""

from war_alarm.domain.enums import (
    AlertDeliveryResult,
    AlertOutboxStatus,
    AssessmentAction,
    CollectionFailureType,
    HeartbeatOverflowPolicy,
    HeartbeatProvider,
    IncidentStatus,
    NormalizationStatus,
    ParserType,
    RecordProcessingStatus,
    SeverityLevel,
    SourceHealthStatus,
    SourceType,
    VerificationStatus,
)
from war_alarm.domain.keys import (
    compute_alert_idempotency_key,
    compute_dedupe_key,
    ensure_utc,
    normalize_text,
    normalize_url,
    utc_now,
)
from war_alarm.domain.models import (
    AlertOutboxItemInput,
    AssessmentDecision,
    FetchResult,
    RawRecordCandidate,
)

__all__ = [
    "AlertDeliveryResult",
    "AlertOutboxItemInput",
    "AlertOutboxStatus",
    "AssessmentAction",
    "AssessmentDecision",
    "CollectionFailureType",
    "FetchResult",
    "HeartbeatOverflowPolicy",
    "HeartbeatProvider",
    "IncidentStatus",
    "NormalizationStatus",
    "ParserType",
    "RawRecordCandidate",
    "RecordProcessingStatus",
    "SeverityLevel",
    "SourceHealthStatus",
    "SourceType",
    "VerificationStatus",
    "compute_alert_idempotency_key",
    "compute_dedupe_key",
    "ensure_utc",
    "normalize_text",
    "normalize_url",
    "utc_now",
]

"""Pipeline and persistent normalization queue components (T04)."""

from __future__ import annotations

from war_alarm.pipeline.base import (
    BaseNormalizer,
    NormalizationError,
    NormalizedIncidentCandidate,
    PermanentRecordError,
    RetryablePipelineError,
    WorkerBatchResult,
)
from war_alarm.pipeline.normalizer import (
    RecordNormalizer,
    clean_and_normalize_text,
)
from war_alarm.pipeline.worker import RecordProcessingWorker

__all__ = [
    "BaseNormalizer",
    "NormalizationError",
    "NormalizedIncidentCandidate",
    "PermanentRecordError",
    "RecordNormalizer",
    "RecordProcessingWorker",
    "RetryablePipelineError",
    "WorkerBatchResult",
    "clean_and_normalize_text",
]

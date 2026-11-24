"""Batch LLM article classification package using direct `httpx` calls (T14-2)."""

from war_alarm.pipeline.classifier.base import (
    CLASSIFIER_ALLOWED_INCIDENT_TYPES,
    CLASSIFIER_PROMPT_VERSION,
    ArticleClassificationInput,
    ArticleClassificationResult,
    BaseArticleClassifier,
    ClassifierError,
    ClassifierTransientError,
    QuotaExhaustedError,
)
from war_alarm.pipeline.classifier.cache import (
    ClassificationCache,
    compute_classification_cache_key,
)
from war_alarm.pipeline.classifier.chain import (
    FallbackClassifierChain,
    build_classifier_chain_from_settings,
)
from war_alarm.pipeline.classifier.gemini import GeminiArticleClassifier
from war_alarm.pipeline.classifier.overlay import (
    apply_ai_classification,
    build_ai_classification_audit_payload,
    classify_candidate_priority,
    has_ambiguous_crisis_or_security_cue,
    mark_unverified_ai_fallback,
    should_classify_candidate,
)

__all__ = [
    "CLASSIFIER_ALLOWED_INCIDENT_TYPES",
    "CLASSIFIER_PROMPT_VERSION",
    "ArticleClassificationInput",
    "ArticleClassificationResult",
    "BaseArticleClassifier",
    "ClassificationCache",
    "ClassifierError",
    "ClassifierTransientError",
    "FallbackClassifierChain",
    "GeminiArticleClassifier",
    "QuotaExhaustedError",
    "apply_ai_classification",
    "build_ai_classification_audit_payload",
    "build_classifier_chain_from_settings",
    "classify_candidate_priority",
    "compute_classification_cache_key",
    "has_ambiguous_crisis_or_security_cue",
    "mark_unverified_ai_fallback",
    "should_classify_candidate",
]

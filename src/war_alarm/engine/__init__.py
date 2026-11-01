"""Incident linking, crisis evaluation, and rule engine package (T05)."""

from __future__ import annotations

from war_alarm.engine.base import (
    BaseRuleEvaluator,
    ClaimedRecordContext,
    EngineBatchResult,
    FencingTokenLostError,
    LinkDecision,
    LinkEvaluationResult,
    LinkingError,
    PermanentLinkingError,
    TransientLinkingError,
    UnconfiguredAlertChannelError,
)
from war_alarm.engine.evaluator import RuleEvaluator, compute_escalation_identifier
from war_alarm.engine.linker import IncidentLinker
from war_alarm.engine.rules import (
    ADVISORY_LOCK_NAMESPACE,
    CANONICAL_ROOT_MAP,
    CANONICAL_ROOTS,
    GLOBAL_UNASSIGNED_ROOT,
    POLICY_VERSION,
    compute_advisory_lock_key,
    evaluate_record_severity,
    match_rule_matrix,
    resolve_canonical_root,
)
from war_alarm.engine.service import IncidentEngineService

__all__ = [
    "ADVISORY_LOCK_NAMESPACE",
    "CANONICAL_ROOTS",
    "CANONICAL_ROOT_MAP",
    "GLOBAL_UNASSIGNED_ROOT",
    "POLICY_VERSION",
    "BaseRuleEvaluator",
    "ClaimedRecordContext",
    "EngineBatchResult",
    "FencingTokenLostError",
    "IncidentEngineService",
    "IncidentLinker",
    "LinkDecision",
    "LinkEvaluationResult",
    "LinkingError",
    "PermanentLinkingError",
    "RuleEvaluator",
    "TransientLinkingError",
    "UnconfiguredAlertChannelError",
    "compute_advisory_lock_key",
    "compute_escalation_identifier",
    "evaluate_record_severity",
    "match_rule_matrix",
    "resolve_canonical_root",
]

"""Comprehensive unit and transactional integration tests for T05 Incident Linking and Rule Engine.

Validates Blueprint Section 3.4, 5.1, 5.2, 6.1, 6.2, 6.3 and Section 14 requirements:
- Invariant: Mergeable(R1, R2) => CanonicalRoot(R1) == CanonicalRoot(R2)
- Advisory lock key generation is strictly deterministic via SHA-256 (no Python hash())
- Multi-factor scoring ensures title similarity alone never satisfies merge threshold (0.55)
- Contextual modifiers downgrade severity (drill -> CAUTION, all clear -> INFO)
- R005 strictly produces LOG_ONLY for single unverified military claims
- Monotonic claim_generation increments and Fencing token validation in TX2
- UnconfiguredAlertChannelError preserves link_attempt_count without penalty
- 2-phase Stale-Lock recovery increments attempt count on crash and quarantines at limit
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
import pytest
from sqlalchemy import BigInteger, Integer, create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm.config import Settings
from war_alarm.db.base import Base
from war_alarm.db.models import (
    AlertOutbox,
    EventAssessment,
    Incident,
    IncidentSource,
    Source,
    SourceRecord,
)
from war_alarm.db.repositories import (
    _should_update_representative_info,
    block_record_linking_config_error_cas,
    complete_record_linking_cas,
    create_incident_with_link,
    fail_record_linking_cas,
    fetch_open_incidents_in_window,
    link_record_to_incident,
    retry_record_linking_cas,
    verify_record_lease_and_lock,
)
from war_alarm.domain.enums import (
    AssessmentAction,
    IncidentStatus,
    LinkStatus,
    NormalizationStatus,
    ParserType,
    RecordProcessingStatus,
    SeverityLevel,
    SourceHealthStatus,
    SourceType,
    VerificationStatus,
)
from war_alarm.domain.keys import ensure_utc, utc_now
from war_alarm.domain.models import AssessmentDecision
from war_alarm.pipeline.base import NormalizedIncidentCandidate
from war_alarm.engine.base import (
    ClaimedRecordContext,
    FencingTokenLostError,
    LinkDecision,
    PermanentLinkingError,
    UnconfiguredAlertChannelError,
)
from war_alarm.engine.evaluator import RuleEvaluator, compute_escalation_identifier
from war_alarm.engine.linker import IncidentLinker, extract_title_tokens, jaccard_similarity
from war_alarm.engine.rules import (
    ADVISORY_LOCK_NAMESPACE,
    CANONICAL_ROOT_MAP,
    CANONICAL_ROOTS,
    GLOBAL_UNASSIGNED_ROOT,
    compute_advisory_lock_key,
    evaluate_record_severity,
    match_rule_matrix,
    resolve_canonical_root,
)
from war_alarm.engine.service import IncidentEngineService


# =============================================================================
# 1. Pure Unit Tests: Canonical Root Invariant & Advisory Lock Keys
# =============================================================================


def test_canonical_roots_completeness() -> None:
    """Verify that all 17 metropolitan roots are defined and recognized."""
    assert len(CANONICAL_ROOTS) == 17
    for root in CANONICAL_ROOTS:
        assert resolve_canonical_root(root) == root


@pytest.mark.parametrize(
    ("sub_region", "expected_root"),
    [
        ("백령도", "인천"),
        ("대청도", "인천"),
        ("소청도", "인천"),
        ("연평도", "인천"),
        ("서해5도", "인천"),
        ("강화군", "인천"),
        ("강화도", "인천"),
        ("김포", "경기"),
        ("파주", "경기"),
        ("연천", "경기"),
        ("철원", "강원"),
        ("화천", "강원"),
        ("양구", "강원"),
        ("인제", "강원"),
        ("강원 고성", "강원"),
        ("경남 고성", "경남"),
        ("서울", "서울"),
    ],
)
def test_canonical_root_mapping_invariant(sub_region: str, expected_root: str) -> None:
    """Verify sub-regions correctly resolve to expected canonical roots."""
    assert resolve_canonical_root(sub_region) == expected_root


def test_unassigned_and_unmapped_regions_resolve_to_global_unassigned() -> None:
    """Verify missing, empty, or unmapped regions resolve to GLOBAL_UNASSIGNED_ROOT."""
    assert resolve_canonical_root(None) == GLOBAL_UNASSIGNED_ROOT
    assert resolve_canonical_root("") == GLOBAL_UNASSIGNED_ROOT
    assert resolve_canonical_root("   ") == GLOBAL_UNASSIGNED_ROOT
    assert resolve_canonical_root("알수없는외국도시") == GLOBAL_UNASSIGNED_ROOT
    # Standalone '고성' is ambiguous without province qualifier
    assert resolve_canonical_root("고성") == GLOBAL_UNASSIGNED_ROOT
    assert resolve_canonical_root("고성군") == GLOBAL_UNASSIGNED_ROOT


def test_advisory_lock_key_determinism() -> None:
    """Verify SHA-256 lock key is completely deterministic and produces signed 64-bit bigint."""
    key1 = compute_advisory_lock_key("인천")
    key2 = compute_advisory_lock_key("인천")
    assert key1 == key2
    assert isinstance(key1, int)
    # Check 64-bit signed integer bounds: -2^63 <= key < 2^63
    assert -(2**63) <= key1 < 2**63

    key_seoul = compute_advisory_lock_key("서울")
    assert key1 != key_seoul


# =============================================================================
# 2. Pure Unit Tests: Multi-factor Linking Heuristic & Boundaries
# =============================================================================


def _make_candidate(
    record_id: int = 1,
    source_id: str = "src_yonhap",
    title: str = "인천 백령도 인근 해상 포격 도발 발생",
    summary: str | None = "백령도 주민 대피령 발령",
    incident_type: str = "missile",
    primary_region: str | None = "백령도",
    regions: list[str] | None = None,
    keywords: list[str] | None = None,
    observed_at: datetime | None = None,
    is_official: bool = False,
) -> NormalizedIncidentCandidate:
    now = observed_at or datetime(2026, 10, 31, 12, 0, 0, tzinfo=timezone.utc)
    return NormalizedIncidentCandidate(
        record_id=record_id,
        source_id=source_id,
        title=title,
        summary=summary,
        content_text=f"{title}\n\n{summary or ''}".strip(),
        observed_at=now,
        published_at=now,
        event_time=now,
        is_official=is_official,
        incident_type=incident_type,
        primary_region=primary_region,
        regions=regions or ([primary_region] if primary_region else []),
        keywords=keywords or ["포격", "도발", "대피령"],
        normalized_at=now,
    )


class _MockIncident:
    def __init__(
        self,
        incident_id: int,
        title: str,
        region: str | None,
        incident_type: str,
        first_observed: datetime,
        last_observed: datetime,
        event_time: datetime | None = None,
        status: IncidentStatus = IncidentStatus.ACTIVE,
    ) -> None:
        self.id = incident_id
        self.representative_title = title
        self.region = region
        self.incident_type = incident_type
        self.first_observed_at = first_observed
        self.last_observed_at = last_observed
        self.event_time = event_time
        self.status = status


def test_title_similarity_alone_does_not_merge() -> None:
    """Verify Blueprint Section 3.4: identical title with different regions NEVER merges."""
    now = datetime(2026, 10, 31, 12, 0, 0, tzinfo=timezone.utc)
    linker = IncidentLinker(window_hours=2, merge_threshold=0.55)

    candidate = _make_candidate(
        record_id=1,
        title="긴급 재난 경보 상황 발생",
        primary_region="강원",
        incident_type="missile",
        observed_at=now,
    )

    # Existing incident has identical title, but is in 인천 (different canonical root)
    open_incidents = [
        _MockIncident(
            incident_id=101,
            title="긴급 재난 경보 상황 발생",
            region="인천",
            incident_type="missile",
            first_observed=now,
            last_observed=now,
        )
    ]

    res = linker.evaluate_linking(candidate, open_incidents, now=now)
    assert res.decision == LinkDecision.CREATE_NEW
    assert res.target_incident_id is None


def test_same_root_and_compatible_type_within_window_merges() -> None:
    """Verify matching canonical root, related type, and overlapping window merges correctly."""
    now = datetime(2026, 10, 31, 12, 0, 0, tzinfo=timezone.utc)
    linker = IncidentLinker(window_hours=2, merge_threshold=0.55)

    candidate = _make_candidate(
        record_id=2,
        title="서해5도 주민 대피령 발령",
        summary="연평도 및 백령도 주민 대피소 이동",
        primary_region="백령도",
        incident_type="evacuation",
        observed_at=now + timedelta(minutes=45),
    )

    open_incidents = [
        _MockIncident(
            incident_id=201,
            title="인천 서해5도 인근 미사일 발사 경보",
            region="서해5도",
            incident_type="missile",
            first_observed=now,
            last_observed=now + timedelta(minutes=10),
        )
    ]

    res = linker.evaluate_linking(candidate, open_incidents, now=now)
    assert res.decision == LinkDecision.MERGE
    assert res.target_incident_id == 201
    assert res.score >= 0.55


def test_unassigned_regions_conservative_default_separates_unless_strict_proof() -> None:
    """Verify unassigned regions separate unless rigorous 4-part proof is fully satisfied."""
    now = datetime(2026, 10, 31, 12, 0, 0, tzinfo=timezone.utc)
    linker = IncidentLinker(window_hours=2, merge_threshold=0.55)

    cand_unassigned = _make_candidate(
        record_id=3,
        title="원인 불명의 사이렌 경보 발령",
        primary_region=None,
        incident_type="air_raid",
        observed_at=now,
    )

    # Existing incident is in Seoul -> must separate
    open_incidents_seoul = [
        _MockIncident(
            incident_id=301,
            title="서울 도심 공습경보 발령",
            region="서울",
            incident_type="air_raid",
            first_observed=now,
            last_observed=now,
        )
    ]
    res1 = linker.evaluate_linking(cand_unassigned, open_incidents_seoul, now=now)
    assert res1.decision == LinkDecision.CREATE_NEW

    # Existing incident is also unassigned, but time delta > 30 min -> must separate
    open_incidents_unassigned_delayed = [
        _MockIncident(
            incident_id=302,
            title="원인 불명의 사이렌 경보 발령",
            region=None,
            incident_type="air_raid",
            first_observed=now - timedelta(minutes=40),
            last_observed=now - timedelta(minutes=40),
        )
    ]
    res2 = linker.evaluate_linking(cand_unassigned, open_incidents_unassigned_delayed, now=now)
    assert res2.decision == LinkDecision.CREATE_NEW


# =============================================================================
# 3. Pure Unit Tests: Severity Keywords & Contextual Modifiers
# =============================================================================


def test_severity_evaluation_drill_modifier_downgrades_to_caution() -> None:
    """Verify drill/exercise modifiers downgrade critical keywords to CAUTION."""
    sev, terms, reason = evaluate_record_severity("백령도 일대 공습경보 발령 및 주민 대피 훈련 실시")
    assert sev == SeverityLevel.CAUTION
    assert "훈련" in terms


def test_severity_evaluation_all_clear_modifier_downgrades_to_info() -> None:
    """Verify clearance/retraction modifiers downgrade to INFO."""
    sev, terms, reason = evaluate_record_severity("인천 서해5도 공습경보 상황 해제 및 주민 복귀 안내")
    assert sev == SeverityLevel.INFO
    assert "해제" in terms


def test_severity_evaluation_critical_without_modifiers() -> None:
    """Verify unmitigated critical keywords evaluate to CRITICAL."""
    sev, terms, reason = evaluate_record_severity("합참: 북한 순항미사일 및 탄도미사일 발사 포착")
    assert sev == SeverityLevel.CRITICAL
    assert "탄도미사일" in terms


# =============================================================================
# 4. Pure Unit Tests: 3-Axis Matrix & R005 Rule
# =============================================================================


def test_rule_matrix_r005_single_unverified_military_claim_is_log_only() -> None:
    """Verify PROJECT_GUIDELINE.md Section 6.2 R005 strictly enforces LOG_ONLY."""
    rule_id, action, reason = match_rule_matrix(
        VerificationStatus.SINGLE_SOURCE,
        SeverityLevel.CRITICAL,
    )
    assert rule_id == "R005"
    assert action == AssessmentAction.LOG_ONLY

    rule_id2, action2, _ = match_rule_matrix(
        VerificationStatus.UNVERIFIED,
        SeverityLevel.HIGH,
    )
    assert rule_id2 == "R005"
    assert action2 == AssessmentAction.LOG_ONLY


def test_rule_matrix_r001_and_r004_urgent_alerts() -> None:
    """Verify official critical and multi-source critical generate URGENT_ALERT."""
    r1, act1, _ = match_rule_matrix(VerificationStatus.OFFICIAL_CONFIRMED, SeverityLevel.CRITICAL)
    assert r1 == "R001"
    assert act1 == AssessmentAction.URGENT_ALERT

    r4, act4, _ = match_rule_matrix(VerificationStatus.MULTI_SOURCE_CONFIRMED, SeverityLevel.CRITICAL)
    assert r4 == "R004"
    assert act4 == AssessmentAction.URGENT_ALERT


def test_escalation_identifier_and_duplicate_suppression_r007() -> None:
    """Verify escalation generates token, while subsequent reports of same severity are suppressed."""
    evaluator = RuleEvaluator()
    cand1 = _make_candidate(record_id=1, is_official=True)
    sources = {"src_yonhap": Source(id="src_yonhap", name="Yonhap", url="http://test", source_type=SourceType.RSS, parser_type=ParserType.RSS_ATOM, is_official=True)}

    dec1 = evaluator.evaluate(incident_id=50, records=[cand1], sources=sources)
    token1 = compute_escalation_identifier(None, None, None, dec1)
    assert token1 == "initial"

    # Second evaluation with identical severity and verification -> duplicate suppressed
    token2 = compute_escalation_identifier(dec1.severity, dec1.verification_status, dec1.action, dec1)
    assert token2 is None


def test_severity_mixed_context_active_assertion_preserved() -> None:
    """Verify Fail-Safe Rule: active crisis assertions preserve CRITICAL/HIGH despite clearance words in other clauses."""
    # 1. Clearance clause followed by new active critical assertion
    sev1, terms1, _ = evaluate_record_severity("이전 공습경보는 해제됐지만 백령도 일대 새 공습경보 발령")
    assert sev1 == SeverityLevel.CRITICAL
    assert "공습경보" in terms1

    # 2. Clearance of old event followed by missile detection
    sev2, terms2, _ = evaluate_record_severity("서해5도 경보 상황 해제. 다만 동해안 일대 순항미사일 발사 포착")
    assert sev2 == SeverityLevel.CRITICAL
    assert "순항미사일" in terms2

    # 3. Drill mentioning real situation
    sev3, terms3, _ = evaluate_record_severity("을지연습 훈련 중 실제 상황 발생! 백령도 공습경보 발령!")
    assert sev3 == SeverityLevel.CRITICAL
    assert "공습경보" in terms3

    # 4. Old high alert cleared, but new high event asserted
    sev4, terms4, _ = evaluate_record_severity("이전 경계경보는 해제되었으나 전방 교전 발생, 군 경계경보 발령")
    assert sev4 == SeverityLevel.HIGH
    assert "경계경보" in terms4


def test_severity_pure_drill_and_clearance_downgraded() -> None:
    """Verify pure drill notices downgrade to CAUTION and pure clearance notices downgrade to INFO."""
    # 1. Pure drill
    sev1, terms1, _ = evaluate_record_severity("오늘 14시 전 국민 대상 민방공 대피 훈련 실시 및 공습경보 발령")
    assert sev1 == SeverityLevel.CAUTION
    assert "훈련" in terms1

    # 2. Pure clearance
    sev2, terms2, _ = evaluate_record_severity("오늘 14시 발령되었던 공습경보가 15시부로 전면 해제되었습니다")
    assert sev2 == SeverityLevel.INFO
    assert "해제" in terms2

    # 3. False alarm retraction
    sev3, terms3, _ = evaluate_record_severity("미사일 발사 보도는 오보로 확인되었습니다")
    assert sev3 == SeverityLevel.INFO
    assert "오보" in terms3


def test_escalation_identifier_promotion_from_log_only() -> None:
    """Verify escalation token is generated when transitioning from non-alerting LOG_ONLY (R005) to URGENT_ALERT (R004)."""
    now = utc_now()
    new_dec = AssessmentDecision(
        incident_id=10,
        rule_id="R004",
        rule_version="T05-matrix:v1",
        verification_status=VerificationStatus.MULTI_SOURCE_CONFIRMED,
        severity=SeverityLevel.CRITICAL,
        action=AssessmentAction.URGENT_ALERT,
        decision_reason="Multi-source verified critical crisis",
        matched_conditions={},
        assessed_at=now,
    )

    # Previous was R005 (LOG_ONLY with CRITICAL)
    token = compute_escalation_identifier(
        prev_severity=SeverityLevel.CRITICAL,
        prev_verification=VerificationStatus.SINGLE_SOURCE,
        prev_action=AssessmentAction.LOG_ONLY,
        new_decision=new_dec,
    )
    assert token is not None
    assert "escalation:log_only->urgent_alert" in token

    # Operator review -> standard alert
    dec_standard = AssessmentDecision(
        incident_id=11,
        rule_id="R003",
        rule_version="T05-matrix:v1",
        verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
        severity=SeverityLevel.HIGH,
        action=AssessmentAction.STANDARD_ALERT,
        decision_reason="Official standard notice",
        matched_conditions={},
        assessed_at=now,
    )
    token_op = compute_escalation_identifier(
        prev_severity=SeverityLevel.HIGH,
        prev_verification=VerificationStatus.UNVERIFIED,
        prev_action=AssessmentAction.OPERATOR_REVIEW,
        new_decision=dec_standard,
    )
    assert token_op is not None
    assert "escalation:operator_review->standard_alert" in token_op


def test_escalation_identifier_verification_and_action_upgrade() -> None:
    """Verify escalation when verification rank or action strictly upgrades."""
    now = utc_now()
    # STANDARD -> URGENT
    dec_urgent = AssessmentDecision(
        incident_id=20,
        rule_id="R001",
        rule_version="T05-matrix:v1",
        verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
        severity=SeverityLevel.CRITICAL,
        action=AssessmentAction.URGENT_ALERT,
        decision_reason="Official urgent",
        matched_conditions={},
        assessed_at=now,
    )
    token_action = compute_escalation_identifier(
        prev_severity=SeverityLevel.CRITICAL,
        prev_verification=VerificationStatus.OFFICIAL_CONFIRMED,
        prev_action=AssessmentAction.STANDARD_ALERT,
        new_decision=dec_urgent,
    )
    assert token_action is not None
    assert "escalation:" in token_action

    # Verification upgraded from MULTI_SOURCE_CONFIRMED to OFFICIAL_CONFIRMED
    dec_official = AssessmentDecision(
        incident_id=21,
        rule_id="R003",
        rule_version="T05-matrix:v1",
        verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
        severity=SeverityLevel.HIGH,
        action=AssessmentAction.STANDARD_ALERT,
        decision_reason="Official upgrade",
        matched_conditions={},
        assessed_at=now,
    )
    token_verif = compute_escalation_identifier(
        prev_severity=SeverityLevel.HIGH,
        prev_verification=VerificationStatus.MULTI_SOURCE_CONFIRMED,
        prev_action=AssessmentAction.STANDARD_ALERT,
        new_decision=dec_official,
    )
    assert token_verif is not None
    assert "multi_source_confirmed->high/official_confirmed" in token_verif


def test_official_source_verification_provenance() -> None:
    """Verify official status is strictly grounded in DB Source registration (no arbitrary TTLs)."""
    evaluator = RuleEvaluator()
    now = datetime(2026, 10, 31, 12, 0, 0, tzinfo=timezone.utc)

    src_official = Source(
        id="src_mnd",
        name="MND",
        url="http://mnd.go.kr",
        source_type=SourceType.RSS,
        parser_type=ParserType.RSS_ATOM,
        is_official=True,
    )
    src_unofficial = Source(
        id="src_blog",
        name="Blog",
        url="http://blog.com",
        source_type=SourceType.RSS,
        parser_type=ParserType.RSS_ATOM,
        is_official=False,
    )

    # 1. Verified official candidate -> OFFICIAL_CONFIRMED
    cand_official = _make_candidate(
        record_id=1,
        source_id="src_mnd",
        is_official=True,
        observed_at=now,
    )
    dec1 = evaluator.evaluate(1, [cand_official], {"src_mnd": src_official}, now=now)
    assert dec1.verification_status == VerificationStatus.OFFICIAL_CONFIRMED

    # 2. Payload claims official, but DB Source.is_official=False -> rejected (falls back to SINGLE_SOURCE)
    cand_faker = _make_candidate(
        record_id=2,
        source_id="src_blog",
        is_official=True,  # Tampered/mismatched payload
        observed_at=now,
    )
    dec2 = evaluator.evaluate(2, [cand_faker], {"src_blog": src_unofficial}, now=now)
    assert dec2.verification_status != VerificationStatus.OFFICIAL_CONFIRMED

    # 3. Source missing from DB dict -> cannot be verified as official
    cand_unknown = _make_candidate(
        record_id=3,
        source_id="src_unknown",
        is_official=True,
        observed_at=now,
    )
    dec3 = evaluator.evaluate(3, [cand_unknown], {}, now=now)
    assert dec3.verification_status != VerificationStatus.OFFICIAL_CONFIRMED


def test_severity_negated_and_conditional_clearance_preserves_crisis() -> None:
    """Verify Fail-Safe: negated, conditional, or ongoing clearance preserves crisis severity."""
    # 1. Negated clearance: "해제되지 않았습니다"
    sev1, terms1, reason1 = evaluate_record_severity("백령도 공습경보는 아직 해제되지 않았습니다")
    assert sev1 == SeverityLevel.CRITICAL
    assert "공습경보" in terms1
    assert "clearance negated/conditional" in reason1

    # 2. Conditional clearance: "해제 전까지 대피 상태 유지"
    sev2, terms2, reason2 = evaluate_record_severity("공습경보 해제 전까지 주민 대피 상태 유지")
    assert sev2 == SeverityLevel.CRITICAL
    assert "공습경보" in terms2
    assert "clearance negated/conditional" in reason2

    # 3. Negated false alarm: "오보가 아니며 실제 발령"
    sev3, terms3, reason3 = evaluate_record_severity("미사일 발사는 오보가 아니며 실제 발령입니다")
    assert sev3 == SeverityLevel.CRITICAL
    assert "미사일 발사" in terms3
    assert "clearance negated/conditional" in reason3

    # 4. Pending clearance: "전면 해제 여부는 미정이며 대피 유지"
    sev4, terms4, reason4 = evaluate_record_severity("대피령 전면 해제 여부는 미정이며 주민 대피 유지")
    assert sev4 == SeverityLevel.CRITICAL
    assert "대피령" in terms4
    assert "clearance negated/conditional" in reason4

    # 5. Negated termination on HIGH severity
    sev5, terms5, reason5 = evaluate_record_severity("전방 상황 종료되지 않음, 군 경계경보 및 경계태세 유지")
    assert sev5 == SeverityLevel.HIGH
    assert "경계경보" in terms5
    assert "clearance negated/conditional" in reason5


def test_linker_time_scale_consistency_like_with_like() -> None:
    """Verify event_time is compared to event_time, and observed_at is compared to observed_at."""
    linker = IncidentLinker(window_hours=2, merge_threshold=0.55)
    now = datetime(2026, 10, 31, 12, 0, 0, tzinfo=timezone.utc)
    event_time_10am = datetime(2026, 10, 31, 10, 0, 0, tzinfo=timezone.utc)

    # Incident with event_time=10:00, but first observed at 14:00
    inc_with_event = _MockIncident(
        incident_id=501,
        title="인천 백령도 일대 순항미사일 발사",
        region="백령도",
        incident_type="missile",
        first_observed=now + timedelta(hours=2),  # 14:00
        last_observed=now + timedelta(hours=2),
        event_time=event_time_10am,
    )

    # Candidate A: event_time=10:15 (differs by 15 min from event_time), observed at 15:00
    cand_a = _make_candidate(
        record_id=1,
        title="인천 백령도 일대 미사일 도발",
        primary_region="백령도",
        incident_type="missile",
        observed_at=now + timedelta(hours=3),  # 15:00
    )
    cand_a = cand_a.model_copy(update={"event_time": event_time_10am + timedelta(minutes=15)})

    # Because both have event_time, dt_seconds is 15 min (900s), within 2-hour window!
    res_a = linker.evaluate_linking(cand_a, [inc_with_event], now=now)
    assert res_a.decision == LinkDecision.MERGE
    assert res_a.target_incident_id == 501

    # Candidate B: event_time=14:00 (differs by 4 hours from event_time=10:00) -> MUST NOT merge
    cand_b = cand_a.model_copy(update={"event_time": event_time_10am + timedelta(hours=4)})
    res_b = linker.evaluate_linking(cand_b, [inc_with_event], now=now)
    assert res_b.decision == LinkDecision.CREATE_NEW

    # Candidate C lacks event_time: falls back to observed_at comparison
    cand_c = _make_candidate(
        record_id=3,
        title="인천 백령도 일대 미사일 도발",
        primary_region="백령도",
        incident_type="missile",
        observed_at=now + timedelta(hours=2, minutes=30),  # 30 min from inc_last_obs (14:00)
    )
    cand_c = cand_c.model_copy(update={"event_time": None})
    res_c = linker.evaluate_linking(cand_c, [inc_with_event], now=now)
    assert res_c.decision == LinkDecision.MERGE
    assert res_c.target_incident_id == 501


def test_representative_title_and_summary_update_freshness() -> None:
    """Verify newer observation records refresh representative_title & summary, while older ones preserve them."""
    now = datetime(2026, 10, 31, 12, 0, 0, tzinfo=timezone.utc)

    # 1. Base incident created at 12:00
    inc = Incident(
        id=100,
        representative_title="[초기 속보] 서해상 미확인 발사체 포착",
        summary="초기 탐지 중",
        incident_type="missile",
        region="백령도",
        first_observed_at=now,
        last_observed_at=now,
        event_time=now,
        status=IncidentStatus.ACTIVE,
        created_at=now,
        updated_at=now,
    )

    class _FakeSession:
        def get(self, model, ident, with_for_update=False):
            return inc
        def add(self, obj):
            pass
        def flush(self):
            pass

    fake_session = _FakeSession()

    # 2. Newer record arrives at 12:20 -> MUST update representative_title and summary
    cand_newer = _make_candidate(
        record_id=101,
        title="[공식 확인] 합참: 북한 순항미사일 3발 발사 확인",
        summary="서해상으로 3발 발사, 정밀 추적 중",
        observed_at=now + timedelta(minutes=20),
    )
    inc_res, _ = link_record_to_incident(
        fake_session,  # type: ignore[arg-type]
        incident_id=100,
        candidate=cand_newer,
        link_reason="corroborated",
        now=now + timedelta(minutes=20),
    )
    assert inc_res.representative_title == "[공식 확인] 합참: 북한 순항미사일 3발 발사 확인"
    assert inc_res.summary == "서해상으로 3발 발사, 정밀 추적 중"
    assert inc_res.status == IncidentStatus.ACTIVE
    assert inc_res.last_observed_at == now + timedelta(minutes=20)

    # 3. Older / delayed backfill record arrives with observed_at=11:50 -> MUST NOT overwrite title or summary
    cand_delayed = _make_candidate(
        record_id=102,
        title="[지연 속보] 주민: 굉음 들려",
        summary="굉음 소식",
        observed_at=now - timedelta(minutes=10),
    )
    inc_res2, _ = link_record_to_incident(
        fake_session,  # type: ignore[arg-type]
        incident_id=100,
        candidate=cand_delayed,
        link_reason="delayed_corroborated",
        now=now + timedelta(minutes=25),
    )
    # Title and summary must remain the newer ones!
    assert inc_res2.representative_title == "[공식 확인] 합참: 북한 순항미사일 3발 발사 확인"
    assert inc_res2.summary == "서해상으로 3발 발사, 정밀 추적 중"
    # But first_observed_at is expanded backwards to 11:50
    assert inc_res2.first_observed_at == now - timedelta(minutes=10)
    assert inc_res2.last_observed_at == now + timedelta(minutes=20)


def test_linking_with_ambiguous_region_goseong() -> None:
    """Verify standalone '고성' separates from Gangwon and Gyeongnam incidents."""
    now = datetime(2026, 10, 31, 12, 0, 0, tzinfo=timezone.utc)
    linker = IncidentLinker(window_hours=2, merge_threshold=0.55)

    cand_ambiguous = _make_candidate(
        record_id=1,
        title="고성 일대 화력 도발 포격",
        primary_region="고성",
        incident_type="missile",
        observed_at=now,
    )

    inc_gangwon = _MockIncident(
        incident_id=10,
        title="강원 고성 일대 포격",
        region="강원 고성",
        incident_type="missile",
        first_observed=now,
        last_observed=now,
    )

    # Standalone '고성' has GLOBAL_UNASSIGNED_ROOT != '강원' -> MUST separate
    res = linker.evaluate_linking(cand_ambiguous, [inc_gangwon], now=now)
    assert res.decision == LinkDecision.CREATE_NEW

    # Fully qualified '강원 고성' matches '강원' -> merges
    cand_qualified = _make_candidate(
        record_id=2,
        title="강원 고성 일대 미사일 도발",
        primary_region="강원 고성",
        incident_type="missile",
        observed_at=now + timedelta(minutes=10),
    )
    res2 = linker.evaluate_linking(cand_qualified, [inc_gangwon], now=now)
    assert res2.decision == LinkDecision.MERGE
    assert res2.target_incident_id == 10


# =============================================================================
# 5. Integration Tests: Persistent Linking Queue, Fencing, and Atomic Commit
# =============================================================================


@pytest.mark.postgres
def test_linking_service_claim_increments_generation_and_preserves_attempt_count(
    pg_session_factory: sessionmaker[Session],
) -> None:
    """Verify Phase 1 claim increments claim_generation monotonically without consuming attempt_count."""
    with pg_session_factory() as session:
        src = Source(
            id="src_official_test",
            name="Official Test",
            url="https://example.gov/feed",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            is_official=True,
        )
        session.add(src)

        rec = SourceRecord(
            source_id="src_official_test",
            title="공습경보 발령",
            normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED,
            normalized_payload=_make_candidate(record_id=1, source_id="src_official_test").model_dump(mode="json"),
            dedupe_key="dedupe:test1",
            claim_generation=0,
            link_attempt_count=0,
            link_status=LinkStatus.PENDING,
        )
        session.add(rec)
        session.commit()

    service = IncidentEngineService(pg_session_factory)

    with pg_session_factory() as session:
        claimed = service.claim_batch(session, batch_size=10)
        assert len(claimed) == 1
        ctx = claimed[0]
        assert ctx.claim_generation == 1
        assert ctx.link_attempt_count == 0
        session.commit()

    with pg_session_factory() as session:
        db_rec = session.get(SourceRecord, rec.id)
        assert db_rec is not None
        assert db_rec.claim_generation == 1
        assert db_rec.link_status == LinkStatus.LINKING
        assert db_rec.link_attempt_count == 0
        assert db_rec.link_locked_until is not None


@pytest.mark.postgres
def test_unconfigured_alert_channel_error_preserves_attempt_count(
    pg_session_factory: sessionmaker[Session],
) -> None:
    """Verify UnconfiguredAlertChannelError rolls back TX2 and puts record on hold without consuming attempt_count."""
    with pg_session_factory() as session:
        src = Source(
            id="src_official_alert",
            name="Official Alert",
            url="https://example.gov/feed",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            is_official=True,
        )
        session.add(src)

        rec = SourceRecord(
            source_id="src_official_alert",
            title="서해5도 긴급 공습경보 발령",
            normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED,
            dedupe_key="dedupe:test2",
            claim_generation=0,
            link_attempt_count=2,  # Already had 2 previous transient attempts
            link_status=LinkStatus.PENDING,
        )
        session.add(rec)
        session.flush()

        cand = _make_candidate(
            record_id=rec.id,
            source_id="src_official_alert",
            title="서해5도 긴급 공습경보 발령",
            is_official=True,
        )
        rec.normalized_payload = cand.model_dump(mode="json")
        session.commit()

    # Settings has alert_channels empty -> triggers UnconfiguredAlertChannelError
    empty_channel_settings = Settings(alert_channels=[])
    service = IncidentEngineService(pg_session_factory, settings=empty_channel_settings)

    batch_res = service.run_once()
    assert batch_res.claimed_count == 1
    assert batch_res.config_blocked_count == 1
    assert batch_res.failed_count == 0

    with pg_session_factory() as session:
        db_rec = session.get(SourceRecord, rec.id)
        assert db_rec is not None
        assert db_rec.link_status == LinkStatus.PENDING
        assert db_rec.claim_generation == 1  # Incremented by claim
        assert db_rec.link_attempt_count == 2  # Strictly preserved (NOT incremented to 3)
        assert "[CONFIG_ERROR]" in (db_rec.link_last_error or "")
        assert db_rec.link_next_retry_at is not None


@pytest.mark.postgres
def test_stale_linking_lock_recovery_increments_attempts_and_quarantines_at_limit(
    pg_session_factory: sessionmaker[Session],
) -> None:
    """Verify recovering a crashed worker's expired lease consumes an attempt and quarantines at limit."""
    now = utc_now()
    past_lease = now - timedelta(seconds=10)

    with pg_session_factory() as session:
        src = Source(
            id="src_stale",
            name="Stale Test",
            url="https://example.gov/feed",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
        )
        session.add(src)

        # Record A: expired lease with attempt 1 -> recovers to PENDING (attempt 2)
        rec_a = SourceRecord(
            source_id="src_stale",
            title="사건 A",
            normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED,
            normalized_payload=_make_candidate(record_id=10, source_id="src_stale").model_dump(mode="json"),
            dedupe_key="dedupe:stale_a",
            claim_generation=1,
            link_attempt_count=1,
            link_status=LinkStatus.LINKING,
            link_locked_until=past_lease,
        )
        # Record B: expired lease with attempt 4 (max 5) -> recovers to FAILED
        rec_b = SourceRecord(
            source_id="src_stale",
            title="사건 B",
            normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED,
            normalized_payload=_make_candidate(record_id=11, source_id="src_stale").model_dump(mode="json"),
            dedupe_key="dedupe:stale_b",
            claim_generation=4,
            link_attempt_count=4,
            link_status=LinkStatus.LINKING,
            link_locked_until=past_lease,
        )
        session.add_all([rec_a, rec_b])
        session.commit()

    service = IncidentEngineService(pg_session_factory)
    recovered = service.recover_stale_locks(now=now)
    assert recovered == 2

    with pg_session_factory() as session:
        db_a = session.get(SourceRecord, rec_a.id)
        assert db_a is not None
        assert db_a.link_status == LinkStatus.PENDING
        assert db_a.link_attempt_count == 2
        assert db_a.link_locked_until is None

        db_b = session.get(SourceRecord, rec_b.id)
        assert db_b is not None
        assert db_b.link_status == LinkStatus.FAILED
        assert db_b.link_attempt_count == 5
        assert db_b.link_locked_until is None


@pytest.mark.postgres
def test_linking_service_atomic_incident_assessment_and_outbox_commit(
    pg_session_factory: sessionmaker[Session],
) -> None:
    """Verify Phase 2 atomically commits Incident, IncidentSource, EventAssessment, and AlertOutbox."""
    with pg_session_factory() as session:
        src = Source(
            id="src_full_official",
            name="Official Ministry",
            url="https://example.gov/feed",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            is_official=True,
        )
        session.add(src)

        rec = SourceRecord(
            source_id="src_full_official",
            title="인천 백령도 일대 공습경보 발령",
            normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED,
            dedupe_key="dedupe:full_atomic",
            claim_generation=0,
            link_attempt_count=0,
            link_status=LinkStatus.PENDING,
        )
        session.add(rec)
        session.flush()

        cand = _make_candidate(
            record_id=rec.id,
            source_id="src_full_official",
            title="인천 백령도 일대 공습경보 발령",
            summary="적 항공기 포착으로 주민 대피령",
            primary_region="백령도",
            incident_type="air_raid",
            is_official=True,
        )
        rec.normalized_payload = cand.model_dump(mode="json")
        session.commit()

    settings = Settings(alert_channels=["telegram_ops"])
    service = IncidentEngineService(pg_session_factory, settings=settings)

    batch_res = service.run_once()
    assert batch_res.claimed_count == 1
    assert batch_res.created_count == 1
    assert batch_res.failed_count == 0

    with pg_session_factory() as session:
        db_rec = session.get(SourceRecord, rec.id)
        assert db_rec is not None
        assert db_rec.link_status == LinkStatus.LINKED
        assert db_rec.link_locked_until is None

        # Verify Incident created
        incidents = list(session.scalars(select(Incident)).all())
        assert len(incidents) == 1
        inc = incidents[0]
        assert inc.severity == SeverityLevel.CRITICAL
        assert inc.verification_status == VerificationStatus.OFFICIAL_CONFIRMED

        # Verify IncidentSource link created
        links = list(session.scalars(select(IncidentSource)).all())
        assert len(links) == 1
        assert links[0].incident_id == inc.id
        assert links[0].source_record_id == db_rec.id

        # Verify EventAssessment created
        assessments = list(session.scalars(select(EventAssessment)).all())
        assert len(assessments) == 1
        assert assessments[0].rule_id == "R001"
        assert assessments[0].action == AssessmentAction.URGENT_ALERT

        # Verify AlertOutbox queued with resolved idempotency key
        outboxes = list(session.scalars(select(AlertOutbox)).all())
        assert len(outboxes) == 1
        assert outboxes[0].channel == "telegram_ops"
        assert "alert:" in outboxes[0].idempotency_key
        assert "initial" in outboxes[0].idempotency_key


# =============================================================================
# 6. TX3 Boundary & Commutativity Unit Tests (Lease Expiry, Tie-breaker, Window)
# =============================================================================


def test_tx3_cas_lease_expiration_boundary_rejection() -> None:
    """Verify that when worker lease expires (locked_until <= now), TX3 CAS operations fail

    and the SourceRecord is not modified, even if no other worker has claimed it yet.
    """
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)

    now = datetime(2026, 11, 1, 12, 0, 0, tzinfo=timezone.utc)
    locked_until = now + timedelta(seconds=30)

    with Session(engine) as session:
        rec = SourceRecord(
            id=10,
            source_id="src_test",
            title="테스트 레코드",
            dedupe_key="dedupe:tx3_1",
            claim_generation=1,
            link_status=LinkStatus.LINKING,
            link_locked_until=locked_until,
            link_attempt_count=0,
        )
        session.add(rec)
        session.commit()

    # Time after lease has expired (locked_until <= now)
    expired_time = locked_until + timedelta(seconds=1)

    with Session(engine) as session:
        # 1. verify_record_lease_and_lock must fail
        assert not verify_record_lease_and_lock(
            session,
            record_id=10,
            expected_generation=1,
            expected_locked_until=locked_until,
            now=expired_time,
        )

        # 2. complete_record_linking_cas must fail
        assert not complete_record_linking_cas(
            session,
            record_id=10,
            expected_generation=1,
            expected_locked_until=locked_until,
            now=expired_time,
        )

        # 3. fail_record_linking_cas must fail
        assert not fail_record_linking_cas(
            session,
            record_id=10,
            expected_generation=1,
            expected_locked_until=locked_until,
            error_message="timeout",
            now=expired_time,
        )

        # 4. retry_record_linking_cas must fail
        assert not retry_record_linking_cas(
            session,
            record_id=10,
            expected_generation=1,
            expected_locked_until=locked_until,
            error_message="retryable",
            next_retry_at=expired_time + timedelta(seconds=10),
            now=expired_time,
        )

        # 5. block_record_linking_config_error_cas must fail
        assert not block_record_linking_config_error_cas(
            session,
            record_id=10,
            expected_generation=1,
            expected_locked_until=locked_until,
            error_message="channel not configured",
            next_retry_at=expired_time + timedelta(seconds=10),
            now=expired_time,
        )

        # Ensure SourceRecord in DB remained completely untouched
        db_rec = session.get(SourceRecord, 10)
        assert db_rec is not None
        assert db_rec.claim_generation == 1
        assert db_rec.link_status == LinkStatus.LINKING
        assert db_rec.link_attempt_count == 0
        assert db_rec.link_locked_until == locked_until


def test_tx3_cas_lease_overtaken_by_new_worker_rejection() -> None:
    """Verify that when a lease expires and is re-claimed by a new worker (generation incremented),

    the previous worker cannot transition record state via any TX3 CAS function.
    """
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)

    now = datetime(2026, 11, 1, 12, 0, 0, tzinfo=timezone.utc)
    old_locked_until = now + timedelta(seconds=30)

    with Session(engine) as session:
        rec = SourceRecord(
            id=20,
            source_id="src_test",
            title="테스트 레코드",
            dedupe_key="dedupe:tx3_2",
            claim_generation=1,
            link_status=LinkStatus.LINKING,
            link_locked_until=old_locked_until,
            link_attempt_count=0,
        )
        session.add(rec)
        session.commit()

    # Simulate new worker claiming the expired lease
    new_locked_until = now + timedelta(seconds=90)
    with Session(engine) as session:
        db_rec = session.get(SourceRecord, 20)
        assert db_rec is not None
        db_rec.claim_generation = 2
        db_rec.link_locked_until = new_locked_until
        session.commit()

    # Old worker tries to commit or fail with old expected generation (1) and old locked_until
    worker1_eval_time = now + timedelta(seconds=35)
    with Session(engine) as session:
        assert not verify_record_lease_and_lock(
            session,
            record_id=20,
            expected_generation=1,
            expected_locked_until=old_locked_until,
            now=worker1_eval_time,
        )
        assert not complete_record_linking_cas(
            session,
            record_id=20,
            expected_generation=1,
            expected_locked_until=old_locked_until,
            now=worker1_eval_time,
        )
        assert not fail_record_linking_cas(
            session,
            record_id=20,
            expected_generation=1,
            expected_locked_until=old_locked_until,
            error_message="stale failure",
            now=worker1_eval_time,
        )
        assert not retry_record_linking_cas(
            session,
            record_id=20,
            expected_generation=1,
            expected_locked_until=old_locked_until,
            error_message="stale retry",
            next_retry_at=worker1_eval_time + timedelta(seconds=10),
            now=worker1_eval_time,
        )
        assert not block_record_linking_config_error_cas(
            session,
            record_id=20,
            expected_generation=1,
            expected_locked_until=old_locked_until,
            error_message="stale config error",
            next_retry_at=worker1_eval_time + timedelta(seconds=10),
            now=worker1_eval_time,
        )

        # Database state retains the new worker's ownership
        db_rec = session.get(SourceRecord, 20)
        assert db_rec is not None
        assert db_rec.claim_generation == 2
        assert db_rec.link_status == LinkStatus.LINKING
        assert db_rec.link_locked_until == new_locked_until


def test_deterministic_representative_title_and_summary_tie_breaker() -> None:
    """Verify deterministic tie-breaker ensures arrival-order commutativity and ACTIVE lifecycle status."""
    now = datetime(2026, 11, 1, 12, 0, 0, tzinfo=timezone.utc)

    class _MockSession:
        def __init__(self, incident: Incident) -> None:
            self._incident = incident

        def get(self, model: Any, ident: Any, with_for_update: bool = False) -> Incident:
            return self._incident

        def add(self, obj: Any) -> None:
            pass

        def flush(self) -> None:
            pass

    # Part 1: Candidates with different titles
    cand_a = _make_candidate(
        record_id=2,
        title="[속보 A] 서해상 발사체",
        summary="요약 A",
        observed_at=now,
    )
    cand_b = _make_candidate(
        record_id=3,
        title="[상세 속보 B] 서해상 미사일 3발 발사",
        summary="요약 B (상세 내용 포함)",
        observed_at=now,
    )

    inc1 = Incident(
        id=1,
        representative_title="[초기 속보]",
        summary="초기 요약",
        incident_type="missile",
        region="인천",
        first_observed_at=now,
        last_observed_at=now,
        status=IncidentStatus.ACTIVE,
        created_at=now,
        updated_at=now,
    )
    s1 = _MockSession(inc1)
    link_record_to_incident(s1, incident_id=1, candidate=cand_a, link_reason="link1")  # type: ignore[arg-type]
    link_record_to_incident(s1, incident_id=1, candidate=cand_b, link_reason="link2")  # type: ignore[arg-type]

    inc2 = Incident(
        id=2,
        representative_title="[초기 속보]",
        summary="초기 요약",
        incident_type="missile",
        region="인천",
        first_observed_at=now,
        last_observed_at=now,
        status=IncidentStatus.ACTIVE,
        created_at=now,
        updated_at=now,
    )
    s2 = _MockSession(inc2)
    link_record_to_incident(s2, incident_id=2, candidate=cand_b, link_reason="link2")  # type: ignore[arg-type]
    link_record_to_incident(s2, incident_id=2, candidate=cand_a, link_reason="link1")  # type: ignore[arg-type]

    # Both processing orders must yield the exact same representative title and summary
    assert inc1.representative_title == inc2.representative_title == "[상세 속보 B] 서해상 미사일 3발 발사"
    assert inc1.summary == inc2.summary == "요약 B (상세 내용 포함)"
    assert inc1.status == inc2.status == IncidentStatus.ACTIVE

    # Part 2 (P2): Candidates with SAME title, same observed_at, but DIFFERENT summaries
    # Order independence must hold for summary as well!
    cand_same_title_1 = _make_candidate(
        record_id=10,
        title="[속보] 동해상 탄도미사일 발사",
        summary="1차 요약: 군 당국 탄도미사일 발사 포착",
        observed_at=now,
    )
    cand_same_title_2 = _make_candidate(
        record_id=11,
        title="[속보] 동해상 탄도미사일 발사",
        summary="2차 상세 요약: 고각 발사 추정, 비행거리 및 고도 정밀 분석 중 (추가 정보)",
        observed_at=now,
    )

    inc3 = Incident(
        id=3,
        representative_title="[기존 속보]",
        summary="기존 요약",
        incident_type="missile",
        region="강원",
        first_observed_at=now,
        last_observed_at=now,
        status=IncidentStatus.ACTIVE,
        created_at=now,
        updated_at=now,
    )
    s3 = _MockSession(inc3)
    link_record_to_incident(s3, incident_id=3, candidate=cand_same_title_1, link_reason="link1")  # type: ignore[arg-type]
    link_record_to_incident(s3, incident_id=3, candidate=cand_same_title_2, link_reason="link2")  # type: ignore[arg-type]

    inc4 = Incident(
        id=4,
        representative_title="[기존 속보]",
        summary="기존 요약",
        incident_type="missile",
        region="강원",
        first_observed_at=now,
        last_observed_at=now,
        status=IncidentStatus.ACTIVE,
        created_at=now,
        updated_at=now,
    )
    s4 = _MockSession(inc4)
    link_record_to_incident(s4, incident_id=4, candidate=cand_same_title_2, link_reason="link2")  # type: ignore[arg-type]
    link_record_to_incident(s4, incident_id=4, candidate=cand_same_title_1, link_reason="link1")  # type: ignore[arg-type]

    # Both sequences (1 -> 2 and 2 -> 1) must yield the exact same winner summary
    assert inc3.representative_title == inc4.representative_title == "[속보] 동해상 탄도미사일 발사"
    assert (
        inc3.summary
        == inc4.summary
        == "2차 상세 요약: 고각 발사 추정, 비행거리 및 고도 정밀 분석 중 (추가 정보)"
    )
    assert inc3.status == inc4.status == IncidentStatus.ACTIVE


def test_fetch_open_incidents_in_window_strict_event_time_filtering() -> None:
    """Verify fetch_open_incidents_in_window strictly matches IncidentLinker policy:

    Incidents with distant event_times are excluded even if observed_at overlaps.
    """
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)

    now = datetime(2026, 11, 1, 12, 0, 0, tzinfo=timezone.utc)

    with Session(engine) as session:
        # Incident 1: event_time is 8 hours earlier (04:00), but observed_at overlaps (12:00)
        inc_distant_event = Incident(
            id=1,
            representative_title="8시간 전 도발 사건",
            incident_type="missile",
            region="인천",
            event_time=now - timedelta(hours=8),
            first_observed_at=now,
            last_observed_at=now,
            status=IncidentStatus.ACTIVE,
            created_at=now,
            updated_at=now,
        )
        # Incident 2: event_time is 30 minutes later (12:30), within 2-hour window
        inc_near_event = Incident(
            id=2,
            representative_title="30분 차이 동시 사건",
            incident_type="missile",
            region="인천",
            event_time=now + timedelta(minutes=30),
            first_observed_at=now + timedelta(minutes=30),
            last_observed_at=now + timedelta(minutes=30),
            status=IncidentStatus.ACTIVE,
            created_at=now,
            updated_at=now,
        )
        # Incident 3: event_time is None, but observation bounds overlap
        inc_no_event = Incident(
            id=3,
            representative_title="발생 시각 미상 사건",
            incident_type="missile",
            region="인천",
            event_time=None,
            first_observed_at=now - timedelta(minutes=30),
            last_observed_at=now + timedelta(minutes=30),
            status=IncidentStatus.ACTIVE,
            created_at=now,
            updated_at=now,
        )
        # Incident 4: Inactive incident (resolved) within window
        inc_resolved = Incident(
            id=4,
            representative_title="해제된 사건",
            incident_type="missile",
            region="인천",
            event_time=now,
            first_observed_at=now,
            last_observed_at=now,
            status=IncidentStatus.RESOLVED,
            created_at=now,
            updated_at=now,
        )
        session.add_all([inc_distant_event, inc_near_event, inc_no_event, inc_resolved])
        session.commit()

        # Query 1: Candidate has event_time = 12:00.
        # Strict matching: Incidents with event_time must match on event_time window.
        # inc_distant_event (8h away) MUST NOT be returned!
        # inc_resolved MUST NOT be returned!
        results = fetch_open_incidents_in_window(
            session,
            observed_at=now,
            event_time=now,
            window_hours=2,
        )
        matched_ids = [inc.id for inc in results]
        assert matched_ids == [2, 3]  # Only near_event (2) and no_event (3)

        # Query 2: Candidate has no event_time (event_time=None).
        # Fallback matching: All active incidents within observed_at window are returned.
        results_no_event = fetch_open_incidents_in_window(
            session,
            observed_at=now,
            event_time=None,
            window_hours=2,
        )
        matched_no_event_ids = [inc.id for inc in results_no_event]
        assert set(matched_no_event_ids) == {1, 2, 3}
        assert 4 not in matched_no_event_ids  # RESOLVED is strictly excluded


def test_batch_processing_delay_causes_lease_expiration_rejection() -> None:
    """Verify that processing delays cause lease expiration rejection with freshly resolved timestamps (P1).

    Validates:
    1. Inter-record delay: Record 1 succeeds, but delay before Record 2 expires its lease -> verify fails at start.
    2. Intra-record delay: Record starts with valid lease, but processing delay before TX3 CAS expires lease -> CAS fails.
    """
    # SQLite schema with integer primary keys for autoincrement compatibility
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger):
                col.type = col.type.with_variant(Integer, "sqlite")

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)

    start_time = datetime(2026, 11, 1, 12, 0, 0, tzinfo=timezone.utc)

    with session_factory() as session:
        src = Source(
            id="src_p1_test",
            name="P1 Test",
            url="https://example.com/rss",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            is_official=False,
        )
        cand1 = NormalizedIncidentCandidate(
            record_id=1,
            source_id="src_p1_test",
            title="위기 속보 1",
            summary="요약 1",
            content_text="내용 1",
            incident_type="missile",
            primary_region="인천",
            observed_at=start_time,
        )
        cand2 = NormalizedIncidentCandidate(
            record_id=2,
            source_id="src_p1_test",
            title="위기 속보 2",
            summary="요약 2",
            content_text="내용 2",
            incident_type="missile",
            primary_region="인천",
            observed_at=start_time,
        )
        rec1 = SourceRecord(
            id=1,
            source_id="src_p1_test",
            title="위기 속보 1",
            dedupe_key="p1:rec1",
            normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED,
            normalized_payload=cand1.model_dump(mode="json"),
            link_status=LinkStatus.PENDING,
            claim_generation=0,
            link_attempt_count=0,
        )
        rec2 = SourceRecord(
            id=2,
            source_id="src_p1_test",
            title="위기 속보 2",
            dedupe_key="p1:rec2",
            normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED,
            normalized_payload=cand2.model_dump(mode="json"),
            link_status=LinkStatus.PENDING,
            claim_generation=0,
            link_attempt_count=0,
        )
        session.add_all([src, rec1, rec2])
        session.commit()

    service = IncidentEngineService(session_factory)

    # 1. Inter-record delay test in run_once:
    # Batch claims 2 records with 10s lease timeout (locked_until = 12:00:10).
    # Record 1 processes at 12:00:02 (within lease) -> succeeds.
    # Delay occurs: Record 2 starts at 12:00:15 (> 12:00:10 expiry) -> lease expired, aborted cleanly.
    clock_step = [0]

    def advancing_clock() -> datetime:
        clock_step[0] += 1
        if clock_step[0] <= 4:
            # Claim (1) and Record 1 processing (2-4): time is 12:00:02
            return start_time + timedelta(seconds=2)
        else:
            # Record 2 processing: clock has advanced to 12:00:15
            return start_time + timedelta(seconds=15)

    batch_res = service.run_once(batch_size=10, lock_timeout_sec=10, now=advancing_clock)
    assert batch_res.claimed_count == 2
    assert batch_res.created_count == 1
    assert batch_res.failed_count == 0

    with session_factory() as session:
        db_r1 = session.get(SourceRecord, 1)
        db_r2 = session.get(SourceRecord, 2)
        assert db_r1 is not None and db_r1.link_status == LinkStatus.LINKED
        assert db_r2 is not None and db_r2.link_status == LinkStatus.LINKING  # untouched, aborted safely

    # 2. Intra-record delay test in process_single_record:
    # Reset Record 2
    with session_factory() as session:
        r2 = session.get(SourceRecord, 2)
        assert r2 is not None
        r2.link_status = LinkStatus.PENDING
        r2.link_locked_until = None
        session.commit()

    reclaim_time = start_time + timedelta(seconds=20)
    with session_factory() as session:
        claimed2 = service.claim_batch(session, batch_size=1, lock_timeout_sec=10, now=reclaim_time)
        session.commit()
        assert len(claimed2) == 1

    # Record 2 claimed at 12:00:20 (locked_until = 12:00:30)
    # Start of record processing: time is 12:00:25 (verify passes)
    # Delay during record linking/assessment: time advances to 12:00:35 (> 12:00:30)
    # When TX3 complete CAS runs, fresh clock detects expiration and raises FencingTokenLostError
    intra_calls = [0]

    def intra_delay_clock() -> datetime:
        intra_calls[0] += 1
        if intra_calls[0] == 1:
            # Step 1: verify_record_lease_and_lock at record start
            return start_time + timedelta(seconds=25)
        else:
            # Step 11: complete_record_linking_cas after heavy computation
            return start_time + timedelta(seconds=35)

    with pytest.raises(FencingTokenLostError, match="lease overtaken or expired"):
        with session_factory() as session:
            service.process_single_record(session, claimed2[0], now=intra_delay_clock)


# =============================================================================
# B''-6: report_kind-aware severity / verification and alert dispatch regression
# =============================================================================
def _bdp6_source(source_id: str, *, is_official: bool = False) -> Source:
    return Source(
        id=source_id,
        name=source_id,
        url=f"http://{source_id}.example.com",
        source_type=SourceType.RSS,
        parser_type=ParserType.RSS_ATOM,
        is_official=is_official,
    )


def _bdp6_candidate(
    record_id: int,
    source_id: str,
    title: str,
    body: str,
    *,
    minutes: int = 0,
    is_official: bool = False,
) -> NormalizedIncidentCandidate:
    """Build a candidate through the real normalizer so report_kind classification is exercised."""
    from types import SimpleNamespace

    from war_alarm.pipeline.normalizer import RecordNormalizer

    base = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
    ts = base + timedelta(minutes=minutes)
    raw = SimpleNamespace(
        id=record_id,
        source_id=source_id,
        title=title,
        body_or_summary=body,
        published_at=ts,
        observed_at=ts,
        event_time=ts,
        url=f"https://example.com/{record_id}",
    )
    candidate = RecordNormalizer().normalize(raw, now=ts)
    return candidate.model_copy(update={"is_official": is_official})


_BDP6_NOW = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
_BDP6_JCS_EVENT_TITLE = '합참 "北, 동해상으로 탄도미사일 발사"'
_BDP6_JCS_EVENT_BODY = "합참은 북한이 동해상으로 탄도미사일을 발사했다고 밝혔다."


def test_b_double_prime_6_official_reaction_only_incident_never_alerts() -> None:
    """B''-6 #1: a lone official-feed *reaction* article whose body mentions '탄도미사일 발사'
    must produce R008 / OPERATOR_REVIEW and dispatch neither URGENT nor STANDARD alert.
    """
    evaluator = RuleEvaluator()
    reaction = _bdp6_candidate(
        1,
        "src_mnd",
        '국방부 "北 도발 강력 규탄"…단호 대응 천명',
        "국방부는 북한의 탄도미사일 발사를 강력히 규탄한다고 밝혔다.",
        is_official=True,
    )
    assert reaction.report_kind == "reaction"

    decision = evaluator.evaluate(
        1, [reaction], {"src_mnd": _bdp6_source("src_mnd", is_official=True)}, now=_BDP6_NOW
    )

    assert decision.rule_id == "R008"
    assert decision.action == AssessmentAction.OPERATOR_REVIEW
    assert decision.action not in (AssessmentAction.URGENT_ALERT, AssessmentAction.STANDARD_ALERT)
    assert decision.matched_conditions["event_records_count"] == 0
    assert decision.matched_conditions["uncollected_event_check_required"] is True
    # The '탄도미사일 발사' wording in the body still drives the severity high-water mark,
    # which is exactly why the operator must be asked to check for an uncollected event article.
    assert decision.severity in (SeverityLevel.CRITICAL, SeverityLevel.HIGH)

    # No alert is enqueued for OPERATOR_REVIEW: there is no escalation token to key an outbox row on.
    assert compute_escalation_identifier(None, None, None, decision) is None


def test_b_double_prime_6_reaction_records_excluded_from_multi_source_verification() -> None:
    """B''-6 #2: one event article plus three same-incident reaction articles from three other
    sources alerts once, and the reaction articles never count toward multi-source verification.
    """
    evaluator = RuleEvaluator()
    sources = {
        "src_a": _bdp6_source("src_a"),
        "src_b": _bdp6_source("src_b"),
        "src_c": _bdp6_source("src_c"),
        "src_jcs": _bdp6_source("src_jcs", is_official=True),
    }
    reactions = [
        _bdp6_candidate(11, "src_b", '美국무부 "北 탄도미사일 발사 규탄"', "미 국무부는 규탄했다.", minutes=10),
        _bdp6_candidate(12, "src_c", '日방위상 "北 탄도미사일 발사 비난"', "일본 방위상은 비난했다.", minutes=20),
        _bdp6_candidate(13, "src_jcs", '국방부 "北 도발 강력 규탄"…단호 대응 천명', "국방부는 규탄한다고 밝혔다.", minutes=30),
    ]
    assert [r.report_kind for r in reactions] == ["reaction", "reaction", "reaction"]

    # (a) 1 non-official event record + 3 reaction records from 3 DISTINCT other sources.
    #     Verification is computed over event records only -> SINGLE_SOURCE, so R005 / LOG_ONLY.
    event_unofficial = _bdp6_candidate(10, "src_a", _BDP6_JCS_EVENT_TITLE, _BDP6_JCS_EVENT_BODY)
    assert event_unofficial.report_kind == "event"
    mixed = evaluator.evaluate(2, [event_unofficial, *reactions], sources, now=_BDP6_NOW)
    assert mixed.matched_conditions["linked_records_count"] == 4
    assert mixed.matched_conditions["event_records_count"] == 1
    assert mixed.verification_status == VerificationStatus.SINGLE_SOURCE
    assert mixed.verification_status != VerificationStatus.MULTI_SOURCE_CONFIRMED
    assert mixed.rule_id == "R005"
    assert mixed.action == AssessmentAction.LOG_ONLY

    # (b) Control: if the same three reaction records were counted as events, the 4 distinct
    #     sources WOULD have reached multi-source confirmation. This is what B''-6 prevents.
    all_as_event = [c.model_copy(update={"report_kind": "event"}) for c in [event_unofficial, *reactions]]
    control = evaluator.evaluate(2, all_as_event, sources, now=_BDP6_NOW)
    assert control.verification_status == VerificationStatus.MULTI_SOURCE_CONFIRMED
    assert control.action == AssessmentAction.URGENT_ALERT

    # (c) Alert-once: the official event article alerts on its first assessment, and re-assessing
    #     the same incident after the three reaction articles arrive adds no second alert.
    event_official = _bdp6_candidate(
        20, "src_jcs", _BDP6_JCS_EVENT_TITLE, _BDP6_JCS_EVENT_BODY, is_official=True
    )
    first = evaluator.evaluate(3, [event_official], sources, now=_BDP6_NOW)
    assert first.action == AssessmentAction.URGENT_ALERT
    assert first.verification_status == VerificationStatus.OFFICIAL_CONFIRMED
    assert compute_escalation_identifier(None, None, None, first) == "initial"

    second = evaluator.evaluate(3, [event_official, *reactions], sources, now=_BDP6_NOW)
    assert second.matched_conditions["event_records_count"] == 1
    assert second.severity == first.severity
    assert second.verification_status == first.verification_status
    assert second.action == first.action
    assert (
        compute_escalation_identifier(
            first.severity, first.verification_status, first.action, second
        )
        is None
    ), "reaction follow-ups must not re-trigger an alert"


def test_b_double_prime_6_event_headline_with_trailing_condemnation_still_alerts() -> None:
    """B''-6 #3: '北, 동해상으로 탄도미사일 발사…정부 "강력 규탄"' is an EVENT article
    (the main clause reports the launch), so it alerts normally instead of falling to R008.
    """
    evaluator = RuleEvaluator()
    candidate = _bdp6_candidate(
        30,
        "src_jcs",
        '北, 동해상으로 탄도미사일 발사…정부 "강력 규탄"',
        "북한이 동해상으로 탄도미사일을 발사했다. 정부는 강력히 규탄했다.",
        is_official=True,
    )
    assert candidate.report_kind == "event", "trailing reaction clause must not override the main clause"
    assert candidate.primary_region == "동해"

    decision = evaluator.evaluate(
        4, [candidate], {"src_jcs": _bdp6_source("src_jcs", is_official=True)}, now=_BDP6_NOW
    )
    assert decision.matched_conditions["event_records_count"] == 1
    assert decision.rule_id == "R001"
    assert decision.action == AssessmentAction.URGENT_ALERT
    assert decision.severity == SeverityLevel.CRITICAL
    assert decision.verification_status == VerificationStatus.OFFICIAL_CONFIRMED
    assert compute_escalation_identifier(None, None, None, decision) == "initial"


def test_b_double_prime_6_operator_review_has_no_outbox_dispatch_path() -> None:
    """B''-6: document the current dispatch reality — OPERATOR_REVIEW reaches no outbox row.

    `IncidentEngineService` only builds `AlertOutboxItemInput`s when
    `compute_escalation_identifier` returns a token, and that function returns None for every
    action other than URGENT_ALERT / STANDARD_ALERT. The notifier layer itself is ready
    (`operator_review` has a rendered label), so the gap is purely in the escalation gate.
    """
    decision = AssessmentDecision(
        incident_id=99,
        rule_id="R008",
        rule_version="T05-matrix:v1",
        verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
        severity=SeverityLevel.CRITICAL,
        action=AssessmentAction.OPERATOR_REVIEW,
        decision_reason="[R008] 사건 기사 미수집 가능성, 확인 필요",
        matched_conditions={"event_records_count": 0},
        assessed_at=_BDP6_NOW,
    )

    # No prior assessment, and every prior-state combination: still no token, so no outbox row.
    assert compute_escalation_identifier(None, None, None, decision) is None
    assert compute_escalation_identifier(
        SeverityLevel.CAUTION, VerificationStatus.SINGLE_SOURCE, AssessmentAction.LOG_ONLY, decision
    ) is None
    assert compute_escalation_identifier(
        SeverityLevel.CRITICAL,
        VerificationStatus.OFFICIAL_CONFIRMED,
        AssessmentAction.URGENT_ALERT,
        decision,
    ) is None

    # The notifier can already render this action, which is why only the gate needs changing.
    from war_alarm.notifier.base import _ACTION_LABELS

    assert _ACTION_LABELS[AssessmentAction.OPERATOR_REVIEW.value] == "운영자 검토 요청"

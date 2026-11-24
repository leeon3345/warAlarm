"""Deterministic overlay combining AI batch classifications with Gazetteer & safety-net gates (T14-2, T18)."""

from __future__ import annotations

import re
from typing import Any

from war_alarm.domain.enums import SeverityLevel
from war_alarm.engine.rules import evaluate_record_severity
from war_alarm.pipeline.base import NormalizedIncidentCandidate
from war_alarm.pipeline.classifier.base import (
    CLASSIFIER_ALLOWED_INCIDENT_TYPES,
    ArticleClassificationResult,
)
from war_alarm.pipeline.normalizer import (
    MAP_ELIGIBLE_INCIDENT_TYPES,
    RecordNormalizer,
    _NON_CYBER_LEAK_EXCLUSION_RE,
    evaluate_map_eligibility,
    is_historical_or_memorial_article,
    is_individual_accident_or_routine_inspection,
    is_non_security_lifestyle_article,
    strip_figurative_crisis_metaphors,
)

_ACTIVE_LOCATION_ROLES: frozenset[str] = frozenset({"occurred_at", "targeted", "affected"})
_DETERMINISTIC_HARD_SKIPS: frozenset[str] = frozenset(
    {
        "digest_article",
        "stale_article",
        "published_at_missing",
        "historical_event",
        "non_security_lifestyle",
        "individual_accident",
    }
)

_PRIORITY_1_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "air_raid",
        "missile",
        "satellite_launch",
        "evacuation",
        "border_clash",
        "nuclear_cbrn",
        "force_protection",
        "cyber_attack",
        "major_fire",
        "disease_outbreak",
        "market_shock",
    }
)

_AMBIGUOUS_CRISIS_OR_SECURITY_CUE_RE = re.compile(
    r"(?:"
    r"북한|北|북,|합참|합동참모본부|국방부|주한미군|미군|유엔사|안보|군사|미사일|발사체|탄도|순항|방사포|포격|공습|사이렌|경계경보|대피령|대피|방공호"
    r"|핵실험|방사능|화생방|정찰위성|오물풍선|쓰레기풍선|전파\s*교란|gps\s*교란|침범|경고사격|무인기|드론|잠수함|교전|도발|격추|요격|피격|폭격"
    r"|해킹|사이버|랜섬웨어|디도스|악성코드|개인정보\s*유출|개인정보유출|정보\s*유출|정보유출|데이터\s*유출|데이터유출|고객정보\s*유출"
    r"|침해\s*사고|침해사고|보안\s*사고|보안사고|전산망|전산\s*마비|전산마비|시스템\s*마비|서버\s*마비|먹통|계정\s*탈취|라자루스|김수키|안다리엘|개보위|개인정보보호위"
    r"|감염병|전염병|팬데믹|조류인플루엔자|콜레라|에볼라|엠폭스|검역\s*강화|공중보건\s*비상"
    r"|금융위기|금융시장\s*충격|서킷브레이커|유동성\s*스왑|통화\s*스왑|호르무즈|홍해|대만해협|남중국해|유가\s*급등|외환위기|뱅크런"
    r"|대형\s*화재|대형화재|산불|화재\s*대응|산불\s*대응|가스\s*폭발|화학물질\s*유출|지진|지진해일|쓰나미|태풍|호우|홍수|산사태|대설|폭염\s*경보|한파\s*경보|강풍\s*경보|긴급재난문자"
    r"|\bkn-\d{1,3}\b|\b(?:srbm|mrbm|irbm|slbm|icbm)\b"
    r"|\b(?:dprk|north\s+korea|pyongyang|usfk|missile|ballistic|artillery|shelling|air\s+raid|siren|evacuation|fpcon|nuclear|cbrn|drone|incursion|submarine|intercept"
    r"|cyber|cyberattack|hack|hacked|ransomware|zero-day|data\s+breach|credential\s+theft|ddos|outage|lazarus|kimsuky|andariel"
    r"|outbreak|pandemic|avian\s+influenza|cholera|ebola|quarantine"
    r"|liquidity\s+swap|circuit\s+breaker|market\s+shock|hormuz|red\s+sea|taiwan\s+strait"
    r"|earthquake|tsunami|typhoon|wildfire|explosion|chemical\s+leak)\b"
    r")",
    re.IGNORECASE,
)


def has_ambiguous_crisis_or_security_cue(candidate: NormalizedIncidentCandidate) -> bool:
    """Return True if a candidate contains at least one security, cyber, disaster, macro-shock, or epidemic signal."""
    if candidate.keywords:
        return True
    raw_text = f"{candidate.title}\n{candidate.summary or candidate.content_text or ''}"
    sanitized = strip_figurative_crisis_metaphors(_NON_CYBER_LEAK_EXCLUSION_RE.sub(" ", raw_text))
    return _AMBIGUOUS_CRISIS_OR_SECURITY_CUE_RE.search(sanitized) is not None


def classify_candidate_priority(candidate: NormalizedIncidentCandidate) -> int:
    """Classify candidate into LLM quota routing tiers (T18 Step 2).

    Returns:
        0: Skip LLM completely (hard exclusions, lifestyle/sports/gossip/politics, or general_alert with no security/crisis cue).
        1: Priority 1 (Mandatory Dual-Check): HIGH/CRITICAL candidates, map_eligible=True candidates, active security/cyber/disaster events,
           or ambiguous general_alert articles containing security/cyber/disaster cues.
        2: Priority 2 (Residual Quota): lower-priority CAUTION/INFO/LOW candidates (e.g. reaction/analysis commentary or routine weather advisories).
    """
    if candidate.is_digest:
        return 0
    if candidate.report_kind == "correction":
        return 0  # T19 Step 4: deterministic correction notices never spend LLM quota
    if candidate.map_exclusion_reason in _DETERMINISTIC_HARD_SKIPS:
        return 0

    body_text = candidate.summary if candidate.summary is not None else candidate.content_text
    if (
        is_historical_or_memorial_article(candidate.title, body_text)
        or is_non_security_lifestyle_article(candidate.title, body_text)
        or is_individual_accident_or_routine_inspection(candidate.title, body_text)
    ):
        return 0

    if candidate.incident_type == "general_alert":
        if not candidate.is_official and not has_ambiguous_crisis_or_security_cue(candidate):
            return 0
        return 1 if has_ambiguous_crisis_or_security_cue(candidate) else 2

    if candidate.map_eligible:
        return 1

    rule_sev, _, _ = evaluate_record_severity(
        candidate.content_text,
        base_incident_type=candidate.incident_type,
        source_id=candidate.source_id,
        regions=candidate.regions,
    )
    if rule_sev in (SeverityLevel.CRITICAL, SeverityLevel.HIGH):
        return 1

    if candidate.incident_type in _PRIORITY_1_EVENT_TYPES and candidate.report_kind == "event":
        return 1

    return 2


def should_classify_candidate(candidate: NormalizedIncidentCandidate) -> bool:
    """Return True if candidate warrants LLM semantic classification (saves 70%+ free quota on non-security & hard skips)."""
    return classify_candidate_priority(candidate) > 0


def mark_unverified_ai_fallback(candidate: NormalizedIncidentCandidate) -> NormalizedIncidentCandidate:
    """Flag a Priority-1 candidate with `needs_ai_review=True` when LLM verification was unavailable (429/outage)."""
    if candidate.ai_classification is not None:
        return candidate
    if classify_candidate_priority(candidate) == 1:
        return candidate.model_copy(update={"needs_ai_review": True})
    return candidate


def _resolve_verified_region(
    event_location: str | None,
    *,
    incident_type: str,
) -> str | None:
    """Ground an AI-proposed location strictly against Korea-theater and global strategic gazetteers."""
    if not event_location:
        return None
    cleaned = " ".join(str(event_location).split()).strip()
    if not cleaned:
        return None

    from war_alarm.domain.coordinates import get_gazetteer_entry

    entry = get_gazetteer_entry(cleaned)
    if entry is not None:
        return entry.name

    primary, _ = RecordNormalizer._extract_regions(cleaned, incident_type=incident_type)
    return primary


def build_ai_classification_audit_payload(
    ai_result: ArticleClassificationResult,
) -> dict[str, Any]:
    """Build compact explainable AI audit metadata persisted inside `normalized_payload`."""
    return {
        "provider": ai_result.provider,
        "model": ai_result.model,
        "prompt_version": ai_result.prompt_version,
        "cached": ai_result.cached,
        "is_active_risk": ai_result.is_active_risk,
        "exclude_reason": ai_result.exclude_reason,
        "report_kind": ai_result.report_kind,
        "risk_domain": ai_result.risk_domain,
        "incident_type": ai_result.incident_type,
        "theater": ai_result.theater,
        "event_location": ai_result.event_location,
        "location_role": ai_result.location_role,
        "severity_hint": ai_result.severity_hint,
        "market_relevance": ai_result.market_relevance,
        "affected_sectors": list(ai_result.affected_sectors),
        "reason_ko": ai_result.reason_ko,
    }


def apply_ai_classification(
    candidate: NormalizedIncidentCandidate,
    ai_result: ArticleClassificationResult,
    *,
    max_article_age_hours: int | None = None,
    check_age_gate: bool = True,
) -> NormalizedIncidentCandidate:
    """Overlay structured LLM results onto a normalized candidate while enforcing Gazetteer & hard safety nets."""
    audit_payload = build_ai_classification_audit_payload(ai_result)

    # Preserve deterministic hard skips (digest, stale, missing published_at, explicit historical/lifestyle)
    if (
        candidate.is_digest
        or candidate.report_kind == "correction"
        or candidate.map_exclusion_reason in _DETERMINISTIC_HARD_SKIPS
    ):
        return candidate.model_copy(
            update={
                "risk_domain": ai_result.risk_domain,
                "theater": ai_result.theater,
                "ai_classification": audit_payload,
                "needs_ai_review": False,
            }
        )

    if not ai_result.is_active_risk or ai_result.risk_domain == "irrelevant" or ai_result.exclude_reason != "none":
        # T19 Step 5: the LLM is a second opinion, not a veto. When the deterministic rules treat the record as an
        # actual EVENT and already rate it HIGH/CRITICAL (the hard exclusions - historical/lifestyle/stale/digest - are
        # applied inside evaluate_record_severity), keep the rule verdict and record the disagreement for operators.
        # Records the rules themselves classify as reaction/analysis/other are not "events": there the LLM and the rules
        # agree it is not an occurrence, so the LLM exclusion stands.
        rule_severity, _terms, _reason = evaluate_record_severity(
            candidate.content_text,
            base_incident_type=candidate.incident_type,
            source_id=candidate.source_id,
            regions=candidate.regions,
        )
        if candidate.report_kind == "event" and rule_severity in (SeverityLevel.CRITICAL, SeverityLevel.HIGH):
            return candidate.model_copy(
                update={
                    "ai_classification": {**audit_payload, "ai_dissent": True},
                    "needs_ai_review": True,
                }
            )
        exclude_reason = ai_result.exclude_reason if ai_result.exclude_reason != "none" else "non_risk"
        eligible, exclusion = evaluate_map_eligibility(
            incident_type="general_alert",
            primary_region=None,
            dateline_location=candidate.dateline_location,
            location_role="none",
            report_kind="other",
            is_digest=candidate.is_digest,
            ai_exclude_reason=exclude_reason,
            published_at=candidate.published_at,
            event_time=candidate.event_time,
            observed_at=candidate.observed_at,
            max_article_age_hours=max_article_age_hours,
            check_age_gate=check_age_gate,
        )
        return candidate.model_copy(
            update={
                "incident_type": "general_alert",
                "report_kind": "other",
                "location_role": "none",
                "primary_region": None,
                "regions": [],
                "risk_domain": "irrelevant",
                "theater": ai_result.theater,
                "ai_classification": audit_payload,
                "needs_ai_review": False,
                "map_eligible": eligible,
                "map_exclusion_reason": exclusion,
            }
        )

    resolved_type = candidate.incident_type
    if (
        ai_result.incident_type != "general_alert"
        and ai_result.incident_type in CLASSIFIER_ALLOWED_INCIDENT_TYPES
        and not (
            ai_result.severity_hint == "info"
            and candidate.incident_type == "general_alert"
            and ai_result.incident_type in MAP_ELIGIBLE_INCIDENT_TYPES
        )
    ):
        resolved_type = ai_result.incident_type

    resolved_role = ai_result.location_role
    resolved_report_kind = ai_result.report_kind
    resolved_primary_region = candidate.primary_region
    resolved_regions = list(candidate.regions)
    candidate_has_active_role = bool(candidate.primary_region) and (
        candidate.location_role in _ACTIVE_LOCATION_ROLES
    )

    if resolved_role == "none":
        resolved_primary_region = None
    elif resolved_role in _ACTIVE_LOCATION_ROLES:
        verified_region = _resolve_verified_region(
            ai_result.event_location,
            incident_type=resolved_type,
        )
        if verified_region is not None:
            resolved_primary_region = verified_region
            if verified_region in resolved_regions:
                resolved_regions.remove(verified_region)
            resolved_regions.insert(0, verified_region)
        elif (
            resolved_primary_region is None
            and candidate.incident_type == "general_alert"
            and resolved_type in MAP_ELIGIBLE_INCIDENT_TYPES
        ):
            fallback_reg, fallback_regs = RecordNormalizer._extract_regions(
                candidate.content_text,
                incident_type=resolved_type,
            )
            if fallback_reg is not None:
                resolved_primary_region = fallback_reg
                resolved_regions = fallback_regs
        elif not candidate_has_active_role:
            # Never promote a non-active/background mention (e.g. 'mentioned') when AI event_location fails Gazetteer validation.
            if ai_result.event_location:
                resolved_primary_region = None
                resolved_role = "none"
            elif candidate.location_role == "mentioned":
                resolved_role = "mentioned"
            else:
                resolved_primary_region = None
                resolved_role = "none"

    eligible, exclusion = evaluate_map_eligibility(
        incident_type=resolved_type,
        primary_region=resolved_primary_region,
        dateline_location=candidate.dateline_location,
        location_role=resolved_role,
        report_kind=resolved_report_kind,
        is_digest=candidate.is_digest,
        published_at=candidate.published_at,
        event_time=candidate.event_time,
        observed_at=candidate.observed_at,
        max_article_age_hours=max_article_age_hours,
        check_age_gate=check_age_gate,
    )
    return candidate.model_copy(
        update={
            "incident_type": resolved_type,
            "report_kind": resolved_report_kind,
            "location_role": resolved_role,
            "primary_region": resolved_primary_region,
            "regions": resolved_regions,
            "risk_domain": ai_result.risk_domain,
            "theater": ai_result.theater,
            "ai_classification": audit_payload,
            "needs_ai_review": False,
            "map_eligible": eligible,
            "map_exclusion_reason": exclusion,
        }
    )

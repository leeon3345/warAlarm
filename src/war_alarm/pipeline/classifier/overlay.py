"""Deterministic overlay combining AI batch classifications with Gazetteer & safety-net gates (T14-2)."""

from __future__ import annotations

from typing import Any

from war_alarm.pipeline.base import NormalizedIncidentCandidate
from war_alarm.pipeline.classifier.base import (
    CLASSIFIER_ALLOWED_INCIDENT_TYPES,
    ArticleClassificationResult,
)
from war_alarm.pipeline.normalizer import (
    MAP_ELIGIBLE_INCIDENT_TYPES,
    RecordNormalizer,
    evaluate_map_eligibility,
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


def should_classify_candidate(candidate: NormalizedIncidentCandidate) -> bool:
    """Return True if candidate warrants LLM semantic classification (saves free quota on hard skips)."""
    if candidate.is_digest:
        return False
    if candidate.map_exclusion_reason in _DETERMINISTIC_HARD_SKIPS:
        return False
    return True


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
    if candidate.is_digest or candidate.map_exclusion_reason in _DETERMINISTIC_HARD_SKIPS:
        return candidate.model_copy(
            update={
                "risk_domain": ai_result.risk_domain,
                "theater": ai_result.theater,
                "ai_classification": audit_payload,
            }
        )

    if not ai_result.is_active_risk or ai_result.risk_domain == "irrelevant" or ai_result.exclude_reason != "none":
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
            "map_eligible": eligible,
            "map_exclusion_reason": exclusion,
        }
    )

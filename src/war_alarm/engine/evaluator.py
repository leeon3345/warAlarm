"""3-axis crisis rule evaluator and escalation detector (T05).

Implements Blueprint Section 6.1, 6.2, 6.3 requirements:
- Axis 1: Verification status with independent source filtering (collapsing syndicated articles)
- Axis 2: Incident severity maintaining high-water mark across all linked records
- Axis 3: Action determination via strict rule matrix (R005: LOG_ONLY)
- Deterministic alert escalation tokens preventing duplicate alerts
"""

from __future__ import annotations

from datetime import datetime
import re
from typing import Any

from war_alarm.domain.enums import (
    AssessmentAction,
    SeverityLevel,
    VerificationStatus,
)
from war_alarm.domain.keys import ensure_utc, utc_now
from war_alarm.domain.models import AssessmentDecision
from war_alarm.engine.base import BaseRuleEvaluator
from war_alarm.engine.rules import (
    OUT_OF_THEATER_REASON,
    POLICY_VERSION,
    evaluate_record_severity,
    is_minor_property_or_livestock_fire,
    match_rule_matrix,
)
from war_alarm.pipeline.base import NormalizedIncidentCandidate

_SEVERITY_RANK: dict[SeverityLevel, int] = {
    SeverityLevel.INFO: 1,
    SeverityLevel.LOW: 2,
    SeverityLevel.CAUTION: 3,
    SeverityLevel.HIGH: 4,
    SeverityLevel.CRITICAL: 5,
}

_VERIFICATION_RANK: dict[VerificationStatus, int] = {
    VerificationStatus.UNVERIFIED: 1,
    VerificationStatus.SINGLE_SOURCE: 2,
    VerificationStatus.MULTI_SOURCE_CONFIRMED: 3,
    VerificationStatus.OFFICIAL_CONFIRMED: 4,
}

_NON_RISK_EXCLUSION_REASONS: frozenset[str] = frozenset(
    {
        "historical_event",
        "non_security_lifestyle",
        "individual_accident",
        "ai_excluded_historical",
        "ai_excluded_non_risk",
    }
)

_AI_SEVERITY_HINT_CAPPED: dict[str, SeverityLevel] = {
    "info": SeverityLevel.INFO,
    "low": SeverityLevel.LOW,
    "caution": SeverityLevel.CAUTION,
    "high": SeverityLevel.HIGH,
    "critical": SeverityLevel.HIGH,  # Safety ceiling: AI hint alone never mints CRITICAL
}

_EXPANDED_RISK_DOMAINS: frozenset[str] = frozenset(
    {"cyber_security", "finance_macro", "disease_health", "disaster_safety"}
)


_LOCALIZED_STRUCTURE_FIRE_RE = re.compile(
    r"(?:빌라|아파트|주택|단독주택|다세대|원룸|고시원|오피스텔|모텔|호텔|상가|식당|가게|점포|창고|차량|트럭|버스)"
)
_FIRE_ESCALATION_TO_HIGH_RE = re.compile(
    r"(?:대응\s*[23]단계|대피령|주민\s*대피|주민대피|사망|숨져|숨졌|산불|산림청|정전|단전|단수|통신\s*마비|대형\s*물류|공장\s*전소)"
)


def _is_localized_building_fire_without_escalation(rec: NormalizedIncidentCandidate) -> bool:
    """Return True for localized structure fires that should remain CAUTION unless wide escalation occurs."""
    ai_cls = getattr(rec, "ai_classification", None)
    ai_type = ai_cls.get("incident_type") if isinstance(ai_cls, dict) else None
    if getattr(rec, "incident_type", None) != "major_fire" and ai_type != "major_fire":
        return False
    text = getattr(rec, "content_text", "") or ""
    if not text:
        return False
    return (
        _LOCALIZED_STRUCTURE_FIRE_RE.search(text) is not None
        and _FIRE_ESCALATION_TO_HIGH_RE.search(text) is None
    )


def _is_non_risk_excluded(rec: NormalizedIncidentCandidate) -> bool:
    from war_alarm.pipeline.normalizer import is_non_security_lifestyle_article

    if getattr(rec, "map_exclusion_reason", None) in _NON_RISK_EXCLUSION_REASONS:
        return True
    if is_non_security_lifestyle_article(getattr(rec, "title", None), getattr(rec, "summary", None)):
        return True
    ai_cls = getattr(rec, "ai_classification", None)
    # A recorded AI dissent (rule HIGH/CRITICAL vs. LLM "not a risk") is NOT an exclusion (T19 Step 5).
    return isinstance(ai_cls, dict) and ai_cls.get("is_active_risk") is False and not ai_cls.get("ai_dissent")


def _is_ai_dissent(rec: NormalizedIncidentCandidate) -> bool:
    ai_cls = getattr(rec, "ai_classification", None)
    return isinstance(ai_cls, dict) and bool(ai_cls.get("ai_dissent"))


def _extract_primary_ai_metadata(
    records: list[NormalizedIncidentCandidate],
) -> dict[str, Any]:
    """Extract compact AI audit fields from linked candidates for rule matched_conditions."""
    chosen_rec: NormalizedIncidentCandidate | None = None
    chosen_ai: dict[str, Any] | None = None
    for rec in reversed(records):
        ai_cls = getattr(rec, "ai_classification", None)
        if not isinstance(ai_cls, dict):
            continue
        if chosen_ai is None or ai_cls.get("is_active_risk") is True:
            chosen_rec = rec
            chosen_ai = ai_cls
            if ai_cls.get("is_active_risk") is True:
                break
    if chosen_ai is None or chosen_rec is None:
        return {}
    return {
        "ai_provider": chosen_ai.get("provider"),
        "ai_model": chosen_ai.get("model"),
        "ai_prompt_version": chosen_ai.get("prompt_version"),
        "ai_is_active_risk": chosen_ai.get("is_active_risk"),
        "ai_exclude_reason": chosen_ai.get("exclude_reason"),
        "ai_risk_domain": chosen_ai.get("risk_domain") or getattr(chosen_rec, "risk_domain", None),
        "ai_theater": chosen_ai.get("theater") or getattr(chosen_rec, "theater", None),
        "ai_severity_hint": chosen_ai.get("severity_hint"),
        "ai_market_relevance": chosen_ai.get("market_relevance"),
        "ai_affected_sectors": list(chosen_ai.get("affected_sectors") or []),
        "ai_reason_ko": chosen_ai.get("reason_ko"),
    }


class RuleEvaluator(BaseRuleEvaluator):
    """Production-grade deterministic 3-axis rule engine."""

    def evaluate(
        self,
        incident_id: int,
        records: list[NormalizedIncidentCandidate],
        sources: dict[str, Any],
        *,
        prev_severity: SeverityLevel | None = None,
        prev_verification: VerificationStatus | None = None,
        now: datetime | None = None,
    ) -> AssessmentDecision:
        current_time = ensure_utc(now, field_name="now") if now else utc_now()
        assert current_time is not None

        if not records:
            raise ValueError(f"Cannot evaluate incident {incident_id} with empty records list")

        # T13 / A-1: Identify fresh records. Exclude stale articles and missing publication dates.
        stale_reasons = ("stale_article", "published_at_missing")
        fresh_records = [
            r for r in records if getattr(r, "map_exclusion_reason", None) not in stale_reasons
        ]

        # When ALL linked records are stale or missing publication timestamp (including when
        # incident only has reaction/analysis records), suppress crisis alerting entirely (LOG_ONLY).
        if not fresh_records:
            raw_sev, matched_terms, max_reason = self._resolve_high_water_severity(
                records,
                prev_severity=prev_severity,
                include_non_event_fallback=True,
            )
            verification, verification_reasons = self._resolve_verification_status(
                records,
                sources,
                include_non_event_fallback=True,
            )
            reasons = {getattr(r, "map_exclusion_reason", None) for r in records}
            rule_id = "PUBLISHED_AT_MISSING" if reasons == {"published_at_missing"} else "STALE_ARTICLE"
            action = AssessmentAction.LOG_ONLY
            decision_reason = (
                f"[{rule_id}] Article age gate excluded all linked records "
                f"({', '.join(sorted(filter(None, reasons)))}); alerts suppressed without entering R001~R008"
            )
            matched_conditions = {
                "policy_version": POLICY_VERSION,
                "verification_status": verification.value,
                "severity": raw_sev.value,
                "linked_records_count": len(records),
                "fresh_records_count": 0,
                "event_records_count": 0,
                "fresh_event_records_count": 0,
                "age_gate_suppression": True,
                "exclusion_reasons": sorted(filter(None, reasons)),
                "matched_terms": matched_terms,
                "verification_notes": verification_reasons,
            }
            return AssessmentDecision(
                incident_id=incident_id,
                rule_id=rule_id,
                rule_version=POLICY_VERSION,
                verification_status=verification,
                severity=raw_sev,
                action=action,
                decision_reason=decision_reason,
                matched_conditions=matched_conditions,
                assessed_at=current_time,
            )

        active_fresh_records = [r for r in fresh_records if not _is_non_risk_excluded(r)]
        if not active_fresh_records:
            verification, verification_reasons = self._resolve_verification_status(
                fresh_records,
                sources,
                include_non_event_fallback=True,
            )
            ai_meta = _extract_primary_ai_metadata(fresh_records)
            has_ai_excl = any(
                getattr(r, "map_exclusion_reason", None) in ("ai_excluded_historical", "ai_excluded_non_risk")
                or (
                    isinstance(getattr(r, "ai_classification", None), dict)
                    and (getattr(r, "ai_classification", None) or {}).get("is_active_risk") is False
                    and not _is_ai_dissent(r)
                )
                for r in fresh_records
            )
            rule_id = "AI_NON_RISK_EXCLUDED" if has_ai_excl else "NON_RISK_EXCLUDED"
            excl_tokens: set[str] = set()
            is_individual_acc = False
            from war_alarm.pipeline.normalizer import (
                is_individual_accident as _is_ind_acc,
                is_routine_inspection_or_admin as _is_routine_adm,
            )
            for rec in fresh_records:
                excl_val = getattr(rec, "map_exclusion_reason", None)
                if excl_val:
                    excl_tokens.add(str(excl_val))
                ai_cls = getattr(rec, "ai_classification", None)
                ai_excl = ai_cls.get("exclude_reason") if isinstance(ai_cls, dict) else None
                if ai_excl not in (None, "none"):
                    excl_tokens.add(str(ai_excl))
                if not _is_routine_adm(rec.title, rec.summary):
                    if ai_excl == "individual_accident" or _is_ind_acc(rec.title, rec.summary):
                        is_individual_acc = True
            target_sev = SeverityLevel.LOW if is_individual_acc else SeverityLevel.INFO
            excl_list = sorted(excl_tokens) or ["non_risk"]
            ai_note = f" — {ai_meta['ai_reason_ko']}" if ai_meta.get("ai_reason_ko") else ""
            decision_reason = (
                f"[{rule_id}] Excluded non-active risk/historical/lifestyle records "
                f"({', '.join(excl_list)}){ai_note}"
            )
            matched_conditions = {
                "policy_version": POLICY_VERSION,
                "verification_status": verification.value,
                "severity": target_sev.value,
                "linked_records_count": len(records),
                "fresh_records_count": len(fresh_records),
                "event_records_count": 0,
                "fresh_event_records_count": 0,
                "non_risk_excluded": True,
                "exclusion_reasons": excl_list,
                "matched_terms": [],
                "verification_notes": verification_reasons,
                **ai_meta,
            }
            return AssessmentDecision(
                incident_id=incident_id,
                rule_id=rule_id,
                rule_version=POLICY_VERSION,
                verification_status=verification,
                severity=target_sev,
                action=AssessmentAction.LOG_ONLY,
                decision_reason=decision_reason,
                matched_conditions=matched_conditions,
                assessed_at=current_time,
            )

        fresh_event_records = [
            r for r in active_fresh_records if getattr(r, "report_kind", "event") == "event"
        ]

        # B''-6: When an Incident has zero fresh 'event' records (only fresh 'reaction' / 'analysis' records),
        # never dispatch URGENT_ALERT or STANDARD_ALERT.
        if not fresh_event_records:
            raw_sev, matched_terms, max_reason = self._resolve_high_water_severity(
                active_fresh_records,
                prev_severity=prev_severity,
                include_non_event_fallback=True,
            )
            verification, verification_reasons = self._resolve_verification_status(
                active_fresh_records,
                sources,
                include_non_event_fallback=True,
            )
            if raw_sev in (SeverityLevel.CRITICAL, SeverityLevel.HIGH):
                rule_id = "R008"
                action = AssessmentAction.OPERATOR_REVIEW
                decision_reason = (
                    f"[{rule_id}] 사건 기사 미수집 가능성, 확인 필요 "
                    f"(reaction/analysis 단독 수신, URGENT/STANDARD 발송 보류; Max Severity: {raw_sev.value} due to {max_reason})"
                )
            else:
                rule_id = "R005"
                action = AssessmentAction.LOG_ONLY
                decision_reason = (
                    f"[{rule_id}] Non-event reaction/analysis record logged only "
                    f"(Max Severity: {raw_sev.value} due to {max_reason})"
                )

            ai_meta = _extract_primary_ai_metadata(active_fresh_records)
            matched_conditions = {
                "policy_version": POLICY_VERSION,
                "verification_status": verification.value,
                "severity": raw_sev.value,
                "linked_records_count": len(records),
                "fresh_records_count": len(fresh_records),
                "event_records_count": 0,
                "uncollected_event_check_required": raw_sev in (SeverityLevel.CRITICAL, SeverityLevel.HIGH),
                "matched_terms": matched_terms,
                "verification_notes": verification_reasons,
                **ai_meta,
            }
            return AssessmentDecision(
                incident_id=incident_id,
                rule_id=rule_id,
                rule_version=POLICY_VERSION,
                verification_status=verification,
                severity=raw_sev,
                action=action,
                decision_reason=decision_reason,
                matched_conditions=matched_conditions,
                assessed_at=current_time,
            )

        # 1. Axis 1: Verification Status strictly over fresh 'event' records (B''-6, T13)
        verification, verification_reasons = self._resolve_verification_status(fresh_event_records, sources)

        # 2. Axis 2: High-water mark severity strictly over fresh 'event' records (B''-6, T13)
        severity, matched_terms, max_reason = self._resolve_high_water_severity(
            fresh_event_records,
            prev_severity=prev_severity,
        )

        # 2-B. T18 Fail-Safe Cap & AI verification review flag for single-source rule-only fallback:
        # When ai_classification is None across all fresh event records and verification is single/unverified
        # (neither official source nor multi-source corroborated), flag `needs_ai_review=True`, and if the
        # record was explicitly flagged during LLM cooldown/outage (`rec.needs_ai_review=True`), cap severity to CAUTION.
        has_ai_verification = any(
            isinstance(getattr(r, "ai_classification", None), dict)
            for r in fresh_event_records
        )
        explicit_needs_ai_review = any(
            bool(getattr(r, "needs_ai_review", False))
            for r in fresh_event_records
        )
        is_unverified_single_press = verification in (
            VerificationStatus.SINGLE_SOURCE,
            VerificationStatus.UNVERIFIED,
        )
        needs_ai_review = (not has_ai_verification) and is_unverified_single_press and (
            explicit_needs_ai_review
            or severity in (SeverityLevel.HIGH, SeverityLevel.CRITICAL)
            or any(bool(getattr(r, "map_eligible", False)) for r in fresh_event_records)
        )
        capped_from_severity: str | None = None
        if (
            not has_ai_verification
            and is_unverified_single_press
            and explicit_needs_ai_review
            and severity in (SeverityLevel.HIGH, SeverityLevel.CRITICAL)
        ):
            capped_from_severity = severity.value
            severity = SeverityLevel.CAUTION
            max_reason = (
                f"{max_reason} [T18 Fail-Safe Cap: single-source rule fallback without AI verification "
                f"capped from {capped_from_severity} to caution (needs_ai_review=True)]"
            )

        # 2-C. T19 Step 5: every fresh event record carries an AI dissent (rules say HIGH/CRITICAL, LLM says "not a
        # risk"). Independently confirmed incidents keep their severity and are only flagged; single-source or
        # unverified ones are capped to CAUTION (consistent with R005: unconfirmed claims never page as HIGH/CRITICAL).
        ai_dissent = bool(fresh_event_records) and all(_is_ai_dissent(r) for r in fresh_event_records)
        dissent_capped_from: str | None = None
        if ai_dissent:
            needs_ai_review = True
            if verification not in (
                VerificationStatus.OFFICIAL_CONFIRMED,
                VerificationStatus.MULTI_SOURCE_CONFIRMED,
            ) and _SEVERITY_RANK[severity] > _SEVERITY_RANK[SeverityLevel.CAUTION]:
                dissent_capped_from = severity.value
                severity = SeverityLevel.CAUTION
                max_reason = (
                    f"{max_reason} [T19 AI dissent: rules judged {dissent_capped_from} but the LLM disagreed and the "
                    f"incident is not independently confirmed; capped to caution]"
                )

        # 3. Axis 3: Rule matrix matching (Section 6.2)
        rule_id, action, matrix_reason = match_rule_matrix(verification, severity)

        # 3-B. T19-B: AI dissent + below CRITICAL -> hold automatic dispatch ("검토 필요"). The rules say HIGH/CAUTION
        # but the LLM disagrees, so a (possibly false) Discord alert is not worth the noise; CRITICAL still dispatches
        # (with the "AI 이견" label) so a genuine event is never silenced.
        dispatch_held: str | None = None
        if ai_dissent and severity != SeverityLevel.CRITICAL:
            dispatch_held = "ai_dissent"
            if action != AssessmentAction.LOG_ONLY:
                matrix_reason = f"{matrix_reason} [T19-B dispatch held: AI dissent below CRITICAL -> LOG_ONLY, needs review]"
                action = AssessmentAction.LOG_ONLY

        # 4. Check for duplicate reporting suppression (R007)
        decision_reason = f"[{rule_id}] {matrix_reason} (Max Severity: {severity.value} due to {max_reason})"

        ai_meta = _extract_primary_ai_metadata(fresh_event_records)
        matched_conditions = {
            "policy_version": POLICY_VERSION,
            "verification_status": verification.value,
            "severity": severity.value,
            "linked_records_count": len(records),
            "fresh_records_count": len(fresh_records),
            "event_records_count": len(fresh_event_records),
            "fresh_event_records_count": len(fresh_event_records),
            "matched_terms": matched_terms,
            "verification_notes": verification_reasons,
            "needs_ai_review": needs_ai_review,
            **({"unverified_rule_fallback_capped_from": capped_from_severity} if capped_from_severity else {}),
            **({"ai_dissent": True} if ai_dissent else {}),
            **({"ai_dissent_capped_from": dissent_capped_from} if dissent_capped_from else {}),
            **({"dispatch_held": dispatch_held} if dispatch_held else {}),
            **ai_meta,
        }

        return AssessmentDecision(
            incident_id=incident_id,
            rule_id=rule_id,
            rule_version=POLICY_VERSION,
            verification_status=verification,
            severity=severity,
            action=action,
            decision_reason=decision_reason,
            matched_conditions=matched_conditions,
            assessed_at=current_time,
        )

    @staticmethod
    def _resolve_verification_status(
        records: list[NormalizedIncidentCandidate],
        sources: dict[str, Any],
        *,
        include_non_event_fallback: bool = False,
    ) -> tuple[VerificationStatus, list[str]]:
        """Determine verification status using strict independent source accounting over 'event' records (Section 6.1, B''-6)."""
        reasons: list[str] = []
        event_only = [r for r in records if getattr(r, "report_kind", "event") == "event"]
        target_records = event_only if event_only else (records if include_non_event_fallback else [])
        if not target_records:
            reasons.append("No event records present; reaction/analysis excluded from corroboration")
            return VerificationStatus.UNVERIFIED, reasons

        # Check for any verified official source (Blueprint Section 6.1)
        has_official = False
        for rec in target_records:
            src = sources.get(rec.source_id)
            db_official = bool(getattr(src, "is_official", False)) if src else False
            if rec.is_official and db_official:
                has_official = True
                reasons.append(f"Verified official source identified: {rec.source_id}")
                break

        if has_official:
            return VerificationStatus.OFFICIAL_CONFIRMED, reasons

        # Deduplicate syndicated/re-posted items:
        # Items with identical normalized_url or identical title fingerprints are collapsed
        independent_clusters: dict[str, set[str]] = {}
        for rec in target_records:
            cluster_key = rec.normalized_url or rec.title.lower().strip()
            if cluster_key not in independent_clusters:
                independent_clusters[cluster_key] = set()
            independent_clusters[cluster_key].add(rec.source_id)

        distinct_sources: set[str] = {rec.source_id for rec in target_records}

        # Multi-source requires at least 2 independent source IDs across clusters
        if len(independent_clusters) >= 2 and len(distinct_sources) >= 2:
            reasons.append(
                f"Corroborated across {len(distinct_sources)} sources ({len(independent_clusters)} independent clusters)"
            )
            return VerificationStatus.MULTI_SOURCE_CONFIRMED, reasons

        # Single source classification
        single_source_id = next(iter(distinct_sources)) if distinct_sources else "unknown"
        src_obj = sources.get(single_source_id)
        config = getattr(src_obj, "config_json", {}) if src_obj else {}
        reliability = config.get("reliability") if isinstance(config, dict) else None

        if reliability is not None and float(reliability) < 0.5:
            reasons.append(f"Single source {single_source_id} with low reliability ({reliability})")
            return VerificationStatus.UNVERIFIED, reasons

        reasons.append(f"Single source: {single_source_id}")
        return VerificationStatus.SINGLE_SOURCE, reasons

    @staticmethod
    def _resolve_high_water_severity(
        records: list[NormalizedIncidentCandidate],
        *,
        prev_severity: SeverityLevel | None = None,
        include_non_event_fallback: bool = False,
    ) -> tuple[SeverityLevel, list[str], str]:
        """Determine highest severity across 'event' records, preserving high-water mark (B''-6)."""
        current_max_rank = _SEVERITY_RANK[prev_severity] if prev_severity else 1
        current_max_sev = prev_severity or SeverityLevel.INFO
        current_max_terms: list[str] = []
        current_max_reason = "Initial baseline"

        event_only = [r for r in records if getattr(r, "report_kind", "event") == "event"]
        target_records = event_only if event_only else (records if include_non_event_fallback else [])

        for rec in target_records:
            if _is_non_risk_excluded(rec):
                from war_alarm.pipeline.normalizer import (
                    is_individual_accident as _is_ind_acc,
                    is_routine_inspection_or_admin as _is_routine_adm,
                )

                ai_cls_excl = (
                    (getattr(rec, "ai_classification", None) or {}).get("exclude_reason")
                    if isinstance(getattr(rec, "ai_classification", None), dict)
                    else None
                )
                is_acc = (
                    not _is_routine_adm(rec.title, rec.summary)
                    and (
                        ai_cls_excl == "individual_accident"
                        or _is_ind_acc(rec.title, rec.summary)
                    )
                )
                sev = SeverityLevel.LOW if is_acc else SeverityLevel.INFO
                terms: list[str] = ["individual_accident"] if is_acc else []
                reason = "Individual accident (LOW)" if is_acc else "Excluded non-active risk"
            else:
                sev, terms, reason = evaluate_record_severity(
                    rec.content_text,
                    base_incident_type=rec.incident_type,
                    source_id=rec.source_id,
                    regions=rec.regions,
                )
                ai_cls = getattr(rec, "ai_classification", None)
                if isinstance(ai_cls, dict) and ai_cls.get("is_active_risk") is True:
                    hint_raw = str(ai_cls.get("severity_hint") or "info").strip().lower()
                    ai_sev = _AI_SEVERITY_HINT_CAPPED.get(hint_raw, SeverityLevel.INFO)
                    risk_dom = str(
                        ai_cls.get("risk_domain") or getattr(rec, "risk_domain", "") or ""
                    ).strip().lower()
                    is_expanded_domain = risk_dom in _EXPANDED_RISK_DOMAINS
                    theater_val = str(
                        ai_cls.get("theater") or getattr(rec, "theater", "") or ""
                    ).strip().lower()
                    blocked_by_theater = (
                        reason == OUT_OF_THEATER_REASON
                        and theater_val not in ("korea_peninsula", "both")
                        and not is_expanded_domain
                    )
                    is_localized_fire = _is_localized_building_fire_without_escalation(rec)
                    is_minor_livestock_fire = (
                        (
                            getattr(rec, "incident_type", None) == "major_fire"
                            or ai_cls.get("incident_type") == "major_fire"
                        )
                        and is_minor_property_or_livestock_fire(getattr(rec, "content_text", "") or "")
                    )
                    if is_minor_livestock_fire and _SEVERITY_RANK[ai_sev] > _SEVERITY_RANK[SeverityLevel.LOW]:
                        effective_ai_sev = SeverityLevel.LOW
                    elif (
                        is_localized_fire
                        and risk_dom == "disaster_safety"
                        and sev in (SeverityLevel.INFO, SeverityLevel.LOW, SeverityLevel.CAUTION)
                        and _SEVERITY_RANK[ai_sev] > _SEVERITY_RANK[SeverityLevel.CAUTION]
                    ):
                        effective_ai_sev = SeverityLevel.CAUTION
                    else:
                        effective_ai_sev = ai_sev
                    if (
                        not blocked_by_theater
                        and (is_expanded_domain or sev == SeverityLevel.INFO)
                        and (_SEVERITY_RANK[effective_ai_sev] > _SEVERITY_RANK[sev])
                    ):
                        sev = effective_ai_sev
                        ai_sectors = [
                            f"ai:{str(s).strip()}"
                            for s in (ai_cls.get("affected_sectors") or [])[:3]
                            if str(s).strip()
                        ]
                        terms = [*terms, *ai_sectors]
                        ai_reason = str(ai_cls.get("reason_ko") or "").strip()
                        domain_label = risk_dom or "semantic"
                        if ai_reason:
                            reason = f"{reason}; AI({domain_label}, hint={hint_raw}): {ai_reason}"
                        else:
                            reason = f"{reason}; AI({domain_label}, hint={hint_raw})"

            rank = _SEVERITY_RANK[sev]
            if rank > current_max_rank:
                current_max_rank = rank
                current_max_sev = sev
                current_max_terms = terms
                current_max_reason = f"Record {rec.record_id}: {reason}"
            elif rank == current_max_rank and terms:
                # Surface the first explanatory reason at baseline (e.g. Korea Theater Filter downgrade)
                if current_max_reason == "Initial baseline":
                    current_max_reason = f"Record {rec.record_id}: {reason}"
                for t in terms:
                    if t not in current_max_terms:
                        current_max_terms.append(t)

        return current_max_sev, current_max_terms, current_max_reason


def compute_escalation_identifier(
    prev_severity: SeverityLevel | None,
    prev_verification: VerificationStatus | None,
    prev_action: AssessmentAction | None,
    new_decision: AssessmentDecision,
) -> str | None:
    """Compute change identifier for alert idempotency key (Section 6.3).

    Returns:
        - "initial" if this is the first alertable assessment for the incident
        - "review:<rule_id>:<severity>" for the first OPERATOR_REVIEW assessment (B'''-2)
        - "escalation:..." if severity increased, verification upgraded, or action escalated
        - None if no significant escalation occurred (suppressing duplicate alert per R007)
    """
    # B'''-2: OPERATOR_REVIEW is dispatched as a "확인 필요" notification, exactly once per
    # incident. An incident that is already under operator review never notifies again, so
    # further reaction/analysis articles cannot produce a second review ping.
    if new_decision.action == AssessmentAction.OPERATOR_REVIEW:
        if prev_action == AssessmentAction.OPERATOR_REVIEW:
            return None
        return f"review:{new_decision.rule_id}:{new_decision.severity.value}"

    if new_decision.action not in (AssessmentAction.URGENT_ALERT, AssessmentAction.STANDARD_ALERT):
        return None

    # First assessment generating an alert
    if prev_severity is None or prev_action is None:
        return "initial"

    # Escalation condition 0: Incident was previously non-alerting (LOG_ONLY / OPERATOR_REVIEW)
    # and now transitions to an active alert (e.g. R005 unverified -> R004 multi-source confirmed)
    if prev_action in (AssessmentAction.LOG_ONLY, AssessmentAction.OPERATOR_REVIEW):
        token = (
            f"escalation:{prev_action.value}->{new_decision.action.value}:"
            f"{new_decision.severity.value}/{new_decision.verification_status.value}"
        )
        return token

    prev_rank = _SEVERITY_RANK[prev_severity]
    new_rank = _SEVERITY_RANK[new_decision.severity]

    # Escalation condition 1: Severity strictly increased
    severity_escalated = new_rank > prev_rank

    # Escalation condition 2: Verification rank upgraded
    prev_v_rank = _VERIFICATION_RANK.get(prev_verification, 0) if prev_verification else 0
    new_v_rank = _VERIFICATION_RANK.get(new_decision.verification_status, 0)
    verification_upgraded = new_v_rank > prev_v_rank

    # Escalation condition 3: Action escalated (STANDARD -> URGENT)
    action_escalated = (
        prev_action == AssessmentAction.STANDARD_ALERT
        and new_decision.action == AssessmentAction.URGENT_ALERT
    )

    if severity_escalated or verification_upgraded or action_escalated:
        token = (
            f"escalation:{prev_severity.value}/{prev_verification.value if prev_verification else 'none'}"
            f"->{new_decision.severity.value}/{new_decision.verification_status.value}"
        )
        return token

    # No escalation: duplicate news reporting of known incident (R007)
    return None

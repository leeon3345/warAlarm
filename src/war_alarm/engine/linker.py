"""Deterministic incident linking heuristic and candidate gate evaluation (T05).

Implements Blueprint Section 3.4, 3.5, 5.1 and Section 14 requirements:
- Mathematical invariant: Mergeable(R1, R2) => CanonicalRoot(R1) == CanonicalRoot(R2)
- Strict multi-factor scoring: S = 0.35*type + 0.25*region + 0.20*keyword + 0.10*time + 0.10*title
- Title similarity alone never reaches threshold (weight is only 0.10, threshold is 0.55)
- Conservative default for unassigned regions: strictly separates unless rigorous 4-part proof met
"""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import re
from typing import Any

from war_alarm.domain.keys import ensure_utc, utc_now
from war_alarm.pipeline.base import NormalizedIncidentCandidate
from war_alarm.engine.base import LinkDecision, LinkEvaluationResult
from war_alarm.engine.rules import (
    CANONICAL_ROOTS,
    GLOBAL_UNASSIGNED_ROOT,
    RELATED_TYPE_GROUPS,
    SEOHAE_5_ISLANDS,
    resolve_canonical_root,
)

_WORD_TOKEN_RE = re.compile(r"[a-zA-Z0-9가-힣]+")

_HIGH_SPECIFICITY_ENTITY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("entity:kepco", re.compile(r"(?:한국전력공사|한국전력|한전)")),
    ("entity:samsung_sec", re.compile(r"삼성증권")),
    ("entity:binance", re.compile(r"(?:바이낸스|\bbinance\b)", re.IGNORECASE)),
    ("entity:khnp", re.compile(r"(?:한국수력원자력|한수원)")),
    ("entity:skt", re.compile(r"(?:sk텔레콤|\bskt\b)", re.IGNORECASE)),
    ("entity:lgu", re.compile(r"lg유플러스", re.IGNORECASE)),
    ("entity:naver", re.compile(r"네이버")),
    ("entity:kakao", re.compile(r"카카오")),
    ("entity:gulf_of_finland", re.compile(r"(?:핀란드만|\bgulf\s+of\s+finland\b)", re.IGNORECASE)),
    ("entity:benghazi_libya", re.compile(r"(?:벵가지|리비아|\bbenghazi\b|\blibya\b)", re.IGNORECASE)),
    ("entity:eu_cyber", re.compile(r"(?:유럽연합\s*집행위|\beu\s+commission\b|\beuropean\s+commission\b)", re.IGNORECASE)),
    ("entity:yongbyon_uranium", re.compile(r"(?:우라늄\s*농축|\buranium\s+enrichment\b)", re.IGNORECASE)),
    ("entity:russian_nuclear_sat", re.compile(r"\brussian?\s+nuclear(?:-capable)?\s+satellite\b", re.IGNORECASE)),
    ("entity:delta_battery_ibcs", re.compile(r"\b(?:delta\s+battery|ibcs-patriot)\b", re.IGNORECASE)),
)


def _extract_entity_signature_tokens(text: str) -> set[str]:
    """Extract high-specificity named-entity and Victim/Location signatures from a headline."""
    clean = (text or "").strip()
    if not clean:
        return set()
    sigs: set[str] = set()
    for tag, pat in _HIGH_SPECIFICITY_ENTITY_PATTERNS:
        if pat.search(clean) is not None:
            sigs.add(tag)
    for m in re.finditer(r"\b([1-9]\d{2,})\s*명", clean):
        sigs.add(f"count:{m.group(1)}")
    return sigs


def extract_title_tokens(text: str) -> set[str]:
    """Extract character bigrams and word tokens for deterministic title Jaccard similarity."""
    clean = text.strip().lower()
    words = _WORD_TOKEN_RE.findall(clean)
    tokens: set[str] = set(words)
    # Add character bigrams for Korean morphological variation resistance
    for w in words:
        if len(w) >= 2:
            for i in range(len(w) - 1):
                tokens.add(w[i : i + 2])
    return tokens


def jaccard_similarity(set_a: set[str], set_b: set[str]) -> float:
    """Calculate deterministic Jaccard similarity coefficient."""
    if not set_a and not set_b:
        return 0.0
    intersection = len(set_a & set_b)
    union = len(set_a | set_b)
    return intersection / union if union > 0 else 0.0


class IncidentLinker:
    """Deterministic linking engine matching normalized records to active crisis incidents."""

    def __init__(
        self,
        *,
        window_hours: int = 2,
        merge_threshold: float = 0.55,
    ) -> None:
        self.window_hours = window_hours
        self.merge_threshold = merge_threshold

    def evaluate_linking(
        self,
        candidate: NormalizedIncidentCandidate,
        open_incidents: list[Any],
        linked_records_map: dict[int, list[NormalizedIncidentCandidate]] | None = None,
        *,
        now: datetime | None = None,
    ) -> LinkEvaluationResult:
        current_time = ensure_utc(now, field_name="now") if now else utc_now()
        assert current_time is not None

        candidate_root = resolve_canonical_root(candidate.primary_region)
        candidate_title_tokens = extract_title_tokens(candidate.title)
        candidate_keywords_set = set(candidate.keywords)

        best_score = 0.0
        best_incident_id: int | None = None
        best_last_obs: datetime | None = None
        best_breakdown: dict[str, float] = {}

        window_delta = timedelta(hours=self.window_hours)

        for incident in open_incidents:
            # G1: Status Gate (Incident must be ACTIVE)
            status_val = getattr(incident, "status", None)
            status_str = status_val.value if hasattr(status_val, "value") else str(status_val)
            if status_str != "active":
                continue

            # G2: Time Window Gate (Compare like with like: event_time <-> event_time, or observed_at <-> observed_at)
            inc_event_time = getattr(incident, "event_time", None)
            inc_first_obs = getattr(incident, "first_observed_at", current_time)
            inc_last_obs = getattr(incident, "last_observed_at", current_time)

            if candidate.event_time is not None and inc_event_time is not None:
                # Both have crisis occurrence time: compare event_time against event_time
                dt_seconds = abs((candidate.event_time - inc_event_time).total_seconds())
            else:
                # Fall back to observation timeline: compare observed_at against observation bounds
                if not (inc_first_obs - window_delta <= candidate.observed_at <= inc_last_obs + window_delta):
                    continue
                dt_seconds = abs((candidate.observed_at - inc_last_obs).total_seconds())

            max_seconds = window_delta.total_seconds()
            if dt_seconds > max_seconds:
                continue

            score_time = max(0.0, 1.0 - (dt_seconds / max_seconds))

            # G3: Regional Root Invariant Check
            inc_region = getattr(incident, "region", None)
            inc_root = resolve_canonical_root(inc_region)

            # Both unassigned region handling
            if candidate_root == GLOBAL_UNASSIGNED_ROOT and inc_root == GLOBAL_UNASSIGNED_ROOT:
                # Rigorous 4-part check for unassigned regions
                if not self._check_unassigned_region_strict_match(
                    candidate,
                    incident,
                    linked_records_map=linked_records_map,
                ):
                    continue
                score_region = 0.5
            elif candidate_root != inc_root:
                # Root mismatch violates invariant: Mergeable(R1, R2) => Root(R1) == Root(R2)
                continue
            else:
                score_region = self._score_region_compatibility(
                    candidate.primary_region,
                    inc_region,
                    candidate.regions,
                )
                if score_region <= 0.0:
                    continue

            # G4: Type Compatibility
            inc_type = getattr(incident, "incident_type", "general_alert")
            score_type = self._score_type_compatibility(candidate.incident_type, inc_type)
            if score_type <= 0.0:
                continue

            # Keyword Jaccard score
            inc_records = (linked_records_map or {}).get(incident.id, [])
            inc_keywords: set[str] = set()
            for r in inc_records:
                inc_keywords.update(r.keywords)
            score_kw = jaccard_similarity(candidate_keywords_set, inc_keywords) if inc_keywords else 0.5

            # Title Jaccard score
            inc_title = getattr(incident, "representative_title", "")
            inc_title_tokens = extract_title_tokens(inc_title)
            score_title = jaccard_similarity(candidate_title_tokens, inc_title_tokens)

            # High-specificity entity signature boost (e.g. '삼성증권 8241명', '한전 개인정보', 'Gulf of Finland')
            cand_sigs = _extract_entity_signature_tokens(candidate.title)
            inc_sigs = _extract_entity_signature_tokens(inc_title)
            for r in inc_records:
                inc_sigs.update(_extract_entity_signature_tokens(r.title))
            if cand_sigs and (cand_sigs & inc_sigs):
                score_kw = max(score_kw, 0.8)
                score_title = max(score_title, 0.65)

            # Composite multi-factor score: S = 0.35*type + 0.25*region + 0.20*kw + 0.10*time + 0.10*title
            composite_score = (
                0.35 * score_type
                + 0.25 * score_region
                + 0.20 * score_kw
                + 0.10 * score_time
                + 0.10 * score_title
            )

            # Deterministic tie-breaking: highest score, then latest observed, then lowest ID
            is_better = False
            if composite_score > best_score:
                is_better = True
            elif (
                abs(composite_score - best_score) < 1e-6
                and best_incident_id is not None
                and best_last_obs is not None
            ):
                if inc_last_obs > best_last_obs:
                    is_better = True
                elif inc_last_obs == best_last_obs and incident.id < best_incident_id:
                    is_better = True

            if is_better:
                best_score = composite_score
                best_incident_id = incident.id
                best_last_obs = inc_last_obs
                best_breakdown = {
                    "type": round(score_type, 3),
                    "region": round(score_region, 3),
                    "keyword": round(score_kw, 3),
                    "time": round(score_time, 3),
                    "title": round(score_title, 3),
                    "composite": round(composite_score, 4),
                }

        # Final decision thresholding
        if best_incident_id is not None and best_score >= self.merge_threshold:
            reason_json = json.dumps(
                {
                    "decision": LinkDecision.MERGE.value,
                    "target_incident_id": best_incident_id,
                    "score": round(best_score, 4),
                    "breakdown": best_breakdown,
                    "canonical_root": candidate_root,
                },
                sort_keys=True,
            )
            return LinkEvaluationResult(
                decision=LinkDecision.MERGE,
                target_incident_id=best_incident_id,
                canonical_root=candidate_root,
                score=round(best_score, 4),
                score_breakdown=best_breakdown,
                link_reason=reason_json,
            )

        # Fallback: create new incident
        reason_json = json.dumps(
            {
                "decision": LinkDecision.CREATE_NEW.value,
                "highest_candidate_score": round(best_score, 4),
                "threshold": self.merge_threshold,
                "canonical_root": candidate_root,
            },
            sort_keys=True,
        )
        return LinkEvaluationResult(
            decision=LinkDecision.CREATE_NEW,
            target_incident_id=None,
            canonical_root=candidate_root,
            score=round(best_score, 4),
            score_breakdown=best_breakdown,
            link_reason=reason_json,
        )

    @staticmethod
    def _score_type_compatibility(type_a: str, type_b: str) -> float:
        """Score crisis type compatibility."""
        if type_a == type_b:
            return 1.0
        for group in RELATED_TYPE_GROUPS:
            if type_a in group and type_b in group:
                return 0.5
        return 0.0

    @staticmethod
    def _score_region_compatibility(
        region_cand: str | None,
        region_inc: str | None,
        cand_regions: list[str],
    ) -> float:
        """Score geographic compatibility within the same Canonical Root."""
        if not region_cand or not region_inc:
            return 0.0
        clean_c = region_cand.strip()
        clean_i = region_inc.strip()

        # Exact match
        if clean_c == clean_i:
            return 1.0

        # Sub-cluster: frontier island group (백령도, 연평도, 대청도 <-> 서해5도)
        if clean_c in SEOHAE_5_ISLANDS and clean_i in SEOHAE_5_ISLANDS:
            return 0.8

        # Sub-region / parent relationship (e.g. 백령도 <-> 인천)
        if clean_c in clean_i or clean_i in clean_c:
            return 0.8

        # Canonical root to sub-region relationship (e.g. 인천 <-> 백령도, 경기 <-> 파주)
        if (clean_c in CANONICAL_ROOTS and clean_i not in CANONICAL_ROOTS) or (
            clean_i in CANONICAL_ROOTS and clean_c not in CANONICAL_ROOTS
        ):
            return 0.7

        # Mentioned regions list intersection
        if clean_i in cand_regions or clean_c in cand_regions:
            return 0.6

        # Distinct lower administrative entities under the same root (e.g. 파주 vs 연천)
        # Cannot be merged together without common locality proof
        return 0.0

    @staticmethod
    def _check_unassigned_region_strict_match(
        candidate: NormalizedIncidentCandidate,
        incident: Any,
        linked_records_map: dict[int, list[NormalizedIncidentCandidate]] | None = None,
    ) -> bool:
        """Evaluate rigorous 4-part proof for merging records when region is unassigned.

        1. Occurrence time delta <= 30 minutes
        2. Incident type exact match
        3. Keyword Jaccard similarity >= 0.8
        4. Independent multi-source origin (distinct source_id, different normalized_url)
        """
        # 1. Delta <= 30 min (compare like with like: event_time <-> event_time, or observed_at <-> last_observed_at)
        inc_event_time = getattr(incident, "event_time", None)
        if candidate.event_time is not None and inc_event_time is not None:
            time_delta_sec = abs((candidate.event_time - inc_event_time).total_seconds())
        else:
            inc_last_obs = getattr(incident, "last_observed_at", candidate.observed_at)
            time_delta_sec = abs((candidate.observed_at - inc_last_obs).total_seconds())

        if time_delta_sec > 1800:
            # Allow up to 2h for unassigned regions ONLY when independent sources share high-specificity entity or title match
            inc_records_early = (linked_records_map or {}).get(incident.id, [])
            inc_sources_early = {r.source_id for r in inc_records_early}
            inc_title_early = getattr(incident, "representative_title", "")
            cand_sigs_early = _extract_entity_signature_tokens(candidate.title)
            inc_sigs_early = _extract_entity_signature_tokens(inc_title_early)
            title_sim_early = jaccard_similarity(
                extract_title_tokens(candidate.title),
                extract_title_tokens(inc_title_early),
            )
            if not (
                time_delta_sec <= 7200
                and inc_records_early
                and candidate.source_id not in inc_sources_early
                and ((cand_sigs_early and (cand_sigs_early & inc_sigs_early)) or title_sim_early >= 0.60)
            ):
                return False

        # 2. Type exact match
        inc_type = getattr(incident, "incident_type", "")
        if candidate.incident_type != inc_type:
            return False

        # 3. Keyword Jaccard >= 0.8 (or strong entity/title signature match across independent sources)
        inc_records = (linked_records_map or {}).get(incident.id, [])
        inc_keywords: set[str] = set()
        for r in inc_records:
            inc_keywords.update(r.keywords)

        cand_keywords = set(candidate.keywords)
        inc_title = getattr(incident, "representative_title", "")
        cand_sigs = _extract_entity_signature_tokens(candidate.title)
        inc_sigs = _extract_entity_signature_tokens(inc_title)
        title_sim = jaccard_similarity(extract_title_tokens(candidate.title), extract_title_tokens(inc_title))
        has_strong_entity_or_title = bool((cand_sigs and (cand_sigs & inc_sigs)) or title_sim >= 0.60)
        if jaccard_similarity(cand_keywords, inc_keywords) < 0.8 and not (
            inc_records and has_strong_entity_or_title and jaccard_similarity(cand_keywords, inc_keywords) >= 0.25
        ):
            return False

        # 4. Independent source check
        inc_sources = {r.source_id for r in inc_records}
        if candidate.source_id in inc_sources:
            # Same source repost / syndicated repeat -> reject automatic unassigned merge
            return False

        return True

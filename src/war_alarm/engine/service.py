"""2-phase transactional orchestration service for incident linking and rule evaluation (T05).

Implements Blueprint Section 5.1, 5.2, 6.1, 6.3 and Section 14 requirements:
- Phase 1: Atomically claims batch via FOR UPDATE SKIP LOCKED and monotonic claim_generation increment
- Phase 2: Per-record isolated transaction verifying fencing token before acquiring advisory lock
- Atomic EventAssessment and AlertOutbox enqueueing in same transaction
- Strictly preserves link_attempt_count on UnconfiguredAlertChannelError (no penalty)
- Recovers stale linking leases via atomic CAS without blind overwrites
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
import logging
import time
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from war_alarm.collector.retry import calculate_backoff_delay
from war_alarm.config import Settings, get_settings
from war_alarm.db.models import (
    EventAssessment,
    Incident,
    IncidentSource,
    Source,
    SourceRecord,
)
from war_alarm.db.repositories import (
    CORRECTION_LINK_WINDOW_HOURS,
    block_record_linking_config_error_cas,
    claim_source_records_for_linking,
    complete_record_linking_cas,
    create_incident_with_link,
    fail_record_linking_cas,
    fetch_open_incidents_in_window,
    find_correction_target_incidents,
    get_notification_preferences,
    link_record_to_incident,
    mark_incidents_corrected,
    matches_notification_preferences,
    normalize_preference_channel,
    record_assessment_and_enqueue_alerts,
    record_pipeline_stage_heartbeat,
    recover_stale_linking_locks,
    retry_record_linking_cas,
    verify_record_lease_and_lock,
)
from war_alarm.db.session import session_scope
from war_alarm.domain.enums import (
    AssessmentAction,
    IncidentStatus,
    LinkStatus,
    SeverityLevel,
    VerificationStatus,
)
from war_alarm.domain.keys import ensure_utc, utc_now
from war_alarm.monitoring.security import HeartbeatErrorCode
from war_alarm.notifier.base import sanitize_error_message
from war_alarm.domain.models import (
    AlertOutboxItemInput,
    AssessmentDecision,
)
from war_alarm.engine.base import (
    ClaimedRecordContext,
    EngineBatchResult,
    FencingTokenLostError,
    LinkDecision,
    PermanentLinkingError,
    UnconfiguredAlertChannelError,
)
from war_alarm.engine.evaluator import RuleEvaluator, compute_escalation_identifier
from war_alarm.engine.linker import IncidentLinker
from war_alarm.engine.rules import (
    ADVISORY_LOCK_NAMESPACE,
    compute_advisory_lock_key,
    resolve_canonical_root,
)
from war_alarm.pipeline.base import NormalizedIncidentCandidate
from war_alarm.pipeline.normalizer import classify_correction_kind, truncate_summary

logger = logging.getLogger(__name__)


def _resolve_first_article_url(incident: Incident, *, fallback: str | None = None) -> str | None:
    """Return the URL of the earliest-linked source article of an incident.

    Links are ordered deterministically by (`linked_at`, `id`); links lacking a URL are skipped.
    Falls back to `fallback` (typically the current candidate's URL) if none is available.
    """

    def _order_key(link: IncidentSource) -> tuple[datetime, int]:
        linked_at = ensure_utc(link.linked_at, field_name="linked_at") or datetime.max.replace(tzinfo=timezone.utc)
        return linked_at, link.id or 0

    for link in sorted(incident.source_links, key=_order_key):
        sr = link.source_record
        url = (sr.url or "").strip() if sr is not None else ""
        if url:
            return url
    return (fallback or "").strip() or None


def _resolve_now(now: datetime | Callable[[], datetime] | None) -> datetime:
    """Resolve current timestamp: calls provider if callable, ensures UTC if datetime, or calls utc_now()."""
    if callable(now):
        val = now()
        res = ensure_utc(val, field_name="now()")
        assert res is not None
        return res
    if now is not None:
        res = ensure_utc(now, field_name="now")
        assert res is not None
        return res
    return utc_now()


def resolve_discord_topic_channel(
    settings: Settings,
    *,
    incident_type: str | None,
    risk_domain: str | None,
    theater: str | None,
    region: str | None,
    title: str,
    summary: str | None,
    source_ids: Sequence[str] = (),
) -> str:
    """Route a `"discord"` alert to a topic-specific Discord channel if configured, else `"discord"`."""
    from war_alarm.db.repositories import _resolve_effective_incident_theater
    from war_alarm.web.router import classify_risk_domain

    domain_key = classify_risk_domain(
        incident_type,
        title,
        summary,
        ai_risk_domain=risk_domain,
    ).get("key")
    eff_theater = _resolve_effective_incident_theater(
        theater,
        region,
        title=title,
        summary=summary,
        source_ids=source_ids,
    )

    has_hybrid = getattr(settings, "discord_hybrid_webhook_url", None) is not None
    has_global = getattr(settings, "discord_global_webhook_url", None) is not None
    has_disaster = getattr(settings, "discord_disaster_webhook_url", None) is not None
    has_korea_sec = getattr(settings, "discord_korea_security_webhook_url", None) is not None

    if domain_key in ("cyber_hacking", "disease_health", "financial_sanctions") and has_hybrid:
        return "discord:hybrid"
    if eff_theater == "global" and has_global:
        return "discord:global"
    if domain_key == "disaster_safety" and has_disaster:
        return "discord:disaster"
    if eff_theater in ("korea_peninsula", "both") and has_korea_sec:
        return "discord:korea_security"
    return "discord"


def build_alert_inputs(
    *,
    decision: AssessmentDecision,
    incident: Incident,
    escalation_token: str | None,
    alert_channels: Sequence[str],
    candidate_url: str | None = None,
    candidate_summary: str | None = None,
    record_id: int | None = None,
    risk_domain: str | None = None,
    theater: str | None = None,
) -> list[AlertOutboxItemInput]:
    """Build the AlertOutbox rows a decision requires, one per configured channel.

    `escalation_token is None` means the decision is not dispatchable (R007 duplicate
    suppression, LOG_ONLY, or an incident already under operator review), and no row is
    produced. Otherwise every configured channel gets one row - including
    OPERATOR_REVIEW, which B'''-2 dispatches as a one-off "확인 필요" notification over
    the same webhooks as the crisis alerts.

    Raises:
        UnconfiguredAlertChannelError: a dispatchable decision with no configured channel.
            This applies to OPERATOR_REVIEW exactly as it does to URGENT/STANDARD alerts;
            a review notification is never silently dropped.
    """
    if escalation_token is None:
        return []

    active_channels = list(alert_channels)
    if not active_channels:
        raise UnconfiguredAlertChannelError(
            f"Alert action '{decision.action.value}' triggered for incident {incident.id}, "
            "but Settings.alert_channels is empty",
            record_id=record_id,
        )

    article_url = _resolve_first_article_url(incident, fallback=candidate_url)
    article_summary = truncate_summary(incident.summary or candidate_summary) or None

    alert_inputs: list[AlertOutboxItemInput] = []
    for channel_name in active_channels:
        payload: dict[str, Any] = {
            "incident_id": incident.id,
            "title": incident.representative_title,
            "severity": decision.severity.value,
            "verification": decision.verification_status.value,
            "action": decision.action.value,
            "region": incident.region,
            "incident_type": incident.incident_type,
            "risk_domain": risk_domain,
            "theater": theater,
            "change_identifier": escalation_token,
            "decision_reason": decision.decision_reason,
            "url": article_url,
            "summary": article_summary,
        }
        if decision.matched_conditions.get("ai_dissent"):
            payload["ai_dissent"] = True
        alert_inputs.append(
            AlertOutboxItemInput(
                incident_id=incident.id,
                channel=channel_name,
                action=decision.action,
                policy_version=decision.rule_version,
                change_identifier=escalation_token,
                payload=payload,
            )
        )
    return alert_inputs


class IncidentEngineService:
    """Production service coordinating linking, 3-axis assessment, and alert queueing."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        linker: IncidentLinker | None = None,
        evaluator: RuleEvaluator | None = None,
        settings: Settings | None = None,
        *,
        watchdog: Any = None,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings or get_settings()
        self._linker = linker or IncidentLinker(
            window_hours=self._settings.incident_link_window_hours,
            merge_threshold=self._settings.incident_merge_threshold,
        )
        self._evaluator = evaluator or RuleEvaluator()
        self._watchdog = watchdog

    def _record_heartbeat(
        self,
        now: datetime,
        *,
        status: str = "healthy",
        error_code: HeartbeatErrorCode | None = None,
    ) -> None:
        if self._settings.heartbeat_enabled:
            try:
                with session_scope(self._session_factory) as hb_session:
                    record_pipeline_stage_heartbeat(
                        hb_session,
                        "engine",
                        status=status,
                        error_code=error_code,
                        now=now,
                    )
            except Exception as exc:
                clean_err = sanitize_error_message(f"{exc.__class__.__name__}: {exc}")
                logger.warning("Failed to persist engine stage heartbeat: %s", clean_err)

        if self._watchdog is not None:
            self._watchdog.record_stage_cycle("engine", now=now)

    def claim_batch(
        self,
        session: Session,
        *,
        batch_size: int = 50,
        lock_timeout_sec: int | None = None,
        now: datetime | Callable[[], datetime] | None = None,
    ) -> list[ClaimedRecordContext]:
        """Phase 1: Claim batch of normalized records with monotonic generation increments."""
        claim_time = _resolve_now(now)
        timeout = lock_timeout_sec or self._settings.link_lock_timeout_sec
        raw_claimed = claim_source_records_for_linking(
            session,
            batch_size=batch_size,
            lock_duration_seconds=timeout,
            max_attempts=self._settings.link_max_attempts,
            now=claim_time,
        )
        contexts: list[ClaimedRecordContext] = []
        for item in raw_claimed:
            contexts.append(
                ClaimedRecordContext(
                    record_id=item["record_id"],
                    claim_generation=item["claim_generation"],
                    link_locked_until=item["link_locked_until"],
                    link_attempt_count=item["link_attempt_count"],
                )
            )
        return contexts

    def process_single_record(
        self,
        session: Session,
        ctx: ClaimedRecordContext,
        *,
        now: datetime | Callable[[], datetime] | None = None,
    ) -> tuple[Incident, AssessmentDecision]:
        """Phase 2: Process candidate record inside an isolated atomic transaction.

        Guarantees:
        1. Verifies Fencing token (claim_generation & unexpired lease) on SourceRecord row at execution start.
        2. Acquires Regional Canonical Root advisory transaction lock before candidate evaluation.
        3. Evaluates linking heuristic and creates/updates Incident and IncidentSource.
        4. Evaluates 3-axis rule engine and atomically creates AlertOutbox if alerted.
        5. Validates active alert channels if an alert is triggered (raising UnconfiguredAlertChannelError).
        6. Updates SourceRecord.link_status = LINKED via atomic CAS checking fresh timestamp.
        """
        # Step 1: Fresh lease verification at the beginning of record processing
        verify_time = _resolve_now(now)
        is_lease_valid = verify_record_lease_and_lock(
            session,
            record_id=ctx.record_id,
            expected_generation=ctx.claim_generation,
            expected_locked_until=ctx.link_locked_until,
            now=verify_time,
        )
        if not is_lease_valid:
            raise FencingTokenLostError(
                f"Lease for record {ctx.record_id} was overtaken or expired (generation {ctx.claim_generation})",
                record_id=ctx.record_id,
            )

        # 2. Retrieve normalized candidate payload
        rec = session.get(SourceRecord, ctx.record_id)
        if rec is None or not rec.normalized_payload:
            raise PermanentLinkingError(
                f"Record {ctx.record_id} has missing or empty normalized_payload",
                record_id=ctx.record_id,
            )

        try:
            candidate = NormalizedIncidentCandidate.model_validate(rec.normalized_payload)
        except Exception as exc:
            raise PermanentLinkingError(
                f"Record {ctx.record_id} has invalid normalized_payload: {exc}",
                record_id=ctx.record_id,
            ) from exc

        # Verify ID consistency between DB record and normalized payload
        if candidate.record_id != rec.id:
            raise PermanentLinkingError(
                f"Record ID mismatch: DB SourceRecord.id={rec.id} but payload.record_id={candidate.record_id}",
                record_id=ctx.record_id,
            )
        if candidate.source_id != rec.source_id:
            raise PermanentLinkingError(
                f"Source ID mismatch: DB SourceRecord.source_id='{rec.source_id}' but payload.source_id='{candidate.source_id}'",
                record_id=ctx.record_id,
            )

        # Verify official status against DB Source definition
        source_obj = session.get(Source, rec.source_id)
        if source_obj is None:
            raise PermanentLinkingError(
                f"Source '{rec.source_id}' not found in DB for record {rec.id}",
                record_id=ctx.record_id,
            )
        if candidate.is_official != bool(source_obj.is_official):
            raise PermanentLinkingError(
                f"Official status mismatch for record {rec.id}: DB Source.is_official={source_obj.is_official} "
                f"but payload.is_official={candidate.is_official}",
                record_id=ctx.record_id,
            )

        # 3. Resolve Canonical Root and acquire Advisory Transaction Lock
        canonical_root = resolve_canonical_root(candidate.primary_region)
        lock_key = compute_advisory_lock_key(canonical_root, namespace=ADVISORY_LOCK_NAMESPACE)

        # Acquire advisory transaction lock (auto-released on COMMIT/ROLLBACK)
        if session.bind is not None and session.bind.dialect.name == "postgresql":
            session.execute(
                text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": lock_key},
            )

        # 4. Search active incidents in temporal window (comparing like with like)
        open_incidents = fetch_open_incidents_in_window(
            session,
            observed_at=candidate.observed_at,
            event_time=candidate.event_time,
            window_hours=self._settings.incident_link_window_hours,
        )

        # Pre-fetch linked records for open incidents
        linked_records_map: dict[int, list[NormalizedIncidentCandidate]] = {}
        for inc in open_incidents:
            linked_candidates: list[NormalizedIncidentCandidate] = []
            for link in inc.source_links:
                sr = link.source_record
                if sr and sr.normalized_payload:
                    try:
                        linked_candidates.append(
                            NormalizedIncidentCandidate.model_validate(sr.normalized_payload)
                        )
                    except Exception:
                        pass
            linked_records_map[inc.id] = linked_candidates

        eval_time = _resolve_now(now)

        # 5. Evaluate linking heuristic
        link_result = self._linker.evaluate_linking(
            candidate,
            open_incidents,
            linked_records_map=linked_records_map,
            now=eval_time,
        )

        # 5-B. T19 Step 4: a correction / false-alarm report is attached to the incident(s) it corrects instead of
        # opening a new alerting incident; the corrected incidents then stop producing NEW outbox rows.
        if candidate.report_kind == "correction":
            correction_targets = find_correction_target_incidents(
                session,
                candidate=candidate,
                window_hours=CORRECTION_LINK_WINDOW_HOURS,
            )
            if correction_targets:
                mark_incidents_corrected(
                    session,
                    correction_targets,
                    note=candidate.title,
                    kind=classify_correction_kind(candidate.title, candidate.summary),
                    now=eval_time,
                )
                link_result = link_result.model_copy(
                    update={
                        "decision": LinkDecision.MERGE,
                        "target_incident_id": correction_targets[0].id,
                        "link_reason": "correction_of_incident",
                    }
                )
                logger.info(
                    "Correction record %d marked incidents %s as corrected",
                    ctx.record_id,
                    [inc.id for inc in correction_targets],
                )

        prev_severity = None
        prev_verification = None
        prev_action = None

        # 6. Execute link or create Incident
        if link_result.decision == LinkDecision.MERGE and link_result.target_incident_id is not None:
            target_inc = session.get(Incident, link_result.target_incident_id)
            if target_inc is None:
                raise PermanentLinkingError(
                    f"Target Incident {link_result.target_incident_id} disappeared during linking",
                    record_id=ctx.record_id,
                )

            # Query exact latest assessment using deterministic ordering
            latest_assessment = session.scalars(
                select(EventAssessment)
                .where(EventAssessment.incident_id == target_inc.id)
                .order_by(EventAssessment.assessed_at.desc(), EventAssessment.id.desc())
                .limit(1)
            ).first()

            if latest_assessment is not None:
                prev_action = latest_assessment.action
                prev_severity = latest_assessment.severity
                prev_verification = latest_assessment.verification_status
            else:
                prev_severity = target_inc.severity
                prev_verification = target_inc.verification_status
                prev_action = None

            incident, link = link_record_to_incident(
                session,
                incident_id=link_result.target_incident_id,
                candidate=candidate,
                source_record_id=rec.id,
                link_reason=link_result.link_reason,
                now=eval_time,
            )
        else:
            incident, link = create_incident_with_link(
                session,
                candidate=candidate,
                source_record_id=rec.id,
                link_reason=link_result.link_reason,
                now=eval_time,
            )

        # 7. Gather all linked records and source metadata for 3-axis assessment
        all_linked_candidates: list[NormalizedIncidentCandidate] = []
        source_ids: set[str] = set()

        for link_obj in incident.source_links:
            sr = link_obj.source_record
            if sr and sr.normalized_payload:
                try:
                    cand_obj = NormalizedIncidentCandidate.model_validate(sr.normalized_payload)
                    # Verify ID match for linked candidates as well
                    if cand_obj.record_id == sr.id and cand_obj.source_id == sr.source_id:
                        all_linked_candidates.append(cand_obj)
                        source_ids.add(cand_obj.source_id)
                except Exception:
                    pass

        # Ensure current verified candidate is in list if not flushed yet
        if not any(c.record_id == rec.id for c in all_linked_candidates):
            all_linked_candidates.append(candidate)
            source_ids.add(rec.source_id)

        sources_map: dict[str, Source] = {}
        for s_id in source_ids:
            s_obj = session.get(Source, s_id)
            if s_obj:
                sources_map[s_id] = s_obj

        # 8. Evaluate 3-axis crisis rules
        decision = self._evaluator.evaluate(
            incident_id=incident.id,
            records=all_linked_candidates,
            sources=sources_map,
            prev_severity=prev_severity,
            prev_verification=prev_verification,
            now=eval_time,
        )

        # 9. Resolve target channels, then apply per-channel notification preferences
        routed_channels: list[str] = []
        for ch in self._settings.alert_channels:
            if ch.strip().lower() == "discord":
                routed_channels.append(
                    resolve_discord_topic_channel(
                        self._settings,
                        incident_type=incident.incident_type,
                        risk_domain=candidate.risk_domain,
                        theater=candidate.theater,
                        region=incident.region,
                        title=incident.representative_title,
                        summary=incident.summary or candidate.summary,
                        source_ids=list(source_ids),
                    )
                )
            else:
                routed_channels.append(ch)

        prefs_cache: dict[str, dict[str, Any]] = {}

        def _get_channel_prefs(ch_name: str) -> dict[str, Any]:
            pref_key = normalize_preference_channel(ch_name)
            if pref_key not in prefs_cache:
                prefs_cache[pref_key] = get_notification_preferences(
                    session,
                    channel_id=pref_key,
                )
            return prefs_cache[pref_key]

        primary_channel = next(
            (ch for ch in routed_channels if ch.strip().lower().startswith("discord")),
            routed_channels[0] if routed_channels else "default",
        )
        primary_prefs = _get_channel_prefs(primary_channel)
        dispatch_decision = decision
        has_any_ai_verified = any(
            isinstance(getattr(c, "ai_classification", None), dict)
            for c in all_linked_candidates
        )
        explicit_unverified_fallback = any(
            bool(getattr(c, "needs_ai_review", False))
            for c in all_linked_candidates
        )
        ai_fallback_blocks_single_source_dispatch = (
            not has_any_ai_verified
            and (self._settings.llm_enabled or explicit_unverified_fallback)
        )
        if (
            primary_prefs.get("allow_single_source_high")
            and not ai_fallback_blocks_single_source_dispatch
            and decision.action == AssessmentAction.LOG_ONLY
            and not decision.matched_conditions.get("dispatch_held")  # T19-B: AI-dissent holds are never overridden
            and decision.verification_status == VerificationStatus.SINGLE_SOURCE
            and decision.severity in (SeverityLevel.CRITICAL, SeverityLevel.HIGH)
        ):
            opt_action = (
                AssessmentAction.URGENT_ALERT
                if decision.severity == SeverityLevel.CRITICAL
                else AssessmentAction.STANDARD_ALERT
            )
            dispatch_decision = decision.model_copy(update={"action": opt_action})

        escalation_token = compute_escalation_identifier(
            prev_severity=prev_severity,
            prev_verification=prev_verification,
            prev_action=prev_action,
            new_decision=dispatch_decision,
        )

        allowed_channels: list[str] = []
        suppressed_reasons: list[str] = []
        for ch in routed_channels:
            ch_prefs = _get_channel_prefs(ch)
            ch_allowed, ch_reason = matches_notification_preferences(
                ch_prefs,
                severity=dispatch_decision.severity,
                risk_domain=candidate.risk_domain,
                incident_type=incident.incident_type,
                theater=candidate.theater,
                region=incident.region,
                title=incident.representative_title,
                summary=incident.summary or candidate.summary,
                source_ids=list(source_ids),
            )
            if ch_allowed:
                allowed_channels.append(ch)
            else:
                suppressed_reasons.append(f"{ch}:{ch_reason}")

        if escalation_token is not None and routed_channels and not allowed_channels:
            logger.info(
                "Suppressed outbound alert for incident %d by notification preference (%s)",
                incident.id,
                ", ".join(suppressed_reasons) or "disabled",
            )
            alert_inputs: list[AlertOutboxItemInput] = []
        else:
            alert_inputs = build_alert_inputs(
                decision=dispatch_decision,
                incident=incident,
                escalation_token=escalation_token,
                alert_channels=allowed_channels,
                candidate_url=candidate.url,
                candidate_summary=candidate.summary,
                record_id=ctx.record_id,
                risk_domain=candidate.risk_domain,
                theater=candidate.theater,
            )

        # 10. Persist assessment and enqueue alerts atomically in the same transaction
        record_assessment_and_enqueue_alerts(
            session,
            decision=decision,
            alert_inputs=alert_inputs,
            now=eval_time,
        )

        # 11. Atomic CAS completion of SourceRecord with fresh timestamp
        cas_time = _resolve_now(now)
        completed = complete_record_linking_cas(
            session,
            record_id=ctx.record_id,
            expected_generation=ctx.claim_generation,
            expected_locked_until=ctx.link_locked_until,
            now=cas_time,
        )
        if not completed:
            raise FencingTokenLostError(
                f"Failed to commit completion CAS for record {ctx.record_id}; lease overtaken or expired",
                record_id=ctx.record_id,
            )

        return incident, decision

    def run_once(
        self,
        *,
        batch_size: int = 50,
        lock_timeout_sec: int | None = None,
        now: datetime | Callable[[], datetime] | None = None,
        rng: Callable[[float, float], float] | None = None,
    ) -> EngineBatchResult:
        """Execute one complete batch cycle of incident linking and rule evaluation."""
        claim_time = _resolve_now(now)
        t_start = time.perf_counter()

        try:
            # Phase 1: Claim batch in an isolated short transaction
            claimed_contexts: list[ClaimedRecordContext] = []
            with session_scope(self._session_factory) as claim_session:
                claimed_contexts = self.claim_batch(
                    claim_session,
                    batch_size=batch_size,
                    lock_timeout_sec=lock_timeout_sec,
                    now=claim_time,
                )

            if not claimed_contexts:
                completion_time = _resolve_now(now)
                self._record_heartbeat(completion_time, status="healthy", error_code=None)
                return EngineBatchResult(
                    claimed_count=0,
                    merged_count=0,
                    created_count=0,
                    failed_count=0,
                    config_blocked_count=0,
                    duration_ms=0,
                )

            merged_count = 0
            created_count = 0
            failed_count = 0
            config_blocked_count = 0

            # Phase 2: Process each record in its own isolated transaction with fresh timestamps
            for ctx in claimed_contexts:
                try:
                    with session_scope(self._session_factory) as exec_session:
                        incident, decision = self.process_single_record(
                            exec_session,
                            ctx,
                            now=now,
                        )
                        if len(incident.source_links) > 1:
                            merged_count += 1
                        else:
                            created_count += 1

                except FencingTokenLostError as exc:
                    clean_fence = sanitize_error_message(f"{exc.__class__.__name__}: {exc}")
                    logger.warning("Fencing token lost for record %s: %s; aborted cleanly.", ctx.record_id, clean_fence)

                except UnconfiguredAlertChannelError as exc:
                    clean_cfg = sanitize_error_message(f"{exc.__class__.__name__}: {exc}")
                    logger.error("Configuration error on record %s: %s; putting on hold without penalty.", ctx.record_id, clean_cfg)
                    try:
                        tx3_time = _resolve_now(now)
                        with session_scope(self._session_factory) as hold_session:
                            retry_at = tx3_time + timedelta(seconds=self._settings.link_config_error_retry_sec)
                            cas_ok = block_record_linking_config_error_cas(
                                hold_session,
                                record_id=ctx.record_id,
                                expected_generation=ctx.claim_generation,
                                expected_locked_until=ctx.link_locked_until,
                                error_message=clean_cfg,
                                next_retry_at=retry_at,
                                now=tx3_time,
                            )
                            if not cas_ok:
                                logger.warning(
                                    "Config error hold CAS failed for record %s; lease likely expired or overtaken",
                                    ctx.record_id,
                                )
                    except Exception as hold_exc:
                        clean_hold = sanitize_error_message(f"{hold_exc.__class__.__name__}: {hold_exc}")
                        logger.error("Failed to apply config error hold for record %s: %s", ctx.record_id, clean_hold)
                    config_blocked_count += 1

                except PermanentLinkingError as exc:
                    clean_perm = sanitize_error_message(f"{exc.__class__.__name__}: {exc}")
                    logger.error("Permanent linking error on record %s: %s; quarantining as FAILED.", ctx.record_id, clean_perm)
                    try:
                        tx3_time = _resolve_now(now)
                        with session_scope(self._session_factory) as fail_session:
                            cas_ok = fail_record_linking_cas(
                                fail_session,
                                record_id=ctx.record_id,
                                expected_generation=ctx.claim_generation,
                                expected_locked_until=ctx.link_locked_until,
                                error_message=clean_perm,
                                now=tx3_time,
                            )
                            if not cas_ok:
                                logger.warning(
                                    "Permanent fail CAS failed for record %s; lease likely expired or overtaken",
                                    ctx.record_id,
                                )
                    except Exception as fail_exc:
                        clean_fail = sanitize_error_message(f"{fail_exc.__class__.__name__}: {fail_exc}")
                        logger.error("Failed to record permanent failure for record %s: %s", ctx.record_id, clean_fail)
                    failed_count += 1

                except Exception as exc:
                    clean_exc = sanitize_error_message(f"{exc.__class__.__name__}: {exc}")
                    new_attempts = ctx.link_attempt_count + 1
                    logger.warning(
                        "Transient linking error on record %s (attempt %d/%d): %s",
                        ctx.record_id,
                        new_attempts,
                        self._settings.link_max_attempts,
                        clean_exc,
                    )
                    try:
                        tx3_time = _resolve_now(now)
                        with session_scope(self._session_factory) as retry_session:
                            if new_attempts >= self._settings.link_max_attempts:
                                cas_ok = fail_record_linking_cas(
                                    retry_session,
                                    record_id=ctx.record_id,
                                    expected_generation=ctx.claim_generation,
                                    expected_locked_until=ctx.link_locked_until,
                                    error_message=f"[MAX_ATTEMPTS_EXCEEDED] {clean_exc}",
                                    now=tx3_time,
                                )
                                if not cas_ok:
                                    logger.warning(
                                        "Max attempts fail CAS failed for record %s; lease likely expired or overtaken",
                                        ctx.record_id,
                                    )
                                failed_count += 1
                            else:
                                delay = calculate_backoff_delay(
                                    attempt=new_attempts,
                                    base_delay=self._settings.backoff_base_delay_sec,
                                    max_delay=self._settings.backoff_max_delay_sec,
                                    rng=rng,
                                )
                                retry_at = tx3_time + timedelta(seconds=delay)
                                cas_ok = retry_record_linking_cas(
                                    retry_session,
                                    record_id=ctx.record_id,
                                    expected_generation=ctx.claim_generation,
                                    expected_locked_until=ctx.link_locked_until,
                                    error_message=clean_exc,
                                    next_retry_at=retry_at,
                                    now=tx3_time,
                                )
                                if not cas_ok:
                                    logger.warning(
                                        "Transient retry CAS failed for record %s; lease likely expired or overtaken",
                                        ctx.record_id,
                                    )
                    except Exception as retry_exc:
                        clean_retry = sanitize_error_message(f"{retry_exc.__class__.__name__}: {retry_exc}")
                        logger.error("Failed to record transient retry for record %s: %s", ctx.record_id, clean_retry)

            duration_ms = max(0, int((time.perf_counter() - t_start) * 1000))
            completion_time = _resolve_now(now)
            self._record_heartbeat(completion_time, status="healthy", error_code=None)

            return EngineBatchResult(
                claimed_count=len(claimed_contexts),
                merged_count=merged_count,
                created_count=created_count,
                failed_count=failed_count,
                config_blocked_count=config_blocked_count,
                duration_ms=duration_ms,
            )

        except Exception as unhandled_exc:
            completion_time = _resolve_now(now)
            self._record_heartbeat(
                completion_time,
                status="error",
                error_code=HeartbeatErrorCode.WORKER_STALLED,
            )
            clean_fatal = sanitize_error_message(f"{unhandled_exc.__class__.__name__}: {unhandled_exc}")
            logger.error("Incident engine crashed unhandled: %s", clean_fatal)
            raise

    def recover_stale_locks(self, *, now: datetime | Callable[[], datetime] | None = None) -> int:
        """Recover expired linking leases via atomic CAS without blind overwrites."""
        current_time = _resolve_now(now)
        with session_scope(self._session_factory) as session:
            return recover_stale_linking_locks(
                session,
                max_attempts=self._settings.link_max_attempts,
                now=current_time,
            )

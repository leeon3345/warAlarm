"""Short-transaction multi-channel alert delivery worker with fencing CAS (T06).

Implements Blueprint Section 5.2, 6.3, 7.1, 7.2:
- Step 0: Recover expired processing leases via 2-step CAS (`recover_stale_outbox_locks`)
- Step 1 (TX1): Claim batch via `FOR UPDATE SKIP LOCKED` + monotonic `claim_generation += 1`, commit immediately
- Step 2 (Per-item):
  a) Pre-send lease budget & DB fencing check + prior-success short-circuit (short TX)
  b) External HTTP delivery via `NotificationChannelAdapter` with ZERO DB connections/locks held
  c) Post-HTTP atomic CAS persistence (`AlertDelivery` + `AlertOutbox` transition in short TX2)
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
import logging
import time
from typing import Any

import httpx
from sqlalchemy.orm import Session, sessionmaker

from war_alarm.collector.retry import calculate_backoff_delay
from war_alarm.config import Settings, get_settings
from war_alarm.db.models import AlertOutbox
from war_alarm.db.repositories import (
    claim_alert_outbox_batch,
    complete_alert_delivery_cas,
    get_notification_preferences,
    matches_notification_preferences,
    record_pipeline_stage_heartbeat,
    recover_stale_outbox_locks,
    requeue_dead_letter_alert,
    requeue_unprocessed_outbox_batch_cas,
    requeue_unprocessed_outbox_item_cas,
    verify_outbox_lease_before_send,
)
from war_alarm.db.session import session_scope
from war_alarm.domain.enums import AlertDeliveryResult, AlertOutboxStatus
from war_alarm.domain.keys import ensure_utc, utc_now
from war_alarm.monitoring.security import HeartbeatErrorCode
from war_alarm.notifier.base import (
    AlertMessage,
    ChannelSendResult,
    ClaimedOutboxContext,
    NotificationChannelAdapter,
    NotifierBatchResult,
    sanitize_error_message,
)
from war_alarm.notifier.mock_adapter import MockNotificationAdapter
from war_alarm.notifier.telegram_adapter import TelegramAdapter
from war_alarm.notifier.webhook_adapter import DiscordWebhookAdapter, SlackWebhookAdapter

logger = logging.getLogger(__name__)


def _resolve_now(now: datetime | Callable[[], datetime] | None) -> datetime:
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


def build_adapters_from_settings(
    settings: Settings | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, NotificationChannelAdapter]:
    """Instantiate configured channel adapters from `Settings` environment credentials."""
    cfg = settings or get_settings()
    adapters: dict[str, NotificationChannelAdapter] = {}

    if cfg.telegram_bot_token is not None and cfg.telegram_chat_id:
        tg = TelegramAdapter(
            bot_token=cfg.telegram_bot_token,
            chat_id=cfg.telegram_chat_id,
            api_base_url=cfg.telegram_api_base_url,
            connect_timeout_sec=cfg.alert_http_connect_timeout_sec,
            read_timeout_sec=cfg.alert_http_read_timeout_sec,
            write_timeout_sec=cfg.alert_http_write_timeout_sec,
            transport=transport,
        )
        adapters[tg.channel_name] = tg

    discord_specs = (
        ("discord", cfg.discord_webhook_url),
        ("discord:korea_security", getattr(cfg, "discord_korea_security_webhook_url", None)),
        ("discord:disaster", getattr(cfg, "discord_disaster_webhook_url", None)),
        ("discord:hybrid", getattr(cfg, "discord_hybrid_webhook_url", None)),
        ("discord:global", getattr(cfg, "discord_global_webhook_url", None)),
    )
    for ch_name, webhook_val in discord_specs:
        if webhook_val is not None:
            discord = DiscordWebhookAdapter(
                webhook_url=webhook_val,
                channel_name=ch_name,
                connect_timeout_sec=cfg.alert_http_connect_timeout_sec,
                read_timeout_sec=cfg.alert_http_read_timeout_sec,
                write_timeout_sec=cfg.alert_http_write_timeout_sec,
                transport=transport,
            )
            adapters[ch_name] = discord

    if cfg.slack_webhook_url is not None:
        slack = SlackWebhookAdapter(
            webhook_url=cfg.slack_webhook_url,
            connect_timeout_sec=cfg.alert_http_connect_timeout_sec,
            read_timeout_sec=cfg.alert_http_read_timeout_sec,
            write_timeout_sec=cfg.alert_http_write_timeout_sec,
            transport=transport,
        )
        adapters[slack.channel_name] = slack

    configured_channels = {c.strip().lower() for c in cfg.alert_channels if c.strip()}
    if cfg.environment != "production" and "mock" in configured_channels:
        adapters["mock"] = MockNotificationAdapter(channel_name="mock")

    return adapters


class NotificationWorker:
    """Production alert outbox worker dispatching crisis notifications across channels."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        adapters: Mapping[str, NotificationChannelAdapter]
        | Sequence[NotificationChannelAdapter]
        | None = None,
        settings: Settings | None = None,
        watchdog: Any = None,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings or get_settings()
        self._watchdog = watchdog
        self._adapters: dict[str, NotificationChannelAdapter] = {}

        if adapters is None:
            self._adapters = build_adapters_from_settings(self._settings)
        elif isinstance(adapters, Mapping):
            for key, adapter in adapters.items():
                self._adapters[key.strip().lower()] = adapter
        else:
            for adapter in adapters:
                self.register_adapter(adapter)

    def register_adapter(self, adapter: NotificationChannelAdapter) -> None:
        """Register or replace an adapter for `adapter.channel_name`."""
        self._adapters[adapter.channel_name.strip().lower()] = adapter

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
                        "notifier",
                        status=status,
                        error_code=error_code,
                        now=now,
                    )
            except Exception as exc:
                clean_err = sanitize_error_message(f"{exc.__class__.__name__}: {exc}")
                logger.warning("Failed to persist notifier stage heartbeat: %s", clean_err)

        if self._watchdog is not None:
            self._watchdog.record_stage_cycle("notifier", now=now)

    def recover_stale_locks(
        self,
        *,
        now: datetime | Callable[[], datetime] | None = None,
    ) -> int:
        """Recover expired processing leases via atomic 2-step CAS."""
        current_time = _resolve_now(now)
        with session_scope(self._session_factory) as session:
            return recover_stale_outbox_locks(
                session,
                max_attempts=self._settings.alert_max_attempts,
                now=current_time,
            )

    def claim_batch(
        self,
        session: Session,
        *,
        batch_size: int | None = None,
        lock_timeout_sec: int | None = None,
        now: datetime | Callable[[], datetime] | None = None,
    ) -> list[ClaimedOutboxContext]:
        """TX1 helper: Claim eligible `AlertOutbox` rows and return immutable fencing contexts."""
        claim_time = _resolve_now(now)
        effective_batch = batch_size or self._settings.alert_batch_size
        effective_timeout = lock_timeout_sec or self._settings.alert_lock_timeout_sec

        rows = claim_alert_outbox_batch(
            session,
            batch_size=effective_batch,
            lock_duration_seconds=effective_timeout,
            max_attempts=self._settings.alert_max_attempts,
            now=claim_time,
        )
        return [ClaimedOutboxContext.from_orm_row(row) for row in rows]

    def requeue_dead_letter(
        self,
        outbox_id: int,
        *,
        now: datetime | Callable[[], datetime] | None = None,
    ) -> AlertOutbox:
        """Manually re-queue a `dead_letter` job while preserving `claim_generation` monotonicity."""
        current_time = _resolve_now(now)
        with session_scope(self._session_factory) as session:
            return requeue_dead_letter_alert(
                session,
                outbox_id=outbox_id,
                now=current_time,
            )

    def _compute_next_retry_at(
        self,
        *,
        attempt_number: int,
        retry_after_seconds: int | None,
        base_time: datetime,
        rng: Callable[[float, float], float] | None = None,
    ) -> datetime:
        if retry_after_seconds is not None and retry_after_seconds > 0:
            delay = float(min(retry_after_seconds, self._settings.alert_max_retry_after_sec))
        else:
            delay = calculate_backoff_delay(
                attempt=attempt_number,
                base_delay=self._settings.backoff_base_delay_sec,
                max_delay=self._settings.backoff_max_delay_sec,
                rng=rng,
            )
        return base_time + timedelta(seconds=delay)

    def run_once(
        self,
        *,
        batch_size: int | None = None,
        lock_timeout_sec: int | None = None,
        recover_stale: bool = True,
        now: datetime | Callable[[], datetime] | None = None,
        rng: Callable[[float, float], float] | None = None,
    ) -> NotifierBatchResult:
        """Execute one complete stale-recovery -> short-TX claim -> HTTP send -> short-TX CAS cycle."""
        t_start = time.perf_counter()
        effective_timeout = lock_timeout_sec or self._settings.alert_lock_timeout_sec
        http_budget_sec = (
            self._settings.alert_http_connect_timeout_sec
            + self._settings.alert_http_read_timeout_sec
        )

        try:
            # Step 0: Recover expired processing leases from crashed workers
            recovered_stale_count = (
                self.recover_stale_locks(now=now) if recover_stale else 0
            )

            # Step 1 (TX1): Short claim transaction — commits immediately before external HTTP calls
            with session_scope(self._session_factory) as claim_session:
                claimed_contexts = self.claim_batch(
                    claim_session,
                    batch_size=batch_size,
                    lock_timeout_sec=effective_timeout,
                    now=now,
                )

            if not claimed_contexts:
                completion_time = _resolve_now(now)
                self._record_heartbeat(completion_time, status="healthy", error_code=None)
                duration_ms = max(0, int((time.perf_counter() - t_start) * 1000))
                return NotifierBatchResult(
                    recovered_stale_count=recovered_stale_count,
                    claimed_count=0,
                    duration_ms=duration_ms,
                )

            sent_count = 0
            retry_scheduled_count = 0
            dead_letter_count = 0
            fencing_aborted_count = 0
            dedup_short_circuited_count = 0
            budget_requeued_count = 0

            # Step 2: Process each claimed outbox job without holding DB locks across external HTTP I/O
            for idx, ctx in enumerate(claimed_contexts):
                channel_key = ctx.channel.strip().lower()
                adapter = self._adapters.get(channel_key)

                # Determine worst-case HTTP duration and required lease budget (HTTP duration + safety margin)
                if adapter is not None and hasattr(adapter, "worst_case_duration_sec"):
                    channel_http_duration = adapter.worst_case_duration_sec
                else:
                    channel_http_duration = self._settings.worst_case_alert_http_duration_sec

                required_budget_sec = channel_http_duration + self._settings.alert_safety_margin_sec

                # Check 1: Pre-DB check using fresh timestamp
                pre_db_time = _resolve_now(now)
                if ctx.locked_until <= pre_db_time:
                    logger.warning(
                        "Aborting outbox %d (gen=%d) before DB check: lease already expired (locked_until=%s, now=%s). "
                        "Safely requeuing unattempted remaining batch items via CAS to preserve attempt_count.",
                        ctx.outbox_id,
                        ctx.claim_generation,
                        ctx.locked_until,
                        pre_db_time,
                    )
                    remaining_to_requeue = claimed_contexts[idx:]
                    with session_scope(self._session_factory) as req_session:
                        requeued = requeue_unprocessed_outbox_batch_cas(
                            req_session,
                            contexts=remaining_to_requeue,
                            reason="EXPIRED_LEASE_PRE_DB",
                            now=pre_db_time,
                        )
                    budget_requeued_count += requeued
                    fencing_aborted_count += (len(remaining_to_requeue) - requeued)
                    break

                remaining_pre_db = (ctx.locked_until - pre_db_time).total_seconds()
                if remaining_pre_db < required_budget_sec:
                    logger.warning(
                        "Aborting outbox %d (gen=%d) before DB check: insufficient remaining lease "
                        "(%.2fs < required budget %.2fs). Proactively requeuing remaining batch items via CAS.",
                        ctx.outbox_id,
                        ctx.claim_generation,
                        remaining_pre_db,
                        required_budget_sec,
                    )
                    remaining_to_requeue = claimed_contexts[idx:]
                    with session_scope(self._session_factory) as req_session:
                        requeued = requeue_unprocessed_outbox_batch_cas(
                            req_session,
                            contexts=remaining_to_requeue,
                            reason="INSUFFICIENT_LEASE_BUDGET_PRE_DB",
                            now=pre_db_time,
                        )
                    budget_requeued_count += requeued
                    fencing_aborted_count += (len(remaining_to_requeue) - requeued)
                    break

                # DB check: verify fencing token in DB and short-circuit if prior wire attempt succeeded
                current_prefs: dict[str, Any] = {}
                with session_scope(self._session_factory) as pre_session:
                    lease_valid, prior_success = verify_outbox_lease_before_send(
                        pre_session,
                        outbox_id=ctx.outbox_id,
                        expected_generation=ctx.claim_generation,
                        expected_locked_until=ctx.locked_until,
                        now=pre_db_time,
                    )
                    if lease_valid and prior_success is None:
                        current_prefs = get_notification_preferences(
                            pre_session,
                            channel_id=ctx.channel,
                        )

                if not lease_valid:
                    logger.warning(
                        "Fencing token lost for outbox %d (gen=%d) during DB check; skipping external call.",
                        ctx.outbox_id,
                        ctx.claim_generation,
                    )
                    fencing_aborted_count += 1
                    continue

                if prior_success is not None:
                    logger.info(
                        "Short-circuited duplicate external send for outbox %d using prior SUCCESS delivery %d.",
                        ctx.outbox_id,
                        prior_success.id,
                    )
                    dedup_short_circuited_count += 1
                    sent_count += 1
                    continue

                # Check 2: Post-DB pre-send check using fresh timestamp RIGHT BEFORE HTTP call!
                pre_send_time = _resolve_now(now)
                if ctx.locked_until <= pre_send_time:
                    logger.warning(
                        "Aborting outbox %d (gen=%d) right before HTTP send: lease expired during DB check "
                        "(locked_until=%s <= now=%s). Safely requeuing unattempted remaining batch items via CAS.",
                        ctx.outbox_id,
                        ctx.claim_generation,
                        ctx.locked_until,
                        pre_send_time,
                    )
                    remaining_to_requeue = claimed_contexts[idx:]
                    with session_scope(self._session_factory) as req_session:
                        requeued = requeue_unprocessed_outbox_batch_cas(
                            req_session,
                            contexts=remaining_to_requeue,
                            reason="EXPIRED_LEASE_PRE_SEND",
                            now=pre_send_time,
                        )
                    budget_requeued_count += requeued
                    fencing_aborted_count += (len(remaining_to_requeue) - requeued)
                    break

                remaining_pre_send = (ctx.locked_until - pre_send_time).total_seconds()
                if remaining_pre_send < required_budget_sec:
                    logger.warning(
                        "Aborting outbox %d (gen=%d) right before HTTP send: insufficient remaining lease "
                        "(%.2fs < required budget %.2fs). Proactively requeuing remaining batch items via CAS.",
                        ctx.outbox_id,
                        ctx.claim_generation,
                        remaining_pre_send,
                        required_budget_sec,
                    )
                    remaining_to_requeue = claimed_contexts[idx:]
                    with session_scope(self._session_factory) as req_session:
                        requeued = requeue_unprocessed_outbox_batch_cas(
                            req_session,
                            contexts=remaining_to_requeue,
                            reason="INSUFFICIENT_LEASE_BUDGET_PRE_SEND",
                            now=pre_send_time,
                        )
                    budget_requeued_count += requeued
                    fencing_aborted_count += (len(remaining_to_requeue) - requeued)
                    break

                # External HTTP delivery phase (NO database session or row lock held)
                payload_dict = ctx.payload if isinstance(ctx.payload, Mapping) else {}
                pref_allowed, pref_reason = matches_notification_preferences(
                    current_prefs,
                    severity=str(payload_dict.get("severity") or "caution"),
                    risk_domain=payload_dict.get("risk_domain"),
                    incident_type=payload_dict.get("incident_type"),
                    theater=payload_dict.get("theater"),
                    region=payload_dict.get("region"),
                    title=str(payload_dict.get("title") or ""),
                    summary=payload_dict.get("summary"),
                )
                if not pref_allowed:
                    logger.info(
                        "Skipping outbox %d delivery by operator preference (%s)",
                        ctx.outbox_id,
                        pref_reason,
                    )
                    send_result = ChannelSendResult(
                        result=AlertDeliveryResult.SUCCESS,
                        external_message_id=f"suppressed:{pref_reason}",
                        http_status=None,
                        duration_ms=0,
                        error_message=None,
                    )
                elif adapter is None:
                    send_result = ChannelSendResult(
                        result=AlertDeliveryResult.PERMANENT_FAILURE,
                        http_status=None,
                        duration_ms=0,
                        error_message=(
                            f"[CHANNEL_NOT_CONFIGURED] No notification adapter registered for channel {ctx.channel!r}"
                        ),
                    )
                else:
                    alert_msg = AlertMessage.from_outbox_context(ctx)
                    t_send = time.perf_counter()
                    try:
                        send_result = adapter.send(alert_msg)
                    except Exception as exc:
                        elapsed_ms = max(0, int((time.perf_counter() - t_send) * 1000))
                        send_result = ChannelSendResult(
                            result=AlertDeliveryResult.TRANSIENT_FAILURE,
                            http_status=None,
                            duration_ms=elapsed_ms,
                            error_message=sanitize_error_message(
                                f"Unhandled adapter exception ({adapter.channel_name}): {exc}"
                            ),
                        )

                # Post-HTTP short CAS transaction (TX2): atomically persist AlertDelivery + AlertOutbox transition
                post_time = _resolve_now(now)
                next_retry_at: datetime | None = None
                if send_result.result == AlertDeliveryResult.TRANSIENT_FAILURE:
                    next_retry_at = self._compute_next_retry_at(
                        attempt_number=ctx.attempt_count + 1,
                        retry_after_seconds=send_result.retry_after_seconds,
                        base_time=post_time,
                        rng=rng,
                    )

                sanitized_err = sanitize_error_message(send_result.error_message)
                with session_scope(self._session_factory) as post_session:
                    cas_applied, updated_outbox, _ = complete_alert_delivery_cas(
                        post_session,
                        outbox_id=ctx.outbox_id,
                        expected_generation=ctx.claim_generation,
                        expected_locked_until=ctx.locked_until,
                        result=send_result.result,
                        max_attempts=self._settings.alert_max_attempts,
                        next_retry_at=next_retry_at,
                        external_message_id=send_result.external_message_id,
                        http_status=send_result.http_status,
                        duration_ms=send_result.duration_ms,
                        error_message=sanitized_err,
                        attempted_at=post_time,
                    )

                if not cas_applied or updated_outbox is None:
                    logger.warning(
                        "Post-HTTP CAS rejected for outbox %d (gen=%d); forensic AlertDelivery recorded without mutating AlertOutbox.",
                        ctx.outbox_id,
                        ctx.claim_generation,
                    )
                    fencing_aborted_count += 1
                elif updated_outbox.status == AlertOutboxStatus.SENT:
                    sent_count += 1
                elif updated_outbox.status == AlertOutboxStatus.DEAD_LETTER:
                    dead_letter_count += 1
                elif updated_outbox.status == AlertOutboxStatus.RETRY_WAIT:
                    retry_scheduled_count += 1

            duration_ms = max(0, int((time.perf_counter() - t_start) * 1000))
            completion_time = _resolve_now(now)
            self._record_heartbeat(completion_time, status="healthy", error_code=None)

            return NotifierBatchResult(
                recovered_stale_count=recovered_stale_count,
                claimed_count=len(claimed_contexts),
                sent_count=sent_count,
                retry_scheduled_count=retry_scheduled_count,
                dead_letter_count=dead_letter_count,
                fencing_aborted_count=fencing_aborted_count,
                dedup_short_circuited_count=dedup_short_circuited_count,
                budget_requeued_count=budget_requeued_count,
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
            logger.error("Notifier worker crashed unhandled: %s", clean_fatal)
            raise

"""Comprehensive unit and PostgreSQL integration tests for T06 Alert Outbox and Multi-Channel Notifier.

Validates:
1. Strict zero-external-network guarantee (`autouse` guard blocking real `httpx.HTTPTransport` calls)
2. `AlertOutbox` state machine (`pending` -> `processing` -> `sent` / `retry_wait` -> `dead_letter`),
   `FOR UPDATE SKIP LOCKED` concurrent batch claiming, `claim_generation` fencing token, and 2-step stale lease CAS
3. `TelegramAdapter`, `DiscordWebhookAdapter`, `SlackWebhookAdapter` via `AsyncMockTransport` and `MockNotificationAdapter`
   (timeouts, 429 `Retry-After`, 5xx backoff, 400/401/403/404 permanent failure quarantine, secret redaction)
4. Atomic persistence of `AlertDelivery` (`external_message_id`, `http_status`, `duration_ms`),
   zombie wire-success short-circuit deduplication, and T05 -> T06 end-to-end idempotency on `war_alarm_test`
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
import json
import time
from typing import Any

import httpx
from pydantic import SecretStr, ValidationError
import pytest
from sqlalchemy import BigInteger, Integer, create_engine, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm.config import Settings
from war_alarm.db.base import Base
from war_alarm.db.models import (
    AlertDelivery,
    AlertOutbox,
    Incident,
    Source,
    SourceRecord,
)
from war_alarm.db.repositories import (
    claim_alert_outbox_batch,
    complete_alert_delivery_cas,
    record_assessment_and_enqueue_alerts,
    recover_stale_outbox_locks,
    requeue_unprocessed_outbox_batch_cas,
    requeue_unprocessed_outbox_item_cas,
    verify_outbox_lease_before_send,
)
from war_alarm.db.session import session_scope
from war_alarm.domain.enums import (
    AlertDeliveryResult,
    AlertOutboxStatus,
    AssessmentAction,
    IncidentStatus,
    LinkStatus,
    NormalizationStatus,
    ParserType,
    RecordProcessingStatus,
    SeverityLevel,
    SourceType,
    VerificationStatus,
)
from war_alarm.domain.keys import ensure_utc
from war_alarm.domain.models import AlertOutboxItemInput, AssessmentDecision
from war_alarm.engine.service import IncidentEngineService
from war_alarm.notifier import (
    AlertMessage,
    ChannelSendResult,
    ClaimedOutboxContext,
    DiscordWebhookAdapter,
    MockNotificationAdapter,
    NotificationWorker,
    SlackWebhookAdapter,
    TelegramAdapter,
    build_adapters_from_settings,
    classify_http_status,
    execute_http_request_with_deadline,
    sanitize_error_message,
)
from war_alarm.pipeline.base import NormalizedIncidentCandidate


# =============================================================================
# 0. Strict Autouse Guard: Block All Real External HTTP Network Calls
# =============================================================================


@pytest.fixture(autouse=True)
def _block_real_external_http(monkeypatch: pytest.MonkeyPatch) -> None:
    """Guarantee zero real external HTTP socket traffic across all unit and integration tests."""

    def _forbidden_sync_request(self: Any, request: httpx.Request) -> httpx.Response:
        pytest.fail(
            f"Forbidden real external HTTP request attempted to {request.method} {request.url}. "
            "Inject AsyncMockTransport or MockNotificationAdapter."
        )

    async def _forbidden_async_request(self: Any, request: httpx.Request) -> httpx.Response:
        pytest.fail(
            f"Forbidden real external HTTP request attempted to {request.method} {request.url}. "
            "Inject AsyncMockTransport or MockNotificationAdapter."
        )

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _forbidden_sync_request)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _forbidden_async_request)


class AsyncMockTransport(httpx.AsyncBaseTransport):
    """Purely asynchronous test transport ensuring zero event-loop blocking on deadline-enforced paths."""

    def __init__(
        self,
        handler: Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]],
    ) -> None:
        self._handler = handler
        self.closed = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        res = self._handler(request)
        if hasattr(res, "__await__"):
            res = await res
        return res

    async def aclose(self) -> None:
        self.closed = True


def _create_sqlite_session_factory() -> sessionmaker[Session]:
    """Create an isolated in-memory SQLite sessionmaker without leaving global Base.metadata mutated."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    original_types: list[tuple[Any, Any]] = []
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(
                col.type, "_variant_mapping", {}
            ):
                original_types.append((col, col.type))
                col.type = col.type.with_variant(Integer, "sqlite")
    try:
        Base.metadata.create_all(bind=engine)
    finally:
        for col, orig_type in original_types:
            col.type = orig_type

    return sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )


def _seed_incident(session: Session, *, title: str = "인천 백령도 주민 대피령 발령") -> Incident:
    now = datetime(2026, 11, 1, 12, 0, 0, tzinfo=timezone.utc)
    inc = Incident(
        representative_title=title,
        summary="행정안전부 공식 주민 대피 공지",
        incident_type="evacuation",
        region="인천",
        first_observed_at=now,
        last_observed_at=now,
        severity=SeverityLevel.CRITICAL,
        verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
        status=IncidentStatus.ACTIVE,
        created_at=now,
        updated_at=now,
    )
    session.add(inc)
    session.flush()
    return inc


def _make_sample_message(
    *,
    outbox_id: int = 10,
    incident_id: int = 1,
    channel: str = "telegram",
    title: str = "인천 백령도 주민 대피령 발령 [특수문자: _*[]()_ 테스트]",
) -> AlertMessage:
    return AlertMessage(
        outbox_id=outbox_id,
        incident_id=incident_id,
        channel=channel,
        idempotency_key=f"alert:{incident_id}:{channel}:urgent_alert:v1:initial",
        title=title,
        severity="critical",
        verification="official_confirmed",
        action="urgent_alert",
        region="인천",
        change_identifier="initial",
        decision_reason="[R001] Official evacuation directive confirmed",
    )


# =============================================================================
# 1. Pure Unit Tests: Message Explainability, HTTP Classification, Secret Redaction
# =============================================================================


def test_real_network_transport_is_strictly_blocked_by_autouse_guard() -> None:
    """Verify forgetting AsyncMockTransport fails immediately before any packet leaves the host."""
    adapter = TelegramAdapter(bot_token="123456:TEST_TOKEN", chat_id="-10012345")
    msg = _make_sample_message()
    with pytest.raises(pytest.fail.Exception, match="Forbidden real external HTTP request"):
        adapter.send(msg)


def test_alert_message_preserves_three_axis_explainability_and_special_chars() -> None:
    msg = _make_sample_message()
    rendered = msg.format_plain_text()
    assert "[긴급 경보 | 공식 기관 확인]" in rendered
    assert "심각도: 긴급(CRITICAL)" in rendered
    assert "사실 확인: 공식 기관 확인" in rendered
    assert "지역: 인천" in rendered
    assert "[R001] Official evacuation directive confirmed" in rendered
    assert "[특수문자: _*[]()_ 테스트]" in rendered

    unverified_msg = AlertMessage(
        outbox_id=11,
        incident_id=2,
        channel="slack",
        idempotency_key="alert:2:slack:standard_alert:v1:initial",
        title="단일 매체 미확인 보고",
        severity="high",
        verification="single_source",
        action="standard_alert",
    )
    assert "단일 출처 보고 (교차 확인 전)" in unverified_msg.format_plain_text()


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (200, AlertDeliveryResult.SUCCESS),
        (201, AlertDeliveryResult.SUCCESS),
        (204, AlertDeliveryResult.SUCCESS),
        (408, AlertDeliveryResult.TRANSIENT_FAILURE),
        (429, AlertDeliveryResult.TRANSIENT_FAILURE),
        (500, AlertDeliveryResult.TRANSIENT_FAILURE),
        (502, AlertDeliveryResult.TRANSIENT_FAILURE),
        (503, AlertDeliveryResult.TRANSIENT_FAILURE),
        (504, AlertDeliveryResult.TRANSIENT_FAILURE),
        (400, AlertDeliveryResult.PERMANENT_FAILURE),
        (401, AlertDeliveryResult.PERMANENT_FAILURE),
        (403, AlertDeliveryResult.PERMANENT_FAILURE),
        (404, AlertDeliveryResult.PERMANENT_FAILURE),
        (422, AlertDeliveryResult.PERMANENT_FAILURE),
    ],
)
def test_classify_http_status_separates_2xx_transient_and_permanent_4xx(
    status_code: int,
    expected: AlertDeliveryResult,
) -> None:
    assert classify_http_status(status_code) == expected


def test_sanitize_error_message_redacts_telegram_discord_slack_and_auth_secrets() -> None:
    raw_err = (
        "Failed POST https://api.telegram.org/bot998877:AAH-SuperSecretBotToken123/sendMessage "
        "and https://discord.com/api/webhooks/123456789/DiscordSecretPathToken?wait=true "
        "and https://hooks.slack.com/services/T0001/B0002/SlackSecretWebhookKey "
        "with Authorization: Bearer my-raw-jwt-secret"
    )
    cleaned = sanitize_error_message(raw_err, extra_secrets=["CustomExtraSecret999"])
    assert cleaned is not None
    assert "AAH-SuperSecretBotToken123" not in cleaned
    assert "DiscordSecretPathToken" not in cleaned
    assert "SlackSecretWebhookKey" not in cleaned
    assert "my-raw-jwt-secret" not in cleaned
    assert "/bot***REDACTED***/sendMessage" in cleaned
    assert "***REDACTED***" in cleaned


# =============================================================================
# 2. Adapter Protocol Tests via AsyncMockTransport & MockNotificationAdapter
# =============================================================================


def test_telegram_adapter_success_extracts_message_id_and_disables_preview() -> None:
    captured_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        body = json.loads(request.content.decode("utf-8"))
        assert body["chat_id"] == "-100999888"
        assert body["link_preview_options"] == {"is_disabled": True}
        assert "긴급 경보" in body["text"]
        return httpx.Response(
            200,
            json={"ok": True, "result": {"message_id": 54321, "chat": {"id": -100999888}}},
        )

    adapter = TelegramAdapter(
        bot_token=SecretStr("777777:TG_SECRET_TOKEN"),
        chat_id="-100999888",
        transport=AsyncMockTransport(handler),
    )
    res = adapter.send(_make_sample_message())
    assert len(captured_requests) == 1
    assert res.result == AlertDeliveryResult.SUCCESS
    assert res.http_status == 200
    assert res.external_message_id == "54321"
    assert res.duration_ms >= 0
    assert res.error_message is None


def test_telegram_adapter_429_honors_json_parameters_retry_after_and_header_fallback() -> None:
    # 1. JSON parameters.retry_after takes precedence
    def handler_json_429(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"Retry-After": "120"},
            json={
                "ok": False,
                "error_code": 429,
                "description": "Too Many Requests: retry after 37",
                "parameters": {"retry_after": 37},
            },
        )

    adapter_1 = TelegramAdapter(
        bot_token="777:SECRET_TG",
        chat_id="-1001",
        transport=AsyncMockTransport(handler_json_429),
    )
    res_1 = adapter_1.send(_make_sample_message())
    assert res_1.result == AlertDeliveryResult.TRANSIENT_FAILURE
    assert res_1.http_status == 429
    assert res_1.retry_after_seconds == 37

    # 2. Header fallback when JSON body lacks parameters.retry_after
    def handler_header_429(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "55"}, text="Rate limit gateway")

    adapter_2 = TelegramAdapter(
        bot_token="777:SECRET_TG",
        chat_id="-1001",
        transport=AsyncMockTransport(handler_header_429),
    )
    res_2 = adapter_2.send(_make_sample_message())
    assert res_2.result == AlertDeliveryResult.TRANSIENT_FAILURE
    assert res_2.http_status == 429
    assert res_2.retry_after_seconds == 55


def test_telegram_adapter_5xx_timeout_malformed_200_and_4xx_permanent_redaction() -> None:
    secret_tok = "888888:TOP_SECRET_BOT_KEY"

    # Timeout -> TRANSIENT_FAILURE + secret redacted
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(f"Timed out reading {request.url}", request=request)

    tg_timeout = TelegramAdapter(
        bot_token=secret_tok,
        chat_id="-1001",
        transport=AsyncMockTransport(timeout_handler),
    )
    r_timeout = tg_timeout.send(_make_sample_message())
    assert r_timeout.result == AlertDeliveryResult.TRANSIENT_FAILURE
    assert r_timeout.http_status is None
    assert r_timeout.error_message is not None
    assert secret_tok not in r_timeout.error_message
    assert "***REDACTED***" in r_timeout.error_message

    # HTTP 503 -> TRANSIENT_FAILURE
    tg_503 = TelegramAdapter(
        bot_token=secret_tok,
        chat_id="-1001",
        transport=AsyncMockTransport(lambda req: httpx.Response(503, text="Service Unavailable")),
    )
    r_503 = tg_503.send(_make_sample_message())
    assert r_503.result == AlertDeliveryResult.TRANSIENT_FAILURE
    assert r_503.http_status == 503

    # HTTP 200 with broken proxy HTML -> TRANSIENT_FAILURE
    tg_bad_200 = TelegramAdapter(
        bot_token=secret_tok,
        chat_id="-1001",
        transport=AsyncMockTransport(lambda req: httpx.Response(200, text="<html>Proxy glitch</html>")),
    )
    r_bad_200 = tg_bad_200.send(_make_sample_message())
    assert r_bad_200.result == AlertDeliveryResult.TRANSIENT_FAILURE
    assert r_bad_200.http_status == 200

    # HTTP 400 / 401 / 404 -> PERMANENT_FAILURE
    for code, desc in [(400, "Bad Request: chat not found"), (401, "Unauthorized"), (404, "Not Found")]:
        tg_4xx = TelegramAdapter(
            bot_token=secret_tok,
            chat_id="-1001",
            transport=AsyncMockTransport(
                lambda req, c=code, d=desc: httpx.Response(
                    c, json={"ok": False, "error_code": c, "description": d}
                )
            ),
        )
        r_4xx = tg_4xx.send(_make_sample_message())
        assert r_4xx.result == AlertDeliveryResult.PERMANENT_FAILURE
        assert r_4xx.http_status == code
        assert r_4xx.error_message is not None
        assert secret_tok not in r_4xx.error_message


def test_discord_webhook_adapter_wait_param_idempotency_header_200_204_429_and_4xx() -> None:
    discord_url = "https://discord.com/api/webhooks/11223344/DISCORD_SECRET_XYZ"
    msg = _make_sample_message(channel="discord")

    def ok_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params.get("wait") == "true"
        assert request.headers.get("x-idempotency-key") == msg.idempotency_key
        payload = json.loads(request.content.decode("utf-8"))
        assert len(payload["embeds"]) == 1
        return httpx.Response(200, json={"id": "998877665544332211"})

    adapter = DiscordWebhookAdapter(
        webhook_url=SecretStr(discord_url),
        transport=AsyncMockTransport(ok_handler),
    )
    res_ok = adapter.send(msg)
    assert res_ok.result == AlertDeliveryResult.SUCCESS
    assert res_ok.http_status == 200
    assert res_ok.external_message_id == "998877665544332211"

    # 204 No Content fallback
    res_204 = DiscordWebhookAdapter(
        webhook_url=discord_url,
        transport=AsyncMockTransport(lambda req: httpx.Response(204)),
    ).send(msg)
    assert res_204.result == AlertDeliveryResult.SUCCESS
    assert res_204.http_status == 204
    assert res_204.external_message_id is None

    # 429 float retry_after in Discord JSON -> rounded up to integer seconds
    res_429 = DiscordWebhookAdapter(
        webhook_url=discord_url,
        transport=AsyncMockTransport(
            lambda req: httpx.Response(
                429, json={"message": "You are being rate limited.", "retry_after": 2.35}
            )
        ),
    ).send(msg)
    assert res_429.result == AlertDeliveryResult.TRANSIENT_FAILURE
    assert res_429.http_status == 429
    assert res_429.retry_after_seconds == 3

    # 404 Unknown Webhook -> PERMANENT_FAILURE & secret redacted on timeout
    res_404 = DiscordWebhookAdapter(
        webhook_url=discord_url,
        transport=AsyncMockTransport(
            lambda req: httpx.Response(404, json={"message": "Unknown Webhook"})
        ),
    ).send(msg)
    assert res_404.result == AlertDeliveryResult.PERMANENT_FAILURE
    assert res_404.http_status == 404

    res_timeout = DiscordWebhookAdapter(
        webhook_url=discord_url,
        transport=AsyncMockTransport(
            lambda req: (_ for _ in ()).throw(
                httpx.ConnectTimeout(f"Connect timeout to {req.url}", request=req)
            )
        ),
    ).send(msg)
    assert res_timeout.result == AlertDeliveryResult.TRANSIENT_FAILURE
    assert res_timeout.error_message is not None
    assert "DISCORD_SECRET_XYZ" not in res_timeout.error_message


def test_slack_webhook_adapter_plain_ok_header_req_id_and_error_envelopes() -> None:
    slack_url = "https://hooks.slack.com/services/T123/B456/SLACK_SECRET_ABC"
    msg = _make_sample_message(channel="slack")

    def slack_ok_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("x-idempotency-key") == msg.idempotency_key
        body = json.loads(request.content.decode("utf-8"))
        assert "blocks" in body and "text" in body
        return httpx.Response(200, headers={"x-slack-req-id": "req-slack-001"}, text="ok")

    res_ok = SlackWebhookAdapter(
        webhook_url=SecretStr(slack_url),
        transport=AsyncMockTransport(slack_ok_handler),
    ).send(msg)
    assert res_ok.result == AlertDeliveryResult.SUCCESS
    assert res_ok.http_status == 200
    assert res_ok.external_message_id == "req-slack-001"

    # HTTP 200 with {"ok": false, "error": "channel_not_found"} -> PERMANENT_FAILURE
    res_perm = SlackWebhookAdapter(
        webhook_url=slack_url,
        transport=AsyncMockTransport(
            lambda req: httpx.Response(200, json={"ok": False, "error": "channel_not_found"})
        ),
    ).send(msg)
    assert res_perm.result == AlertDeliveryResult.PERMANENT_FAILURE

    # Unconfigured credentials -> immediate PERMANENT_FAILURE with zero network calls
    assert TelegramAdapter(bot_token="", chat_id="123").send(msg).result == AlertDeliveryResult.PERMANENT_FAILURE
    assert SlackWebhookAdapter(webhook_url="").send(msg).result == AlertDeliveryResult.PERMANENT_FAILURE


def test_build_adapters_from_settings_registers_configured_channels() -> None:
    cfg = Settings(
        telegram_bot_token=SecretStr("111:AAA"),
        telegram_chat_id="-100777",
        discord_webhook_url=SecretStr("https://discord.com/api/webhooks/1/tok"),
        slack_webhook_url=SecretStr("https://hooks.slack.com/services/T/B/S"),
    )
    dummy_transport = AsyncMockTransport(lambda req: httpx.Response(204))
    adapters = build_adapters_from_settings(cfg, transport=dummy_transport)
    assert set(adapters.keys()) == {"telegram", "discord", "slack"}


# =============================================================================
# 3. Worker State Machine, Fencing CAS, Stale Lease Recovery & Deduplication
# =============================================================================


def test_worker_retry_wait_429_retry_after_and_atomic_delivery_telemetry() -> None:
    session_factory = _create_sqlite_session_factory()
    t0 = datetime(2026, 11, 1, 12, 0, 0, tzinfo=timezone.utc)

    with session_scope(session_factory) as session:
        inc = _seed_incident(session)
        outbox = AlertOutbox(
            incident_id=inc.id,
            channel="telegram",
            idempotency_key="alert:1:telegram:urgent_alert:v1:initial",
            status=AlertOutboxStatus.PENDING,
            claim_generation=0,
            attempt_count=0,
            next_attempt_at=t0,
            payload={
                "incident_id": inc.id,
                "title": inc.representative_title,
                "severity": "critical",
                "verification": "official_confirmed",
                "action": "urgent_alert",
                "region": "인천",
            },
            created_at=t0,
            updated_at=t0,
        )
        session.add(outbox)
        session.flush()
        outbox_id = outbox.id

    mock_tg = MockNotificationAdapter(
        channel_name="telegram",
        outcomes=[
            ChannelSendResult(
                result=AlertDeliveryResult.TRANSIENT_FAILURE,
                http_status=502,
                duration_ms=85,
                error_message="HTTP 502 Bad Gateway",
            ),
            ChannelSendResult(
                result=AlertDeliveryResult.TRANSIENT_FAILURE,
                http_status=429,
                retry_after_seconds=45,
                duration_ms=32,
                error_message="HTTP 429 Too Many Requests",
            ),
            ChannelSendResult(
                result=AlertDeliveryResult.SUCCESS,
                http_status=200,
                external_message_id="tg-9001",
                duration_ms=41,
            ),
        ],
    )
    cfg = Settings(alert_max_attempts=5, backoff_base_delay_sec=10.0, backoff_max_delay_sec=300.0)
    worker = NotificationWorker(session_factory, adapters=[mock_tg], settings=cfg)

    # Attempt 1 at t0 -> 502 transient failure -> deterministic rng selects full cap (10s)
    r1 = worker.run_once(now=t0, rng=lambda lo, hi: hi)
    assert r1.claimed_count == 1
    assert r1.retry_scheduled_count == 1

    with session_scope(session_factory) as session:
        row = session.get(AlertOutbox, outbox_id)
        assert row is not None
        assert row.status == AlertOutboxStatus.RETRY_WAIT
        assert row.claim_generation == 1
        assert row.attempt_count == 1
        assert row.locked_until is None
        assert ensure_utc(row.next_attempt_at) == t0 + timedelta(seconds=10)

    # Premature poll at t0 + 5s -> must claim 0 items
    r_early = worker.run_once(now=t0 + timedelta(seconds=5))
    assert r_early.claimed_count == 0
    assert mock_tg.call_count == 1

    # Attempt 2 at t0 + 10s -> 429 with retry_after_seconds=45 (overrides backoff!)
    t2 = t0 + timedelta(seconds=10)
    r2 = worker.run_once(now=t2, rng=lambda lo, hi: hi)
    assert r2.claimed_count == 1
    assert r2.retry_scheduled_count == 1

    with session_scope(session_factory) as session:
        row = session.get(AlertOutbox, outbox_id)
        assert row is not None
        assert row.status == AlertOutboxStatus.RETRY_WAIT
        assert row.claim_generation == 2
        assert row.attempt_count == 2
        assert ensure_utc(row.next_attempt_at) == t2 + timedelta(seconds=45)

    # Attempt 3 at t2 + 45s -> 200 OK -> SENT
    t3 = t2 + timedelta(seconds=45)
    r3 = worker.run_once(now=t3)
    assert r3.claimed_count == 1
    assert r3.sent_count == 1

    with session_scope(session_factory) as session:
        row = session.get(AlertOutbox, outbox_id)
        assert row is not None
        assert row.status == AlertOutboxStatus.SENT
        assert row.claim_generation == 3
        assert row.attempt_count == 3
        assert ensure_utc(row.sent_at) == t3
        assert row.last_error is None

        deliveries = list(
            session.scalars(
                select(AlertDelivery)
                .where(AlertDelivery.outbox_id == outbox_id)
                .order_by(AlertDelivery.id.asc())
            ).all()
        )
        assert len(deliveries) == 3
        assert [(d.result, d.http_status, d.duration_ms, d.external_message_id) for d in deliveries] == [
            (AlertDeliveryResult.TRANSIENT_FAILURE, 502, 85, None),
            (AlertDeliveryResult.TRANSIENT_FAILURE, 429, 32, None),
            (AlertDeliveryResult.SUCCESS, 200, 41, "tg-9001"),
        ]


def test_worker_permanent_failure_quarantine_and_manual_requeue_preserves_claim_generation() -> None:
    session_factory = _create_sqlite_session_factory()
    t0 = datetime(2026, 11, 1, 13, 0, 0, tzinfo=timezone.utc)

    with session_scope(session_factory) as session:
        inc = _seed_incident(session)
        j_401 = AlertOutbox(
            incident_id=inc.id,
            channel="discord",
            idempotency_key="alert:1:discord:urgent:v1:init",
            status=AlertOutboxStatus.PENDING,
            next_attempt_at=t0,
            payload={"title": "경보 1"},
            created_at=t0,
            updated_at=t0,
        )
        j_unreg = AlertOutbox(
            incident_id=inc.id,
            channel="unregistered_sms",
            idempotency_key="alert:1:unregistered_sms:urgent:v1:init",
            status=AlertOutboxStatus.PENDING,
            next_attempt_at=t0,
            payload={"title": "경보 2"},
            created_at=t0,
            updated_at=t0,
        )
        session.add_all([j_401, j_unreg])
        session.flush()
        j_401_id, j_unreg_id = j_401.id, j_unreg.id

    mock_discord = MockNotificationAdapter(
        channel_name="discord",
        outcomes=[
            ChannelSendResult(
                result=AlertDeliveryResult.PERMANENT_FAILURE,
                http_status=401,
                duration_ms=19,
                error_message="HTTP 401: Invalid Webhook Token",
            ),
            ChannelSendResult(
                result=AlertDeliveryResult.SUCCESS,
                http_status=200,
                external_message_id="discord-msg-fixed",
                duration_ms=25,
            ),
        ],
    )
    worker = NotificationWorker(
        session_factory,
        adapters=[mock_discord],
        settings=Settings(alert_max_attempts=5),
    )

    res = worker.run_once(now=t0)
    assert res.claimed_count == 2
    assert res.dead_letter_count == 2

    with session_scope(session_factory) as session:
        r_401 = session.get(AlertOutbox, j_401_id)
        r_unreg = session.get(AlertOutbox, j_unreg_id)
        assert r_401 is not None and r_401.status == AlertOutboxStatus.DEAD_LETTER
        assert r_401.attempt_count == 1  # Immediately quarantined without wasting remaining 4 attempts
        assert r_401.claim_generation == 1
        assert r_unreg is not None and r_unreg.status == AlertOutboxStatus.DEAD_LETTER
        assert "[CHANNEL_NOT_CONFIGURED]" in (r_unreg.last_error or "")

    # Operator fixes Discord token and manually requeues j_401
    t_replay = t0 + timedelta(minutes=5)
    worker.requeue_dead_letter(j_401_id, now=t_replay)

    with session_scope(session_factory) as session:
        requeued = session.get(AlertOutbox, j_401_id)
        assert requeued is not None
        assert requeued.status == AlertOutboxStatus.PENDING
        assert requeued.attempt_count == 0
        assert requeued.claim_generation == 1  # Monotonic generation strictly preserved!

    res_replay = worker.run_once(now=t_replay)
    assert res_replay.sent_count == 1

    with session_scope(session_factory) as session:
        final_row = session.get(AlertOutbox, j_401_id)
        assert final_row is not None
        assert final_row.status == AlertOutboxStatus.SENT
        assert final_row.claim_generation == 2
        deliveries = list(
            session.scalars(
                select(AlertDelivery).where(AlertDelivery.outbox_id == j_401_id)
            ).all()
        )
        assert len(deliveries) == 2  # Both historical 401 and replayed 200 preserved!


def test_worker_stale_lock_recovery_cas_and_pre_send_lease_budget_abort() -> None:
    session_factory = _create_sqlite_session_factory()
    t0 = datetime(2026, 11, 1, 14, 0, 0, tzinfo=timezone.utc)

    with session_scope(session_factory) as session:
        inc = _seed_incident(session)
        # Crashed job 1: attempt_count=0 -> should recover to RETRY_WAIT (attempt_count=1)
        crashed_recoverable = AlertOutbox(
            incident_id=inc.id,
            channel="mock",
            idempotency_key="alert:1:mock:urgent:v1:crashed1",
            status=AlertOutboxStatus.PROCESSING,
            claim_generation=1,
            attempt_count=0,
            next_attempt_at=t0 - timedelta(minutes=3),
            locked_until=t0 - timedelta(seconds=5),
            payload={"title": "Crashed 1"},
            created_at=t0 - timedelta(minutes=3),
            updated_at=t0 - timedelta(minutes=3),
        )
        # Crashed job 2: attempt_count=2 with max_attempts=3 -> recovery hits limit -> DEAD_LETTER
        crashed_exhausted = AlertOutbox(
            incident_id=inc.id,
            channel="mock",
            idempotency_key="alert:1:mock:urgent:v1:crashed2",
            status=AlertOutboxStatus.PROCESSING,
            claim_generation=3,
            attempt_count=2,
            next_attempt_at=t0 - timedelta(minutes=3),
            locked_until=t0 - timedelta(seconds=5),
            payload={"title": "Crashed 2"},
            created_at=t0 - timedelta(minutes=3),
            updated_at=t0 - timedelta(minutes=3),
        )
        # Fresh pending job to test inter-item batch delay expiring lease before send
        delayed_job = AlertOutbox(
            incident_id=inc.id,
            channel="mock",
            idempotency_key="alert:1:mock:urgent:v1:delayed",
            status=AlertOutboxStatus.PENDING,
            claim_generation=0,
            attempt_count=0,
            next_attempt_at=t0 + timedelta(seconds=2),
            payload={"title": "Delayed item"},
            created_at=t0,
            updated_at=t0,
        )
        session.add_all([crashed_recoverable, crashed_exhausted, delayed_job])
        session.flush()
        id_rec, id_exh, id_del = crashed_recoverable.id, crashed_exhausted.id, delayed_job.id

    clock = [t0 + timedelta(seconds=2)]

    def on_first_send(msg: AlertMessage) -> ChannelSendResult:
        # Simulate slow processing advancing clock past the 120s lease before item 2 starts!
        clock[0] = t0 + timedelta(seconds=115)  # remaining lease = 7s < 13s HTTP budget!
        return ChannelSendResult(
            result=AlertDeliveryResult.SUCCESS,
            http_status=200,
            external_message_id="mock-ok-1",
            duration_ms=50,
        )

    mock_adapter = MockNotificationAdapter(
        channel_name="mock",
        outcomes=[on_first_send],
        worst_case_duration_sec=16.0,
    )
    worker = NotificationWorker(
        session_factory,
        adapters=[mock_adapter],
        settings=Settings(alert_max_attempts=3, alert_lock_timeout_sec=120),
    )

    batch_res = worker.run_once(now=lambda: clock[0])
    assert batch_res.recovered_stale_count == 2
    assert batch_res.claimed_count == 2  # id_rec (recovered to RETRY_WAIT) + id_del (PENDING)
    assert batch_res.sent_count == 1
    assert batch_res.budget_requeued_count == 1  # id_del proactively requeued due to insufficient lease budget!
    assert mock_adapter.call_count == 1  # Second item aborted BEFORE adapter.send()!

    with session_scope(session_factory) as session:
        r_rec = session.get(AlertOutbox, id_rec)
        r_exh = session.get(AlertOutbox, id_exh)
        r_del = session.get(AlertOutbox, id_del)
        assert r_rec is not None and r_rec.status == AlertOutboxStatus.SENT
        assert r_rec.attempt_count == 2  # 1 from crash recovery + 1 from successful send
        assert r_exh is not None and r_exh.status == AlertOutboxStatus.DEAD_LETTER
        assert r_exh.attempt_count == 3
        assert r_del is not None and r_del.status == AlertOutboxStatus.PENDING
        assert r_del.locked_until is None
        assert r_del.attempt_count == 0  # Preserved without penalty!


def test_settings_blocks_insufficient_alert_lock_timeout() -> None:
    """Verify Settings rejects alert_lock_timeout_sec smaller than worst-case HTTP duration + margin."""
    with pytest.raises(ValidationError, match="must be greater than or equal to minimum lease budget"):
        # Worst-case HTTP: connect(3.0) + write(3.0) + read(10.0) = 16.0s + safety_margin(2.0) = 18.0s
        # 10s is strictly less than 18.0s budget and must be blocked at startup.
        Settings(
            alert_lock_timeout_sec=10,
            alert_http_connect_timeout_sec=3.0,
            alert_http_write_timeout_sec=3.0,
            alert_http_read_timeout_sec=10.0,
            alert_safety_margin_sec=2.0,
        )


def test_pre_send_lease_budget_insufficient_aborts_send_and_recovers_safely() -> None:
    """Scenario 1: Runtime lease timeout is shorter than required HTTP budget.

    Guarantees:
    - Adapter is NEVER called (zero HTTP I/O).
    - Outbox remains safely in PROCESSING without corruption.
    - Expired lease is safely recovered to RETRY_WAIT upon subsequent stale recovery sweep.
    """
    session_factory = _create_sqlite_session_factory()
    t0 = datetime(2026, 11, 1, 14, 0, 0, tzinfo=timezone.utc)

    with session_scope(session_factory) as session:
        inc = _seed_incident(session)
        job = AlertOutbox(
            incident_id=inc.id,
            channel="mock",
            idempotency_key="alert:1:mock:urgent:v1:short_lease",
            status=AlertOutboxStatus.PENDING,
            claim_generation=0,
            attempt_count=0,
            next_attempt_at=t0,
            payload={"title": "Short lease item"},
            created_at=t0,
            updated_at=t0,
        )
        session.add(job)
        session.flush()
        job_id = job.id

    # Mock adapter specifying 15.0s worst-case duration + 2.0s margin = 17.0s required budget
    mock_adapter = MockNotificationAdapter(
        channel_name="mock",
        worst_case_duration_sec=15.0,
    )
    worker = NotificationWorker(
        session_factory,
        adapters=[mock_adapter],
        settings=Settings(alert_max_attempts=3, alert_lock_timeout_sec=120, alert_safety_margin_sec=2.0),
    )

    # Claim with insufficient lock_timeout_sec=10 (< 17.0s required budget)
    res = worker.run_once(lock_timeout_sec=10, now=t0)
    assert res.claimed_count == 1
    assert res.sent_count == 0
    assert res.budget_requeued_count == 1
    assert mock_adapter.call_count == 0  # Adapter must NEVER be called!

    with session_scope(session_factory) as session:
        r = session.get(AlertOutbox, job_id)
        assert r is not None
        assert r.status == AlertOutboxStatus.PENDING
        assert r.locked_until is None
        assert r.claim_generation == 1
        assert r.attempt_count == 0  # Strictly preserved without penalty!

    # Next run with sufficient lock_timeout_sec=120 immediately re-claims and delivers cleanly
    mock_adapter.outcomes = [
        ChannelSendResult(
            result=AlertDeliveryResult.SUCCESS,
            http_status=200,
            external_message_id="mock-ok-after-requeue",
        )
    ]
    t1 = t0 + timedelta(seconds=1)
    res2 = worker.run_once(lock_timeout_sec=120, now=t1)
    assert res2.claimed_count == 1
    assert res2.sent_count == 1
    assert mock_adapter.call_count == 1

    with session_scope(session_factory) as session:
        r2 = session.get(AlertOutbox, job_id)
        assert r2 is not None
        assert r2.status == AlertOutboxStatus.SENT
        assert r2.claim_generation == 2
        assert r2.attempt_count == 1


def test_pre_send_lease_expires_during_db_verification_aborts_send_and_recovers_safely() -> None:
    """Scenario 2: Lease expires during or immediately after DB pre-verification.

    Guarantees:
    - Post-DB pre-send check detects lease expiration right before external call.
    - Adapter is NEVER called.
    - Expired lease is safely recovered to RETRY_WAIT upon subsequent stale recovery sweep.
    """
    session_factory = _create_sqlite_session_factory()
    t0 = datetime(2026, 11, 1, 14, 0, 0, tzinfo=timezone.utc)

    with session_scope(session_factory) as session:
        inc = _seed_incident(session)
        job = AlertOutbox(
            incident_id=inc.id,
            channel="mock",
            idempotency_key="alert:1:mock:urgent:v1:db_delay",
            status=AlertOutboxStatus.PENDING,
            claim_generation=0,
            attempt_count=0,
            next_attempt_at=t0,
            payload={"title": "DB delay item"},
            created_at=t0,
            updated_at=t0,
        )
        session.add(job)
        session.flush()
        job_id = job.id

    mock_adapter = MockNotificationAdapter(
        channel_name="mock",
        worst_case_duration_sec=5.0,  # 5s + 2s margin = 7s budget
    )
    worker = NotificationWorker(
        session_factory,
        adapters=[mock_adapter],
        settings=Settings(alert_max_attempts=3, alert_lock_timeout_sec=120, alert_safety_margin_sec=2.0),
    )

    # Step clock:
    # 1. Claim at t0 with 15s lease (locked_until = t0 + 15s)
    # 2. Pre-DB check at t0 + 1s (remaining = 14s >= 7s -> passes pre-DB check)
    # 3. DB verification at t0 + 1s -> passes
    # 4. Heavy DB contention/delay: clock advances to t0 + 16s (past 15s lease!) right before HTTP send
    step_calls = [0]

    def advancing_clock() -> datetime:
        step_calls[0] += 1
        if step_calls[0] <= 3:
            return t0 + timedelta(seconds=1)
        # Check 2 (right before HTTP send): clock has advanced past lease!
        return t0 + timedelta(seconds=16)

    res = worker.run_once(lock_timeout_sec=15, now=advancing_clock)
    assert res.claimed_count == 1
    assert res.sent_count == 0
    assert res.budget_requeued_count == 1  # Safely requeued to PENDING via CAS right before HTTP send!
    assert mock_adapter.call_count == 0  # Adapter must NEVER be called!

    with session_scope(session_factory) as session:
        r = session.get(AlertOutbox, job_id)
        assert r is not None
        assert r.status == AlertOutboxStatus.PENDING
        assert r.locked_until is None
        assert r.attempt_count == 0  # Strictly preserved without penalty!
        assert "[REQUEUED] EXPIRED_LEASE_PRE_SEND" in (r.last_error or "")

    # Stale recovery sweep subsequently runs: finds 0 stale locks because row is already PENDING!
    recovered = worker.recover_stale_locks(now=t0 + timedelta(seconds=17))
    assert recovered == 0

    with session_scope(session_factory) as session:
        r_after = session.get(AlertOutbox, job_id)
        assert r_after is not None
        assert r_after.status == AlertOutboxStatus.PENDING
        assert r_after.attempt_count == 0  # Stale recovery did NOT add penalty!


def test_pre_db_expired_unprocessed_item_preserves_attempt_count_and_requeues() -> None:
    """Pre-DB check detects lease has already expired (locked_until <= pre_db_time).

    Guarantees:
    - Zero external HTTP calls (adapter not called).
    - Job is safely re-queued via CAS to PENDING with locked_until = None.
    - attempt_count is preserved at 0 without penalty.
    """
    session_factory = _create_sqlite_session_factory()
    t0 = datetime(2026, 11, 1, 14, 0, 0, tzinfo=timezone.utc)

    with session_scope(session_factory) as session:
        inc = _seed_incident(session)
        job = AlertOutbox(
            incident_id=inc.id,
            channel="mock",
            idempotency_key="alert:1:mock:urgent:v1:pre_db_exp",
            status=AlertOutboxStatus.PENDING,
            claim_generation=0,
            attempt_count=0,
            next_attempt_at=t0,
            payload={"title": "Pre-DB Expired item"},
            created_at=t0,
            updated_at=t0,
        )
        session.add(job)
        session.flush()
        job_id = job.id

    mock_adapter = MockNotificationAdapter(channel_name="mock", worst_case_duration_sec=16.0)
    worker = NotificationWorker(session_factory, adapters=[mock_adapter], settings=Settings(alert_lock_timeout_sec=120))

    step = [0]

    def fast_clock() -> datetime:
        step[0] += 1
        if step[0] <= 2:
            return t0  # Stale recovery & Claim at t0 with 5s lease (locked_until = t0 + 5s)
        return t0 + timedelta(seconds=6)  # Pre-DB check at t0 + 6s (> locked_until)

    res = worker.run_once(lock_timeout_sec=5, now=fast_clock)
    assert res.claimed_count == 1
    assert res.sent_count == 0
    assert res.budget_requeued_count == 1
    assert mock_adapter.call_count == 0

    with session_scope(session_factory) as session:
        r = session.get(AlertOutbox, job_id)
        assert r is not None
        assert r.status == AlertOutboxStatus.PENDING
        assert r.locked_until is None
        assert r.attempt_count == 0  # Preserved!
        assert "[REQUEUED] EXPIRED_LEASE_PRE_DB" in (r.last_error or "")


def test_pre_send_sufficient_lease_budget_succeeds_normally() -> None:
    """Scenario 3: Normal execution with sufficient lease budget succeeds and updates to SENT."""
    session_factory = _create_sqlite_session_factory()
    t0 = datetime(2026, 11, 1, 14, 0, 0, tzinfo=timezone.utc)

    with session_scope(session_factory) as session:
        inc = _seed_incident(session)
        job = AlertOutbox(
            incident_id=inc.id,
            channel="mock",
            idempotency_key="alert:1:mock:urgent:v1:normal_send",
            status=AlertOutboxStatus.PENDING,
            claim_generation=0,
            attempt_count=0,
            next_attempt_at=t0,
            payload={"title": "Normal send item"},
            created_at=t0,
            updated_at=t0,
        )
        session.add(job)
        session.flush()
        job_id = job.id

    mock_adapter = MockNotificationAdapter(
        channel_name="mock",
        worst_case_duration_sec=10.0,
    )
    worker = NotificationWorker(
        session_factory,
        adapters=[mock_adapter],
        settings=Settings(alert_max_attempts=3, alert_lock_timeout_sec=120, alert_safety_margin_sec=2.0),
    )

    res = worker.run_once(lock_timeout_sec=120, now=t0)
    assert res.claimed_count == 1
    assert res.sent_count == 1
    assert res.fencing_aborted_count == 0
    assert mock_adapter.call_count == 1

    with session_scope(session_factory) as session:
        r = session.get(AlertOutbox, job_id)
        assert r is not None
        assert r.status == AlertOutboxStatus.SENT
        assert r.attempt_count == 1
        assert r.locked_until is None
        assert ensure_utc(r.sent_at) == t0


def test_batch_20_delayed_head_causes_tail_insufficient_budget_requeues_and_preserves_attempts() -> None:
    """Boundary Test: Default batch=20 and lease=120s where slow front sends cause tail items

    to run low on lease budget.
    Verifies:
    - 20 items claimed with locked_until = t0 + 120s.
    - Front items take long enough so tail items find remaining < required budget (18s).
    - Tail items are NOT called by adapter (zero external I/O).
    - Tail items have attempt_count strictly preserved at 0.
    - Tail items are safely returned to PENDING via CAS with locked_until = None.
    - A subsequent run_once successfully picks up and delivers the requeued tail items.
    """
    session_factory = _create_sqlite_session_factory()
    t0 = datetime(2026, 11, 1, 14, 0, 0, tzinfo=timezone.utc)

    # 1. Seed 20 pending alert outbox jobs
    outbox_ids: list[int] = []
    with session_scope(session_factory) as session:
        inc = _seed_incident(session)
        for i in range(20):
            job = AlertOutbox(
                incident_id=inc.id,
                channel="mock",
                idempotency_key=f"alert:1:mock:urgent:v1:batch20_item_{i:02d}",
                status=AlertOutboxStatus.PENDING,
                claim_generation=0,
                attempt_count=0,
                next_attempt_at=t0,
                payload={"title": f"Batch item {i}"},
                created_at=t0,
                updated_at=t0,
            )
            session.add(job)
            session.flush()
            outbox_ids.append(job.id)

    current_sim_time = [t0]

    def slow_send(msg: AlertMessage) -> ChannelSendResult:
        # Advance clock during each send by 17.5s
        current_sim_time[0] += timedelta(seconds=17.5)
        return ChannelSendResult(
            result=AlertDeliveryResult.SUCCESS,
            http_status=200,
            external_message_id=f"msg-{msg.outbox_id}",
            duration_ms=100,
        )

    mock_adapter = MockNotificationAdapter(
        channel_name="mock",
        outcomes=[slow_send] * 20,
        worst_case_duration_sec=16.0,  # + 2.0 margin = 18.0s required budget
    )
    worker = NotificationWorker(
        session_factory,
        adapters=[mock_adapter],
        settings=Settings(alert_batch_size=20, alert_lock_timeout_sec=120, alert_safety_margin_sec=2.0),
    )

    # Execute Run 1: 6 items succeed (6 * 17.5s = 105s elapsed -> remaining 15s < 18s budget)
    res1 = worker.run_once(now=lambda: current_sim_time[0])
    assert res1.claimed_count == 20
    assert res1.sent_count == 6
    assert res1.budget_requeued_count == 14
    assert mock_adapter.call_count == 6  # Tail 14 items were NEVER sent!

    # Verify DB state of all 20 items after Run 1
    with session_scope(session_factory) as session:
        for idx in range(6):
            row = session.get(AlertOutbox, outbox_ids[idx])
            assert row is not None
            assert row.status == AlertOutboxStatus.SENT
            assert row.attempt_count == 1
            assert row.locked_until is None

        for idx in range(6, 20):
            row = session.get(AlertOutbox, outbox_ids[idx])
            assert row is not None
            assert row.status == AlertOutboxStatus.PENDING, f"Item {idx} should be PENDING"
            assert row.locked_until is None, f"Item {idx} locked_until should be released"
            assert row.attempt_count == 0, f"Item {idx} attempt_count should NOT be penalized"
            assert "[REQUEUED]" in (row.last_error or "")

    # Execute Run 2 with fast sending: Remaining 14 items should be claimed and sent cleanly
    current_sim_time[0] += timedelta(seconds=5)  # Advance slightly
    fast_adapter = MockNotificationAdapter(
        channel_name="mock",
        outcomes=[
            ChannelSendResult(
                result=AlertDeliveryResult.SUCCESS,
                http_status=200,
                external_message_id="fast-ok",
                duration_ms=10,
            )
        ],
        worst_case_duration_sec=16.0,
    )
    worker2 = NotificationWorker(
        session_factory,
        adapters=[fast_adapter],
        settings=Settings(alert_batch_size=20, alert_lock_timeout_sec=120, alert_safety_margin_sec=2.0),
    )

    res2 = worker2.run_once(now=lambda: current_sim_time[0])
    assert res2.claimed_count == 14
    assert res2.sent_count == 14
    assert res2.budget_requeued_count == 0
    assert fast_adapter.call_count == 14

    with session_scope(session_factory) as session:
        for idx in range(6, 20):
            row = session.get(AlertOutbox, outbox_ids[idx])
            assert row is not None
            assert row.status == AlertOutboxStatus.SENT
            assert row.attempt_count == 1
            assert row.locked_until is None


def test_stale_recovery_first_wins_race_requeue_cas_does_not_overwrite() -> None:
    """When stale recovery executes first and transitions the expired row to RETRY_WAIT,

    the delayed worker's requeue CAS must fail and preserve the stale recovery state.
    """
    session_factory = _create_sqlite_session_factory()
    t0 = datetime(2026, 11, 1, 14, 0, 0, tzinfo=timezone.utc)
    lock_expiry = t0 + timedelta(seconds=10)

    with session_scope(session_factory) as session:
        inc = _seed_incident(session)
        job = AlertOutbox(
            incident_id=inc.id,
            channel="mock",
            idempotency_key="alert:1:mock:urgent:v1:stale_race",
            status=AlertOutboxStatus.PROCESSING,
            claim_generation=1,
            attempt_count=0,
            next_attempt_at=t0,
            locked_until=lock_expiry,
            payload={"title": "Stale race test"},
            created_at=t0,
            updated_at=t0,
        )
        session.add(job)
        session.flush()
        job_id = job.id

    t_expired = lock_expiry + timedelta(seconds=5)

    # 1. Stale recovery runs first and wins the race
    with session_scope(session_factory) as session:
        recovered = recover_stale_outbox_locks(session, max_attempts=5, now=t_expired)
        assert recovered == 1
        r_rec = session.get(AlertOutbox, job_id)
        assert r_rec is not None
        assert r_rec.status == AlertOutboxStatus.RETRY_WAIT
        assert r_rec.attempt_count == 1
        assert r_rec.locked_until is None

    # 2. Delayed Worker A tries requeue CAS with old lease info (gen=1, locked_until=lock_expiry)
    with session_scope(session_factory) as session:
        cas_ok = requeue_unprocessed_outbox_item_cas(
            session,
            outbox_id=job_id,
            expected_generation=1,
            expected_locked_until=lock_expiry,
            reason="LATE_REQUEUE",
            now=t_expired,
        )
        # CAS MUST fail because status is now RETRY_WAIT (and locked_until is None)
        assert cas_ok is False

        # Verify stale recovery transition is intact
        row = session.get(AlertOutbox, job_id)
        assert row is not None
        assert row.status == AlertOutboxStatus.RETRY_WAIT
        assert row.attempt_count == 1
        assert row.locked_until is None


def test_new_worker_claim_first_wins_race_requeue_cas_does_not_overwrite() -> None:
    """When a new worker claims the expired item and increments claim_generation to 2,

    the old worker's requeue CAS with generation=1 must fail and not touch the new lease.
    """
    session_factory = _create_sqlite_session_factory()
    t0 = datetime(2026, 11, 1, 14, 0, 0, tzinfo=timezone.utc)
    old_lock_expiry = t0 + timedelta(seconds=10)

    with session_scope(session_factory) as session:
        inc = _seed_incident(session)
        job = AlertOutbox(
            incident_id=inc.id,
            channel="mock",
            idempotency_key="alert:1:mock:urgent:v1:new_claim_race",
            status=AlertOutboxStatus.PROCESSING,
            claim_generation=1,
            attempt_count=0,
            next_attempt_at=t0,
            locked_until=old_lock_expiry,
            payload={"title": "New claim race test"},
            created_at=t0,
            updated_at=t0,
        )
        session.add(job)
        session.flush()
        job_id = job.id

    t_expired = old_lock_expiry + timedelta(seconds=2)

    # 1. New Worker B claims the expired row via claim_alert_outbox_batch
    new_until = t_expired + timedelta(seconds=120)
    with session_scope(session_factory) as session:
        new_claims = claim_alert_outbox_batch(
            session,
            batch_size=10,
            lock_duration_seconds=120,
            now=t_expired,
        )
        assert len(new_claims) == 1
        claimed_item = new_claims[0]
        assert claimed_item.id == job_id
        assert claimed_item.claim_generation == 2
        assert claimed_item.status == AlertOutboxStatus.PROCESSING
        assert claimed_item.locked_until == new_until

    # 2. Old Worker A tries requeue CAS with generation=1 and old_lock_expiry
    with session_scope(session_factory) as session:
        cas_ok = requeue_unprocessed_outbox_item_cas(
            session,
            outbox_id=job_id,
            expected_generation=1,  # old generation!
            expected_locked_until=old_lock_expiry,  # old expiry!
            reason="OLD_WORKER_REQUEUE",
            now=t_expired,
        )
        # CAS MUST fail because claim_generation is 2 and locked_until is new_until
        assert cas_ok is False

        # Verify new worker's claim is strictly preserved
        row = session.get(AlertOutbox, job_id)
        assert row is not None
        assert row.claim_generation == 2
        assert row.status == AlertOutboxStatus.PROCESSING
        assert row.locked_until == new_until


def test_requeue_cas_first_wins_prevents_stale_recovery_attempt_penalty() -> None:
    """When the worker's requeue CAS executes first for an unattempted job,

    it resets the row to PENDING (locked_until=None). A subsequent stale recovery sweep
    must ignore this row and NOT increment attempt_count.
    """
    session_factory = _create_sqlite_session_factory()
    t0 = datetime(2026, 11, 1, 14, 0, 0, tzinfo=timezone.utc)
    lock_expiry = t0 + timedelta(seconds=10)

    with session_scope(session_factory) as session:
        inc = _seed_incident(session)
        job = AlertOutbox(
            incident_id=inc.id,
            channel="mock",
            idempotency_key="alert:1:mock:urgent:v1:cas_first_wins",
            status=AlertOutboxStatus.PROCESSING,
            claim_generation=1,
            attempt_count=0,
            next_attempt_at=t0,
            locked_until=lock_expiry,
            payload={"title": "CAS first wins test"},
            created_at=t0,
            updated_at=t0,
        )
        session.add(job)
        session.flush()
        job_id = job.id

    t_expired = lock_expiry + timedelta(seconds=5)

    # 1. Worker's requeue CAS executes first (worker knows it didn't do HTTP I/O)
    with session_scope(session_factory) as session:
        cas_ok = requeue_unprocessed_outbox_item_cas(
            session,
            outbox_id=job_id,
            expected_generation=1,
            expected_locked_until=lock_expiry,
            reason="EXPIRED_LEASE_NO_HTTP",
            now=t_expired,
        )
        assert cas_ok is True
        row = session.get(AlertOutbox, job_id)
        assert row is not None
        assert row.status == AlertOutboxStatus.PENDING
        assert row.locked_until is None
        assert row.attempt_count == 0  # Preserved!

    # 2. Stale recovery sweep runs after CAS
    with session_scope(session_factory) as session:
        recovered = recover_stale_outbox_locks(session, max_attempts=5, now=t_expired)
        assert recovered == 0  # Ignores PENDING row!

        row_after = session.get(AlertOutbox, job_id)
        assert row_after is not None
        assert row_after.status == AlertOutboxStatus.PENDING
        assert row_after.attempt_count == 0  # Attempt count remains 0!


def test_requeue_cas_fencing_validates_exact_preconditions() -> None:
    """Verify CAS precondition checks for requeue_unprocessed_outbox_item_cas."""
    session_factory = _create_sqlite_session_factory()
    t0 = datetime(2026, 11, 1, 14, 0, 0, tzinfo=timezone.utc)
    lock_expiry = t0 + timedelta(seconds=120)

    with session_scope(session_factory) as session:
        inc = _seed_incident(session)
        job = AlertOutbox(
            incident_id=inc.id,
            channel="mock",
            idempotency_key="alert:1:mock:urgent:v1:cas_fencing_exact",
            status=AlertOutboxStatus.PROCESSING,
            claim_generation=1,
            attempt_count=0,
            next_attempt_at=t0,
            locked_until=lock_expiry,
            payload={"title": "CAS fence test"},
            created_at=t0,
            updated_at=t0,
        )
        session.add(job)
        session.flush()
        job_id = job.id

    # Generation mismatch fails
    with session_scope(session_factory) as session:
        assert requeue_unprocessed_outbox_item_cas(
            session,
            outbox_id=job_id,
            expected_generation=999,
            expected_locked_until=lock_expiry,
            now=t0,
        ) is False

    # Locked_until mismatch fails
    with session_scope(session_factory) as session:
        assert requeue_unprocessed_outbox_item_cas(
            session,
            outbox_id=job_id,
            expected_generation=1,
            expected_locked_until=lock_expiry + timedelta(seconds=5),
            now=t0,
        ) is False

    # Status mismatch fails
    with session_scope(session_factory) as session:
        row = session.get(AlertOutbox, job_id)
        assert row is not None
        row.status = AlertOutboxStatus.SENT
        session.flush()

        assert requeue_unprocessed_outbox_item_cas(
            session,
            outbox_id=job_id,
            expected_generation=1,
            expected_locked_until=lock_expiry,
            now=t0,
        ) is False

        row.status = AlertOutboxStatus.PROCESSING
        session.flush()

    # Exact match succeeds even past expiry time
    with session_scope(session_factory) as session:
        assert requeue_unprocessed_outbox_item_cas(
            session,
            outbox_id=job_id,
            expected_generation=1,
            expected_locked_until=lock_expiry,
            now=lock_expiry + timedelta(seconds=10),
        ) is True

        row = session.get(AlertOutbox, job_id)
        assert row is not None
        assert row.status == AlertOutboxStatus.PENDING
        assert row.locked_until is None
        assert row.attempt_count == 0


def test_zombie_wire_success_after_lease_overtaken_short_circuits_duplicate_external_send() -> None:
    """Verify L3 deduplication: late wire SUCCESS rejects AlertOutbox overwrite but prevents Worker B re-send."""
    session_factory = _create_sqlite_session_factory()
    t0 = datetime(2026, 11, 1, 15, 0, 0, tzinfo=timezone.utc)

    with session_scope(session_factory) as session:
        inc = _seed_incident(session)
        job = AlertOutbox(
            incident_id=inc.id,
            channel="telegram",
            idempotency_key="alert:1:telegram:urgent:v1:zombie",
            status=AlertOutboxStatus.PENDING,
            next_attempt_at=t0,
            payload={"title": "Zombie test"},
            created_at=t0,
            updated_at=t0,
        )
        session.add(job)
        session.flush()
        outbox_id = job.id

    # 1. Worker A claims outbox_id (claim_generation=1, locked_until = t0 + 60s)
    with session_scope(session_factory) as s_a:
        claimed_a = claim_alert_outbox_batch(s_a, batch_size=1, lock_duration_seconds=60, now=t0)
        ctx_a = ClaimedOutboxContext.from_orm_row(claimed_a[0])
        assert ctx_a.claim_generation == 1

    # 2. Worker A hangs during HTTP; at t0 + 65s Worker B reclaims (claim_generation=2, locked_until = t0 + 125s)
    t_reclaim = t0 + timedelta(seconds=65)
    with session_scope(session_factory) as s_b:
        claimed_b = claim_alert_outbox_batch(s_b, batch_size=1, lock_duration_seconds=60, now=t_reclaim)
        ctx_b = ClaimedOutboxContext.from_orm_row(claimed_b[0])
        assert ctx_b.claim_generation == 2

    # 3. Worker A finally receives HTTP 200 OK ("tg-wire-777") at t0 + 66s and runs post-HTTP CAS:
    #    CAS MUST reject AlertOutbox overwrite, while still recording forensic AlertDelivery(SUCCESS)!
    t_late = t0 + timedelta(seconds=66)
    with session_scope(session_factory) as s_a_post:
        cas_ok, row_after_a, forensic_delivery = complete_alert_delivery_cas(
            s_a_post,
            outbox_id=outbox_id,
            expected_generation=ctx_a.claim_generation,
            expected_locked_until=ctx_a.locked_until,
            result=AlertDeliveryResult.SUCCESS,
            external_message_id="tg-wire-777",
            http_status=200,
            duration_ms=66000,
            attempted_at=t_late,
        )
        assert cas_ok is False
        assert row_after_a is not None
        assert row_after_a.claim_generation == 2  # Worker B's fencing token untouched!
        assert row_after_a.status == AlertOutboxStatus.PROCESSING
        assert forensic_delivery is not None
        assert forensic_delivery.result == AlertDeliveryResult.SUCCESS
        assert "[STALE_LEASE_WIRE_ATTEMPT" in (forensic_delivery.error_message or "")

    # 4. Worker B runs pre-send verification at t0 + 67s -> detects prior SUCCESS delivery and short-circuits!
    with session_scope(session_factory) as s_b_pre:
        lease_valid, prior_success = verify_outbox_lease_before_send(
            s_b_pre,
            outbox_id=outbox_id,
            expected_generation=ctx_b.claim_generation,
            expected_locked_until=ctx_b.locked_until,
            now=t0 + timedelta(seconds=67),
        )
        assert lease_valid is True
        assert prior_success is not None
        assert prior_success.external_message_id == "tg-wire-777"

    with session_scope(session_factory) as session:
        final_outbox = session.get(AlertOutbox, outbox_id)
        assert final_outbox is not None
        assert final_outbox.status == AlertOutboxStatus.SENT
        assert ensure_utc(final_outbox.sent_at) == t_late
        assert final_outbox.locked_until is None


# =============================================================================
# 4. Live PostgreSQL Integration Tests (`war_alarm_test` isolated instance)
# =============================================================================


@pytest.mark.postgres
def test_pg_alembic_0005_columns_and_check_constraints_enforced(
    pg_engine: Any,
    pg_session_factory: sessionmaker[Session],
) -> None:
    inspector = inspect(pg_engine)
    outbox_cols = {c["name"] for c in inspector.get_columns("alert_outbox")}
    delivery_cols = {c["name"] for c in inspector.get_columns("alert_deliveries")}
    assert "claim_generation" in outbox_cols
    assert {"http_status", "duration_ms"}.issubset(delivery_cols)

    now = datetime(2026, 11, 1, 16, 0, 0, tzinfo=timezone.utc)
    with session_scope(pg_session_factory) as session:
        inc = _seed_incident(session)
        inc_id = inc.id
        valid_outbox = AlertOutbox(
            incident_id=inc_id,
            channel="telegram",
            idempotency_key="alert:pg:valid",
            status=AlertOutboxStatus.PENDING,
            claim_generation=0,
            next_attempt_at=now,
            payload={},
            created_at=now,
            updated_at=now,
        )
        session.add(valid_outbox)
        session.flush()
        valid_outbox_id = valid_outbox.id

    # Negative claim_generation must fail PostgreSQL CHECK constraint
    with pytest.raises(IntegrityError):
        with session_scope(pg_session_factory) as session:
            session.add(
                AlertOutbox(
                    incident_id=inc_id,
                    channel="telegram",
                    idempotency_key="alert:pg:neg_gen",
                    status=AlertOutboxStatus.PENDING,
                    claim_generation=-1,
                    next_attempt_at=now,
                    payload={},
                    created_at=now,
                    updated_at=now,
                )
            )

    # Out-of-range http_status (99 or 600) must fail PostgreSQL CHECK constraint
    with pytest.raises(IntegrityError):
        with session_scope(pg_session_factory) as session:
            session.add(
                AlertDelivery(
                    outbox_id=valid_outbox_id,
                    channel="telegram",
                    attempted_at=now,
                    result=AlertDeliveryResult.PERMANENT_FAILURE,
                    http_status=600,
                    duration_ms=10,
                )
            )

    # Negative duration_ms must fail PostgreSQL CHECK constraint
    with pytest.raises(IntegrityError):
        with session_scope(pg_session_factory) as session:
            session.add(
                AlertDelivery(
                    outbox_id=valid_outbox_id,
                    channel="telegram",
                    attempted_at=now,
                    result=AlertDeliveryResult.TRANSIENT_FAILURE,
                    http_status=503,
                    duration_ms=-1,
                )
            )


@pytest.mark.postgres
def test_pg_concurrent_workers_skip_locked_and_fencing_token_isolation(
    pg_session_factory: sessionmaker[Session],
) -> None:
    t0 = datetime(2026, 11, 1, 16, 30, 0, tzinfo=timezone.utc)
    seeded_ids: list[int] = []

    with session_scope(pg_session_factory) as session:
        inc = _seed_incident(session)
        for idx in range(4):
            row = AlertOutbox(
                incident_id=inc.id,
                channel="telegram",
                idempotency_key=f"alert:pg:conc:{idx}",
                status=AlertOutboxStatus.PENDING,
                next_attempt_at=t0 + timedelta(seconds=idx),
                payload={"seq": idx},
                created_at=t0,
                updated_at=t0,
            )
            session.add(row)
            session.flush()
            seeded_ids.append(row.id)

    conn_a = pg_session_factory()
    conn_b = pg_session_factory()
    try:
        batch_a = claim_alert_outbox_batch(
            conn_a, batch_size=2, lock_duration_seconds=60, max_attempts=5, now=t0 + timedelta(seconds=10)
        )
        ids_a = [r.id for r in batch_a]
        assert ids_a == seeded_ids[:2]
        assert all(r.claim_generation == 1 for r in batch_a)

        # Before conn_a commits, conn_b claims concurrently via FOR UPDATE SKIP LOCKED
        batch_b = claim_alert_outbox_batch(
            conn_b, batch_size=2, lock_duration_seconds=60, max_attempts=5, now=t0 + timedelta(seconds=10)
        )
        ids_b = [r.id for r in batch_b]
        assert ids_b == seeded_ids[2:]
        assert set(ids_a).isdisjoint(set(ids_b))
        assert all(r.claim_generation == 1 for r in batch_b)

        first_locked_until = batch_a[0].locked_until
        assert first_locked_until is not None

        conn_a.commit()
        conn_b.commit()
    finally:
        conn_a.close()
        conn_b.close()

    # Simulate lease expiration on seeded_ids[0], recovery + reclaim advancing generation to 2
    t_expired = t0 + timedelta(seconds=80)
    with session_scope(pg_session_factory) as session:
        recovered = recover_stale_outbox_locks(session, max_attempts=5, now=t_expired)
        assert recovered == 4

    with session_scope(pg_session_factory) as session:
        reclaimed = claim_alert_outbox_batch(
            session, batch_size=1, lock_duration_seconds=60, max_attempts=5, now=t_expired
        )
        assert len(reclaimed) == 1
        assert reclaimed[0].id == seeded_ids[0]
        assert reclaimed[0].claim_generation == 2

    # Stale Worker A (gen=1) attempts to writeTRANSIENT_FAILURE -> CAS rejects AlertOutbox overwrite!
    with session_scope(pg_session_factory) as session:
        cas_applied, current_row, _ = complete_alert_delivery_cas(
            session,
            outbox_id=seeded_ids[0],
            expected_generation=1,
            expected_locked_until=first_locked_until,
            result=AlertDeliveryResult.TRANSIENT_FAILURE,
            http_status=504,
            duration_ms=70000,
            error_message="Late gateway timeout",
            attempted_at=t_expired + timedelta(seconds=1),
        )
        assert cas_applied is False
        assert current_row is not None
        assert current_row.claim_generation == 2
        assert current_row.status == AlertOutboxStatus.PROCESSING


@pytest.mark.postgres
def test_pg_end_to_end_t05_to_t06_escalation_delivery_and_duplicate_suppression(
    pg_session_factory: sessionmaker[Session],
) -> None:
    t0 = datetime(2026, 11, 1, 17, 0, 0, tzinfo=timezone.utc)
    cfg = Settings(
        environment="testing",
        alert_channels=["telegram", "discord"],
        alert_max_attempts=5,
    )

    tg_calls: list[dict[str, Any]] = []
    discord_calls: list[dict[str, Any]] = []

    def tg_handler(req: httpx.Request) -> httpx.Response:
        tg_calls.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1000 + len(tg_calls)}})

    def discord_handler(req: httpx.Request) -> httpx.Response:
        discord_calls.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(200, json={"id": f"dc-{2000 + len(discord_calls)}"})

    tg_adapter = TelegramAdapter(
        bot_token="999:E2E_TOKEN",
        chat_id="-100555",
        transport=AsyncMockTransport(tg_handler),
    )
    discord_adapter = DiscordWebhookAdapter(
        webhook_url="https://discord.com/api/webhooks/555/E2E_SECRET",
        transport=AsyncMockTransport(discord_handler),
    )

    engine_svc = IncidentEngineService(pg_session_factory, settings=cfg)
    notifier_worker = NotificationWorker(
        pg_session_factory,
        adapters=[tg_adapter, discord_adapter],
        settings=cfg,
    )

    # Seed 2 independent news sources + 1 official government source, and 3 normalized records
    with session_scope(pg_session_factory) as session:
        s_news1 = Source(
            id="news_a",
            name="News A",
            url="https://newsa.example/rss",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            is_official=False,
        )
        s_news2 = Source(
            id="news_b",
            name="News B",
            url="https://newsb.example/rss",
            source_type=SourceType.RSS,
            parser_type=ParserType.RSS_ATOM,
            is_official=False,
        )
        s_gov = Source(
            id="mois_official",
            name="MOIS Official Alerts",
            url="https://mois.gov.example/rss",
            source_type=SourceType.OFFICIAL_FEED,
            parser_type=ParserType.OFFICIAL,
            is_official=True,
        )
        session.add_all([s_news1, s_news2, s_gov])
        session.flush()

        # Record 1: Multi-source corroboration setup (News A + News B reporting high crisis)
        for idx, (src_id, is_off, title, mins) in enumerate(
            [
                ("news_a", False, "인천 연평도 인근 해상 포격 징후 경계경보", 0),
                ("news_b", False, "연평도 일대 군사 포격 도발 경계경보 발령", 5),
                ("news_b", False, "연평도 일대 군사 포격 도발 경계경보 속보 재전송", 10),
                ("mois_official", True, "인천 연평도 주민 즉시 대피령 발령", 15),
            ],
            start=1,
        ):
            obs = t0 + timedelta(minutes=mins)
            rec = SourceRecord(
                source_id=src_id,
                external_id=f"e2e-{idx}",
                title=title,
                observed_at=obs,
                dedupe_key=f"ext:e2e-{idx}",
                normalization_status=NormalizationStatus.NORMALIZED,
                processing_status=RecordProcessingStatus.PROCESSED,
                link_status=LinkStatus.PENDING,
            )
            session.add(rec)
            session.flush()
            cand = NormalizedIncidentCandidate(
                record_id=rec.id,
                source_id=src_id,
                title=title,
                summary=title,
                content_text=title,
                observed_at=obs,
                published_at=obs,
                event_time=obs,
                is_official=is_off,
                incident_type="evacuation" if is_off else "military",
                primary_region="연평도",
                regions=["연평도", "인천"],
                keywords=["연평도", "포격", "경계경보", "대피령"] if is_off else ["연평도", "포격", "경계경보"],
                normalized_at=obs,
            )
            rec.normalized_payload = cand.model_dump(mode="json")

    # Step 1: Process Record 1 (single unverified military claim -> R005 LOG_ONLY -> 0 alerts!)
    engine_svc.run_once(batch_size=1, now=t0 + timedelta(minutes=1))
    res_step1 = notifier_worker.run_once(now=t0 + timedelta(minutes=1))
    assert res_step1.claimed_count == 0
    assert len(tg_calls) == 0 and len(discord_calls) == 0

    # Step 2: Process Record 2 (corroborated across News A & News B -> R004 STANDARD_ALERT -> 2 channel alerts!)
    engine_svc.run_once(batch_size=1, now=t0 + timedelta(minutes=6))
    res_step2 = notifier_worker.run_once(now=t0 + timedelta(minutes=6))
    assert res_step2.claimed_count == 2
    assert res_step2.sent_count == 2
    assert len(tg_calls) == 1 and len(discord_calls) == 1

    # Step 3: Process Record 3 (duplicate reporting without escalation -> R007 suppressed -> 0 new alerts!)
    engine_svc.run_once(batch_size=1, now=t0 + timedelta(minutes=11))
    res_step3 = notifier_worker.run_once(now=t0 + timedelta(minutes=11))
    assert res_step3.claimed_count == 0
    assert len(tg_calls) == 1 and len(discord_calls) == 1

    # Step 4: Process Record 4 (Official government evacuation order -> escalates to URGENT_ALERT -> 2 new alerts!)
    engine_svc.run_once(batch_size=1, now=t0 + timedelta(minutes=16))
    res_step4 = notifier_worker.run_once(now=t0 + timedelta(minutes=16))
    assert res_step4.claimed_count == 2
    assert res_step4.sent_count == 2
    assert len(tg_calls) == 2 and len(discord_calls) == 2

    # Step 5: Simulated recovery replay attempting to re-enqueue identical escalated alert -> blocked by uq_alert_outbox_idempotency_key
    with session_scope(pg_session_factory) as session:
        existing_outboxes = list(session.scalars(select(AlertOutbox)).all())
        assert len(existing_outboxes) == 4
        sample = existing_outboxes[-1]
        dup_decision = AssessmentDecision(
            incident_id=sample.incident_id,
            rule_id="R001",
            rule_version="v1",
            verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
            severity=SeverityLevel.CRITICAL,
            action=AssessmentAction.URGENT_ALERT,
            decision_reason="Replay check",
            assessed_at=t0 + timedelta(minutes=20),
        )
        _, newly_created = record_assessment_and_enqueue_alerts(
            session,
            decision=dup_decision,
            alert_inputs=[
                AlertOutboxItemInput(
                    incident_id=sample.incident_id,
                    channel=sample.channel,
                    action=AssessmentAction.URGENT_ALERT,
                    policy_version="v1",
                    change_identifier="replay",
                    idempotency_key=sample.idempotency_key,
                    payload=sample.payload,
                )
            ],
        )
        assert newly_created == []

    res_step5 = notifier_worker.run_once(now=t0 + timedelta(minutes=21))
    assert res_step5.claimed_count == 0
    assert len(tg_calls) == 2 and len(discord_calls) == 2


def test_deadline_initial_transmission_phase_blocked_aborts_and_closes_transport() -> None:
    """Scenario 1: Verify that when connection or header exchange hangs, the overall deadline aborts promptly,

    the handler coroutine is cancelled, and the underlying AsyncBaseTransport is cleanly closed.
    """
    handler_started = False
    handler_cancelled = False
    transport_closed = False

    class SlowConnectTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal handler_started, handler_cancelled
            handler_started = True
            try:
                # Server hangs during connection/header phase (3.0s >> deadline 0.25s)
                await asyncio.sleep(3.0)
                return httpx.Response(200, json={"ok": True})
            except asyncio.CancelledError:
                handler_cancelled = True
                raise

        async def aclose(self) -> None:
            nonlocal transport_closed
            transport_closed = True

    transport = SlowConnectTransport()
    adapter = TelegramAdapter(
        bot_token="123456:TEST_TOKEN",
        chat_id="-100999",
        connect_timeout_sec=0.05,
        write_timeout_sec=0.05,
        read_timeout_sec=0.15,
        transport=transport,
    )
    assert adapter.worst_case_duration_sec == pytest.approx(0.25, abs=0.01)

    msg = _make_sample_message(channel="telegram")
    t_start = time.perf_counter()
    send_res = adapter.send(msg)
    elapsed = time.perf_counter() - t_start

    # Must abort near the 0.25s deadline, strictly under 1.5s (never waiting 3.0s)
    assert elapsed < 1.5, f"Elapsed {elapsed:.2f}s exceeded expected deadline abort threshold"
    assert send_res.result == AlertDeliveryResult.TRANSIENT_FAILURE
    assert send_res.http_status is None
    assert "exceeded" in (send_res.error_message or "").lower()

    # The background HTTP task was started and cancelled, and transport was closed
    assert handler_started is True
    assert handler_cancelled is True
    assert transport_closed is True


def test_deadline_response_body_blocked_and_trickle_feed_aborts_and_closes_stream() -> None:
    """Scenario 2: Verify that when response streaming hangs (either a single stalled chunk or

    a slow trickle-feed exceeding overall deadline), the overall deadline aborts promptly,
    the stream is cancelled, its aclose() is invoked, and no synchronous blocking paths are used.
    """
    # 2-A: Single chunk blocked longer than deadline
    stream_a_started = False
    stream_a_closed = False
    stream_a_cancelled = False

    class SlowSingleChunkStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal stream_a_started, stream_a_cancelled
            stream_a_started = True
            yield b'{"status":'
            try:
                # Chunk 2 hangs indefinitely (3.0s >> deadline 0.25s)
                await asyncio.sleep(3.0)
                yield b'"ok"}'
            except asyncio.CancelledError:
                stream_a_cancelled = True
                raise

        async def aclose(self) -> None:
            nonlocal stream_a_closed
            stream_a_closed = True

    def slow_chunk_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            stream=SlowSingleChunkStream(),
            headers={"Content-Type": "application/json"},
        )

    adapter_a = DiscordWebhookAdapter(
        webhook_url="https://discord.com/api/webhooks/123/TEST_TOKEN",
        connect_timeout_sec=0.05,
        write_timeout_sec=0.05,
        read_timeout_sec=0.15,
        transport=AsyncMockTransport(slow_chunk_handler),
    )
    t_start_a = time.perf_counter()
    res_a = adapter_a.send(_make_sample_message(channel="discord"))
    elapsed_a = time.perf_counter() - t_start_a

    assert elapsed_a < 1.5, f"Elapsed {elapsed_a:.2f}s exceeded expected deadline threshold"
    assert res_a.result == AlertDeliveryResult.TRANSIENT_FAILURE
    assert res_a.http_status is None
    assert "exceeded" in (res_a.error_message or "").lower()
    assert stream_a_started is True
    assert stream_a_cancelled is True
    assert stream_a_closed is True

    # 2-B: Trickle-feed / slowloris where each chunk arrives faster than socket read timeout (0.04s < 0.15s)
    # but the cumulative streaming duration (4.0s) breaches the overall wall-clock deadline (0.25s)
    stream_b_started = False
    stream_b_closed = False
    stream_b_cancelled = False
    chunks_b_yielded = 0

    class TrickleFeedByteStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal stream_b_started, stream_b_cancelled, chunks_b_yielded
            stream_b_started = True
            for i in range(100):
                try:
                    await asyncio.sleep(0.04)  # 40ms interval << 150ms read_timeout
                    yield f'{{"chunk": {i}}}\n'.encode("utf-8")
                    chunks_b_yielded += 1
                except asyncio.CancelledError:
                    stream_b_cancelled = True
                    raise

        async def aclose(self) -> None:
            nonlocal stream_b_closed
            stream_b_closed = True

    def trickle_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            stream=TrickleFeedByteStream(),
            headers={"Content-Type": "application/json"},
        )

    adapter_b = TelegramAdapter(
        bot_token="123456:TEST_TOKEN",
        chat_id="-100999",
        connect_timeout_sec=0.05,
        write_timeout_sec=0.05,
        read_timeout_sec=0.15,
        transport=AsyncMockTransport(trickle_handler),
    )
    t_start_b = time.perf_counter()
    res_b = adapter_b.send(_make_sample_message(channel="telegram"))
    elapsed_b = time.perf_counter() - t_start_b

    assert elapsed_b < 1.5, f"Elapsed {elapsed_b:.2f}s exceeded expected deadline threshold"
    assert res_b.result == AlertDeliveryResult.TRANSIENT_FAILURE
    assert "exceeded" in (res_b.error_message or "").lower()
    assert stream_b_started is True
    assert stream_b_closed is True
    # Aborted near 0.25s deadline, yielding only a fraction of the 100 chunks (~5-8 chunks)
    assert chunks_b_yielded < 25


def test_deadline_worker_integration_transient_failure_and_prior_success_short_circuit() -> None:
    """Scenario 3: Verify worker integration when an external HTTP request breaches its deadline,

    and verify short-circuit state transition when a prior SUCCESS record exists in DB.
    - Attempt 1: Aborts at deadline, atomically records AlertDelivery(TRANSIENT_FAILURE),
      transitions outbox to RETRY_WAIT, releases locked_until immediately, and leaves zero background tasks.
    - Mock prior success record: Insert an AlertDelivery(SUCCESS) row in DB to mock a scenario where
      the external message was confirmed delivered out-of-band or by a peer worker.
    - Retry: Subsequent worker run discovers the prior SUCCESS history during pre-send verification,
      short-circuits re-transmission, transitions outbox to SENT, suppresses duplicate HTTP calls (0 calls),
      and preserves complete forensic history.
    """
    session_factory = _create_sqlite_session_factory()
    t0 = datetime(2026, 11, 1, 14, 0, 0, tzinfo=timezone.utc)

    # 1. Adapter that hangs past the 0.25s deadline on Attempt 1
    attempt1_called = 0

    async def hanging_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempt1_called
        attempt1_called += 1
        await asyncio.sleep(2.0)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 999}})

    adapter1 = TelegramAdapter(
        bot_token="123456:TEST_TOKEN",
        chat_id="-100999",
        connect_timeout_sec=0.05,
        write_timeout_sec=0.05,
        read_timeout_sec=0.15,
        transport=AsyncMockTransport(hanging_handler),
    )

    with session_scope(session_factory) as session:
        inc = _seed_incident(session)
        job = AlertOutbox(
            incident_id=inc.id,
            channel="telegram",
            idempotency_key="alert:1:telegram:urgent:v1:deadline_worker_flow",
            status=AlertOutboxStatus.PENDING,
            claim_generation=0,
            attempt_count=0,
            next_attempt_at=t0,
            payload={"title": "Deadline Worker Flow Test"},
            created_at=t0,
            updated_at=t0,
        )
        session.add(job)
        session.flush()
        job_id = job.id

    worker1 = NotificationWorker(
        session_factory,
        adapters=[adapter1],
        settings=Settings(alert_lock_timeout_sec=120, alert_safety_margin_sec=2.0),
    )

    # Run 1: Aborts cleanly at 0.25s deadline -> TRANSIENT_FAILURE -> RETRY_WAIT
    res1 = worker1.run_once(now=t0)
    assert res1.claimed_count == 1
    assert res1.sent_count == 0
    assert res1.retry_scheduled_count == 1
    assert attempt1_called == 1

    with session_scope(session_factory) as session:
        outbox1 = session.get(AlertOutbox, job_id)
        assert outbox1 is not None
        assert outbox1.status == AlertOutboxStatus.RETRY_WAIT
        assert outbox1.locked_until is None  # Lease released immediately!
        assert outbox1.attempt_count == 1
        t_retry = ensure_utc(outbox1.next_attempt_at)
        assert t_retry is not None and t_retry > t0

        deliveries1 = list(
            session.scalars(
                select(AlertDelivery).where(AlertDelivery.outbox_id == job_id)
            ).all()
        )
        assert len(deliveries1) == 1
        assert deliveries1[0].result == AlertDeliveryResult.TRANSIENT_FAILURE
        assert "exceeded" in (deliveries1[0].error_message or "").lower()

    # 2. Mock scenario where prior SUCCESS delivery record exists in DB
    t_prior_success = t0 + timedelta(seconds=1)
    with session_scope(session_factory) as session:
        prior_success_delivery = AlertDelivery(
            outbox_id=job_id,
            channel="telegram",
            result=AlertDeliveryResult.SUCCESS,
            external_message_id="tg-prior-success-999",
            http_status=200,
            duration_ms=250,
            error_message="[PRIOR_SUCCESS] Confirmed delivery recorded in forensic audit log",
            attempted_at=t_prior_success,
        )
        session.add(prior_success_delivery)
        session.flush()

    # 3. Worker retry at next_attempt_at: verify zero duplicate HTTP calls
    retry_adapter_calls = 0

    def retry_handler(request: httpx.Request) -> httpx.Response:
        nonlocal retry_adapter_calls
        retry_adapter_calls += 1
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1000}})

    retry_adapter = TelegramAdapter(
        bot_token="123456:TEST_TOKEN",
        chat_id="-100999",
        transport=AsyncMockTransport(retry_handler),
    )
    worker2 = NotificationWorker(
        session_factory,
        adapters=[retry_adapter],
        settings=Settings(alert_lock_timeout_sec=120, alert_safety_margin_sec=2.0),
    )

    res2 = worker2.run_once(now=t_retry)

    # Pre-send verification discovered prior SUCCESS -> short-circuits external HTTP call!
    assert res2.claimed_count == 1
    assert res2.sent_count == 1
    assert res2.dedup_short_circuited_count == 1
    assert retry_adapter_calls == 0, "Duplicate external send must be strictly suppressed!"

    with session_scope(session_factory) as session:
        final_outbox = session.get(AlertOutbox, job_id)
        assert final_outbox is not None
        assert final_outbox.status == AlertOutboxStatus.SENT
        assert final_outbox.locked_until is None
        assert ensure_utc(final_outbox.sent_at) == t_prior_success

        all_deliveries = list(
            session.scalars(
                select(AlertDelivery)
                .where(AlertDelivery.outbox_id == job_id)
                .order_by(AlertDelivery.id.asc())
            ).all()
        )
        # Full forensic auditability preserved: both the initial timeout attempt and the prior success
        assert len(all_deliveries) == 2
        assert all_deliveries[0].result == AlertDeliveryResult.TRANSIENT_FAILURE
        assert all_deliveries[1].result == AlertDeliveryResult.SUCCESS
        assert all_deliveries[1].external_message_id == "tg-prior-success-999"


def test_execute_http_request_with_deadline_fails_fast_in_running_event_loop_and_adapter_succeeds_via_thread() -> None:
    """Verify that execute_http_request_with_deadline strictly guards against blocking event loops:

    1. Directly invoking inside an active event loop immediately raises RuntimeError.
    2. Offloading an adapter delivery (e.g. TelegramAdapter.send) from an async context to a
       worker thread via asyncio.to_thread succeeds cleanly and returns AlertDeliveryResult.SUCCESS.
    """
    async def _exercise() -> None:
        # 1. Direct invocation inside running loop must raise RuntimeError
        with pytest.raises(RuntimeError, match="cannot be called directly from a running event loop"):
            execute_http_request_with_deadline(
                "GET",
                "https://api.telegram.org/bot123/getMe",
                deadline_sec=1.0,
                transport=AsyncMockTransport(lambda req: httpx.Response(200, json={"ok": True})),
            )

        # 2. Asynchronous callers dispatch adapter.send to a worker thread via asyncio.to_thread
        adapter = TelegramAdapter(
            bot_token="123456:ASYNC_DISPATCH_TOKEN",
            chat_id="-100999",
            transport=AsyncMockTransport(
                lambda req: httpx.Response(
                    200,
                    json={"ok": True, "result": {"message_id": 7777}},
                )
            ),
        )
        msg = _make_sample_message(channel="telegram")
        send_res = await asyncio.to_thread(adapter.send, msg)

        assert send_res.result == AlertDeliveryResult.SUCCESS
        assert send_res.http_status == 200
        assert send_res.external_message_id == "7777"
        assert send_res.error_message is None

    asyncio.run(_exercise())

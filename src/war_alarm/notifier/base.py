"""Base contracts, DTOs, message formatting, and secret sanitization for T06 Notifier.

Implements Blueprint Section 1.1, 5.1, 5.2, 6.1, 7.1, 7.2, and 9.2:
- Channel-agnostic `NotificationChannelAdapter` interface and `ChannelSendResult`
- Explainable `AlertMessage` rendering preserving verification status vs. severity
- Secret URL/token masking (`sanitize_error_message`) preventing credential leaks into DB/logs
- Cooperative wall-clock HTTP execution deadline (`execute_http_request_with_deadline`)

Delivery Guarantee:
At-Least-Once Delivery with Multi-Layer Deduplication & Fencing CAS.
Due to the Two Generals' Problem inherent to distributed HTTP push notifications,
exactly-once delivery cannot be guaranteed across external third-party boundaries if
a network partition or client timeout occurs after the remote provider processes the request
but before the client receives the acknowledgment.
The architecture combines 4-way fencing CAS, idempotent headers (`X-Idempotency-Key`),
and prior-success short-circuit caching to achieve robust at-least-once delivery with
best-effort duplicate suppression and complete forensic auditability (`AlertDelivery`).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from collections.abc import Sequence
from datetime import datetime
import re
import time
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from war_alarm.db.models import AlertOutbox
from war_alarm.domain.enums import AlertDeliveryResult
from war_alarm.domain.keys import ensure_utc

DEFAULT_NOTIFIER_USER_AGENT = (
    "WarAlarm-OSINT-Notifier/0.1.0 (+https://github.com/leeon3345/warAlarm)"
)

_VERIFICATION_LABELS: dict[str, str] = {
    "official_confirmed": "공식 기관 확인",
    "multi_source_confirmed": "독립 복수 출처 교차 확인",
    "single_source": "단일 출처 보고 (교차 확인 전)",
    "unverified": "미확인 초기 보고",
}

_SEVERITY_LABELS: dict[str, str] = {
    "critical": "긴급(CRITICAL)",
    "high": "높음(HIGH)",
    "caution": "주의(CAUTION)",
    "info": "정보(INFO)",
}

_ACTION_LABELS: dict[str, str] = {
    "urgent_alert": "긴급 경보",
    "standard_alert": "일반 알림",
    "operator_review": "운영자 검토 요청",
    "log_only": "기록 보관",
    "tension_index": "긴장도 지수",
}


def _sanitize_article_url(url: Any) -> str | None:
    """Validate and sanitize an article URL for notification delivery."""
    if not url or not isinstance(url, str):
        return None
    val = url.strip()
    if not val or any(ord(ch) < 32 or ord(ch) == 127 for ch in val):
        return None
    from urllib.parse import urlsplit

    try:
        parsed = urlsplit(val)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https"):
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if not parsed.hostname:
        return None
    return val

_TELEGRAM_BOT_TOKEN_RE = re.compile(r"/bot[^/\s'\"]+")
_DISCORD_WEBHOOK_RE = re.compile(r"(/api/(?:v\d+/)?webhooks/\d+/)[^/?#\s'\"]+")
_SLACK_WEBHOOK_RE = re.compile(r"(/services/)[^/\s'\"]+/[^/\s'\"]+/[^/?#\s'\"]+")
_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(authorization)\s*([:=])\s*(?:bearer\s+)?([^\s,;'\"]+)"
)
_API_KEY_HEADER_RE = re.compile(
    r"(?i)\b(x-goog-api-key|x-api-key)\s*([:=])\s*([^\s,;'\"]+)"
)
_GOOGLE_API_KEY_VALUE_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")
_TOKEN_KV_RE = re.compile(
    r"(?i)\b(bearer|bot_token|token)\s*(?:([:=])\s*|\s+)([^\s,;'\"]+)"
)
_PG_DSN_FULL_RE = re.compile(
    r"(?i)\b(postgresql(?:\+[a-z0-9_]+)?://)(?:[^:@\s/]+(?::[^@\s/]+)?@)?([^/\s?#]+)(?:/([^\s?#;'\"]*))?"
)
_PG_CONNECTION_FAIL_RE = re.compile(
    r"""(?i)connection to server at ["']?[^"'\s,]+["']?,\s*port\s*\d+\s*failed"""
)
_PG_HOST_REFUSED_RE = re.compile(
    r"""(?i)(?:on host|to server at)\s+["']?[^"'\s,]+["']?\s+and accepting\s+TCP/IP connections on port\s*\d+"""
)
_PG_USER_FAIL_RE = re.compile(
    r"""(?i)\b((?:for\s+user|role)\s+)(?:(["'])([^"'\s]+)\2|([a-zA-Z0-9_.-]+))"""
)
_SQL_PARAMETERS_RE = re.compile(r"(?i)(\[parameters:\s*)[^\]]+(\])", re.DOTALL)
_HEALTHCHECKS_UUID_RE = re.compile(
    r"""(?i)(https?://(?:[a-zA-Z0-9.-]+\.)?hc-ping\.com/)[0-9a-fA-F-]+(?=[/?#\s'"]|$)"""
)
_BETTERSTACK_TOKEN_RE = re.compile(
    r"""(?i)(https?://(?:uptime|incidents)\.betterstack\.com/api/v1/heartbeat/)[0-9a-zA-Z_-]+(?=[/?#\s'"]|$)"""
)
_GENERIC_WEBHOOK_TOKEN_RE = re.compile(
    r"""(?i)(/(?:api/v\d+/)?(?:heartbeat|telemetry|webhooks?|hooks?)/)[0-9a-zA-Z_-]{8,}(?=[/?#\s'"]|$)"""
)
_QUERY_SECRET_RE = re.compile(
    r"""(?i)([?&](?:token|secret|key|api_key|password|servicekey|service_key)=)[^&\s'"]+"""
)


def sanitize_error_message(
    message: str | None,
    *,
    extra_secrets: Sequence[str] = (),
) -> str | None:
    """Redact bot tokens, webhook secrets, DB credentials/hosts/users, SQL parameters, and auth headers."""
    if message is None:
        return None
    sanitized = message
    for secret in extra_secrets:
        clean = secret.strip() if secret else ""
        if clean:
            sanitized = sanitized.replace(clean, "***REDACTED***")

    sanitized = _PG_DSN_FULL_RE.sub(r"\1***REDACTED_AUTH***@***REDACTED_HOST***/\3", sanitized)
    sanitized = _PG_CONNECTION_FAIL_RE.sub('connection to server at "***REDACTED_HOST***", port *** failed', sanitized)
    sanitized = _PG_HOST_REFUSED_RE.sub('on host "***REDACTED_HOST***" and accepting TCP/IP connections on port ***', sanitized)
    sanitized = _PG_USER_FAIL_RE.sub(lambda m: f"{m.group(1)}{m.group(2) or ''}***REDACTED_USER***{m.group(2) or ''}", sanitized)
    sanitized = _SQL_PARAMETERS_RE.sub(r"\1***REDACTED_SQL_PARAMS***\2", sanitized)
    sanitized = _TELEGRAM_BOT_TOKEN_RE.sub("/bot***REDACTED***", sanitized)
    sanitized = _DISCORD_WEBHOOK_RE.sub(r"\1***REDACTED***", sanitized)
    sanitized = _SLACK_WEBHOOK_RE.sub(r"\1***REDACTED***", sanitized)
    sanitized = _HEALTHCHECKS_UUID_RE.sub(r"\1***REDACTED_HC_UUID***", sanitized)
    sanitized = _BETTERSTACK_TOKEN_RE.sub(r"\1***REDACTED_TOKEN***", sanitized)
    sanitized = _GENERIC_WEBHOOK_TOKEN_RE.sub(r"\1***REDACTED_TOKEN***", sanitized)
    sanitized = _QUERY_SECRET_RE.sub(r"\1***REDACTED***", sanitized)
    sanitized = _AUTH_HEADER_RE.sub(r"\1\2 ***REDACTED***", sanitized)
    sanitized = _API_KEY_HEADER_RE.sub(r"\1\2 ***REDACTED***", sanitized)
    sanitized = _GOOGLE_API_KEY_VALUE_RE.sub("***REDACTED_GOOGLE_API_KEY***", sanitized)
    sanitized = _TOKEN_KV_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2) or ''} ***REDACTED***",
        sanitized,
    )
    return sanitized


def classify_http_status(status_code: int) -> AlertDeliveryResult:
    """Classify HTTP status codes into SUCCESS, TRANSIENT_FAILURE, or PERMANENT_FAILURE (T06).

    - 200..299: SUCCESS
    - 408 (Request Timeout), 429 (Rate Limit), 500..599 (Server Errors): TRANSIENT_FAILURE
    - 400..499 (excluding 408 and 429; e.g., 400, 401, 403, 404, 422): PERMANENT_FAILURE
    """
    if 200 <= status_code < 300:
        return AlertDeliveryResult.SUCCESS
    if status_code in (408, 429) or 500 <= status_code <= 599:
        return AlertDeliveryResult.TRANSIENT_FAILURE
    if 400 <= status_code < 500:
        return AlertDeliveryResult.PERMANENT_FAILURE
    return AlertDeliveryResult.TRANSIENT_FAILURE


class OutboxFencingLostError(Exception):
    """Raised when an AlertOutbox fencing token or lease has expired or been overtaken."""

    def __init__(self, message: str, *, outbox_id: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.outbox_id = outbox_id


class ClaimedOutboxContext(BaseModel):
    """Immutable snapshot of a claimed AlertOutbox job captured prior to closing TX1."""

    model_config = ConfigDict(frozen=True)

    outbox_id: int = Field(gt=0)
    incident_id: int = Field(gt=0)
    assessment_id: int | None = None
    channel: str = Field(min_length=1, max_length=64)
    idempotency_key: str = Field(min_length=1, max_length=255)
    claim_generation: int = Field(ge=1)
    locked_until: datetime
    attempt_count: int = Field(ge=0)
    payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator("locked_until", mode="before")
    @classmethod
    def _validate_locked_until(cls, value: datetime) -> datetime:
        res = ensure_utc(value, field_name="locked_until")
        assert res is not None
        return res

    @classmethod
    def from_orm_row(cls, row: AlertOutbox) -> "ClaimedOutboxContext":
        if row.locked_until is None:
            raise ValueError(f"Claimed AlertOutbox {row.id} is missing locked_until")
        return cls(
            outbox_id=row.id,
            incident_id=row.incident_id,
            assessment_id=row.assessment_id,
            channel=row.channel,
            idempotency_key=row.idempotency_key,
            claim_generation=row.claim_generation,
            locked_until=row.locked_until,
            attempt_count=row.attempt_count,
            payload=dict(row.payload or {}),
        )


AI_DISSENT_NOTICE = "AI 이견: 규칙은 위험으로 판정했으나 AI는 비위험으로 판단했습니다. 원문 확인을 권장합니다."


class AlertMessage(BaseModel):
    """Normalized notification payload passed to a `NotificationChannelAdapter`.

    Preserves 3-axis explainability (`verification`, `severity`, `action`, `decision_reason`)
    so recipients can always distinguish official confirmations from corroborating reports.
    """

    model_config = ConfigDict(frozen=True)

    outbox_id: int = Field(gt=0)
    incident_id: int = Field(gt=0)
    channel: str = Field(min_length=1, max_length=64)
    idempotency_key: str = Field(min_length=1, max_length=255)
    title: str = Field(min_length=1)
    severity: str = Field(default="info")
    verification: str = Field(default="unverified")
    action: str = Field(default="standard_alert")
    region: str | None = None
    change_identifier: str = Field(default="initial")
    decision_reason: str = Field(default="")
    url: str | None = None
    summary: str | None = None
    ai_dissent: bool = False
    raw_payload: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_outbox_context(cls, ctx: ClaimedOutboxContext) -> "AlertMessage":
        data = ctx.payload or {}
        raw_title = str(data.get("title") or "").strip() or f"Incident #{ctx.incident_id} Alert"
        raw_region = data.get("region")
        region_str = str(raw_region).strip() if raw_region else None
        raw_summary = str(data.get("summary") or "").strip()
        return cls(
            outbox_id=ctx.outbox_id,
            incident_id=ctx.incident_id,
            channel=ctx.channel.strip().lower(),
            idempotency_key=ctx.idempotency_key,
            title=raw_title,
            severity=str(data.get("severity") or "info").strip().lower(),
            verification=str(data.get("verification") or "unverified").strip().lower(),
            action=str(data.get("action") or "standard_alert").strip().lower(),
            region=region_str or None,
            change_identifier=str(data.get("change_identifier") or "initial").strip(),
            decision_reason=str(data.get("decision_reason") or "").strip(),
            url=_sanitize_article_url(data.get("url")),
            summary=raw_summary or None,
            ai_dissent=bool(data.get("ai_dissent")),
            raw_payload=dict(data),
        )

    @property
    def verification_label(self) -> str:
        return _VERIFICATION_LABELS.get(self.verification, self.verification)

    @property
    def severity_label(self) -> str:
        return _SEVERITY_LABELS.get(self.severity, self.severity.upper())

    @property
    def action_label(self) -> str:
        return _ACTION_LABELS.get(self.action, self.action)

    def format_plain_text(self) -> str:
        """Render a deterministic, plain-text crisis notification free of markup injection risks."""
        region_display = self.region or "미지정"
        is_tension = self.action == "tension_index"
        lines = [
            f"[{self.action_label} | {self.verification_label}] {self.title}",
            *([] if is_tension else [f"- 사건 ID: #{self.incident_id}"]),
            f"- 심각도: {self.severity_label}",
            f"- 사실 확인: {self.verification_label}",
            f"- 지역: {region_display}",
            f"- 구분: {self.change_identifier}",
        ]
        if self.decision_reason:
            lines.append(f"- 판정 근거: {self.decision_reason}")
        if self.ai_dissent:
            lines.append(f"- {AI_DISSENT_NOTICE}")
        return "\n".join(lines)


class ChannelSendResult(BaseModel):
    """Normalized outcome returned by `NotificationChannelAdapter.send`."""

    model_config = ConfigDict(frozen=True)

    result: AlertDeliveryResult
    http_status: int | None = Field(default=None, ge=100, le=599)
    external_message_id: str | None = Field(default=None, max_length=255)
    retry_after_seconds: int | None = Field(default=None, ge=0)
    error_message: str | None = None
    duration_ms: int = Field(default=0, ge=0)


class NotifierBatchResult(BaseModel):
    """Execution telemetry returned by `NotificationWorker.run_once`."""

    model_config = ConfigDict(frozen=True)

    recovered_stale_count: int = 0
    claimed_count: int = 0
    sent_count: int = 0
    retry_scheduled_count: int = 0
    dead_letter_count: int = 0
    fencing_aborted_count: int = 0
    dedup_short_circuited_count: int = 0
    budget_requeued_count: int = 0
    duration_ms: int = 0


def execute_http_request_with_deadline(
    client_or_method: httpx.Client | str,
    method_or_url: str = "",
    url_or_none: str | None = None,
    *,
    deadline_sec: float,
    json: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout: httpx.Timeout | None = None,
    max_response_bytes: int = 1024 * 1024,
) -> httpx.Response:
    """Execute an HTTP request and consume full response body enforcing a cooperative wall-clock deadline.

    Standard HTTPX `read` timeout is an idle socket timeout between chunks. If a slow or
    trickle-feed server streams response chunks slowly (e.g. 1 byte every 0.1s), standard socket
    timeouts will NEVER trigger, causing the request to overrun the worker's lease budget.
    Furthermore, thread-based timeouts cannot cancel blocking Python threads or prevent context-manager
    hangs upon exit.

    This function enforces a cooperative wall-clock deadline across the entire request lifecycle
    (connection, request transmission, header wait, and full body streaming) via cancellable
    asynchronous execution (`httpx.AsyncClient` + `asyncio.timeout`):

    Guarantee Scope & Boundaries:
    1. **Default HTTPX Async Transport (`httpx.AsyncHTTPTransport` / sockets)**:
       When `asyncio.timeout(deadline_sec)` fires, the underlying async socket reader/writer tasks
       are cancelled. `resp.aclose()` and `async_client.aclose()` close the connection pool and OS
       sockets, terminating network activity within standard cooperative async boundaries.
    2. **Cooperative Test Transports (`AsyncMockTransport` / `httpx.AsyncByteStream`)**:
       Test transports and async streaming generators that yield control via `await asyncio.sleep(...)`
       receive `asyncio.CancelledError`, invoke `aclose()`, and cleanly release resources.
    3. **Boundary Caveat on Arbitrary / Non-Cooperative Custom Transports**:
       Mere inheritance from `httpx.AsyncBaseTransport` cannot guarantee that an arbitrary 3rd-party
       transport cooperates with cancellation. If a custom transport runs unyielding synchronous C extensions,
       uninterruptible CPU loops, or suppresses `asyncio.CancelledError`, Python's cooperative async model
       cannot preemptively abort it without terminating the process.
    4. **Execution Environment Constraint (Synchronous-Only Callers)**:
       This function is explicitly designed for synchronous execution environments (e.g., background worker
       threads, CLI tools, cron jobs). Calling this function directly from a running event loop will
       synchronously block the caller's event loop; therefore, it immediately raises `RuntimeError` if an
       active loop is detected. Asynchronous callers (such as FastAPI endpoints in T07) must dispatch the call
       to a worker thread via `await asyncio.to_thread(adapter.send, message)`.
    """
    if isinstance(client_or_method, httpx.Client):
        client = client_or_method
        method = method_or_url
        url = url_or_none or ""
        if transport is None and hasattr(client, "_transport"):
            transport = client._transport  # type: ignore[assignment]
        if timeout is None and hasattr(client, "timeout"):
            timeout = client.timeout
    else:
        method = client_or_method
        url = method_or_url

    if transport is not None and not isinstance(transport, httpx.AsyncBaseTransport):
        raise TypeError(
            f"execute_http_request_with_deadline requires an httpx.AsyncBaseTransport for "
            f"cancellable asynchronous deadline enforcement, got {type(transport).__name__}"
        )

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop is not None and loop.is_running():
        raise RuntimeError(
            "execute_http_request_with_deadline is designed for synchronous execution contexts "
            "(e.g., background worker threads, CLI, cron jobs) and cannot be called directly from "
            "a running event loop because doing so would synchronously block the caller's event loop. "
            "If calling from an asynchronous context (such as a FastAPI route handler), dispatch it to a "
            "worker thread via `await asyncio.to_thread(adapter.send, message)`."
        )

    effective_timeout = timeout or httpx.Timeout(deadline_sec)
    t_start = time.monotonic()
    t_deadline = t_start + deadline_sec

    async def _async_call() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=transport,
            timeout=effective_timeout,
            follow_redirects=False,
        ) as async_client:
            req = async_client.build_request(
                method=method,
                url=url,
                json=json,
                headers=headers,
            )
            resp = await async_client.send(req, stream=True)
            if not isinstance(resp.stream, httpx.AsyncByteStream):
                await resp.aclose()
                raise TypeError(
                    f"Deadline-enforced HTTP requests require an AsyncByteStream response stream, got {type(resp.stream).__name__}"
                )

            chunks: list[bytes] = []
            total_len = 0
            try:
                async for chunk in resp.aiter_bytes():
                    if time.monotonic() > t_deadline:
                        raise httpx.ReadTimeout(
                            f"Overall HTTP request deadline of {deadline_sec:.2f}s exceeded during streaming response body",
                            request=req,
                        )
                    chunks.append(chunk)
                    total_len += len(chunk)
                    if total_len > max_response_bytes:
                        raise httpx.ResponseHandlingError(
                            f"Response body exceeded maximum allowed limit ({max_response_bytes} bytes)"
                        )
            finally:
                await resp.aclose()

            clean_headers = [
                (k, v)
                for k, v in resp.headers.raw
                if k.lower() not in (b"content-encoding", b"content-length")
            ]

            return httpx.Response(
                status_code=resp.status_code,
                headers=clean_headers,
                content=b"".join(chunks),
                request=req,
                extensions=resp.extensions,
            )

    async def _run_with_deadline() -> httpx.Response:
        async with asyncio.timeout(deadline_sec):
            return await _async_call()

    try:
        return asyncio.run(_run_with_deadline())
    except (TimeoutError, asyncio.TimeoutError):
        req_ref = httpx.Request(method=method, url=url, json=json, headers=headers)
        raise httpx.ReadTimeout(
            f"Overall HTTP execution deadline of {deadline_sec:.2f}s exceeded",
            request=req_ref,
        )


class NotificationChannelAdapter(ABC):
    """Abstract interface for multi-channel alert delivery adapters (T06)."""

    @property
    @abstractmethod
    def channel_name(self) -> str:
        """Canonical lowercase channel identifier matching `AlertOutbox.channel`."""
        raise NotImplementedError

    @property
    def worst_case_duration_sec(self) -> float:
        """Cooperative wall-clock deadline bound for total execution time across connect, write, and body streaming."""
        return 16.0

    @abstractmethod
    def send(self, message: AlertMessage) -> ChannelSendResult:
        """Send an `AlertMessage` and return a classified `ChannelSendResult`."""
        raise NotImplementedError

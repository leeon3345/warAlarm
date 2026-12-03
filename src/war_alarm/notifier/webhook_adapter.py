"""Webhook notification adapters for Discord and Slack (T06).

Implements:
- Downstream `X-Idempotency-Key` header propagation from `AlertOutbox.idempotency_key`
- Discord Webhook (`?wait=true` message ID capture, structured severity embeds, JSON/header 429 Retry-After)
- Slack Incoming Webhook (Block Kit + plain-text fallback, `"ok"` / JSON response parsing, 429 Retry-After)
- Strict webhook secret URL masking in all persisted error messages
"""

from __future__ import annotations

from abc import abstractmethod
import math
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from pydantic import SecretStr

from war_alarm.collector.http_client import parse_retry_after
from war_alarm.domain.enums import AlertDeliveryResult
from war_alarm.notifier.base import (
    AI_DISSENT_NOTICE,
    DEFAULT_NOTIFIER_USER_AGENT,
    AlertMessage,
    ChannelSendResult,
    NotificationChannelAdapter,
    classify_http_status,
    execute_http_request_with_deadline,
    sanitize_error_message,
)

_DISCORD_SEVERITY_COLORS: dict[str, int] = {
    "critical": 0xE53935,
    "high": 0xFB8C00,
    "caution": 0xFDD835,
    "info": 0x1E88E5,
}

_SLACK_PERMANENT_ERRORS = frozenset(
    {
        "invalid_auth",
        "account_inactive",
        "token_revoked",
        "no_permission",
        "channel_not_found",
        "is_archived",
        "no_service",
        "no_service_id",
        "no_team",
        "invalid_payload",
    }
)


def _append_discord_wait_param(url: str) -> str:
    parsed = urlsplit(url)
    if not parsed.scheme or not parsed.netloc:
        return url
    query_pairs = parse_qsl(parsed.query, keep_blank_values=True)
    if not any(k.lower() == "wait" for k, _ in query_pairs):
        query_pairs.append(("wait", "true"))
    return urlunsplit(
        (
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            urlencode(query_pairs, doseq=True),
            parsed.fragment,
        )
    )


def _extract_webhook_retry_after(
    json_body: dict[str, Any] | None,
    headers: httpx.Headers,
) -> int | None:
    header_ra = parse_retry_after(headers.get("retry-after"))
    if isinstance(json_body, dict):
        raw_ra = json_body.get("retry_after")
        if isinstance(raw_ra, (int, float)) and raw_ra >= 0:
            return int(math.ceil(float(raw_ra)))
        if isinstance(raw_ra, str):
            try:
                val = float(raw_ra.strip())
                if val >= 0:
                    return int(math.ceil(val))
            except ValueError:
                pass
    return header_ra


class _BaseWebhookAdapter(NotificationChannelAdapter):
    """Shared HTTP POST transport, timeout handling, and secret redaction for webhook channels."""

    def __init__(
        self,
        *,
        webhook_url: str | SecretStr | None,
        channel_name: str,
        connect_timeout_sec: float = 3.0,
        read_timeout_sec: float = 10.0,
        write_timeout_sec: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        raw_url = (
            webhook_url.get_secret_value()
            if isinstance(webhook_url, SecretStr)
            else (webhook_url or "")
        )
        self._webhook_url = raw_url.strip()
        self._channel_name = channel_name.strip().lower()
        self._connect_timeout_sec = connect_timeout_sec
        self._read_timeout_sec = read_timeout_sec
        self._write_timeout_sec = (
            write_timeout_sec if write_timeout_sec is not None else connect_timeout_sec
        )
        self._transport = transport

    @property
    def channel_name(self) -> str:
        return self._channel_name

    @property
    def worst_case_duration_sec(self) -> float:
        return self._connect_timeout_sec + self._write_timeout_sec + self._read_timeout_sec

    def _sanitize(self, message: str | None) -> str | None:
        secrets = [self._webhook_url] if self._webhook_url else []
        return sanitize_error_message(message, extra_secrets=secrets)

    def _resolve_target_url(self) -> str:
        return self._webhook_url

    @abstractmethod
    def _build_payload(self, message: AlertMessage) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def _interpret_2xx_response(
        self,
        response: httpx.Response,
        parsed_json: dict[str, Any] | None,
        duration_ms: int,
    ) -> ChannelSendResult:
        raise NotImplementedError

    def send(self, message: AlertMessage) -> ChannelSendResult:
        if not self._webhook_url:
            return ChannelSendResult(
                result=AlertDeliveryResult.PERMANENT_FAILURE,
                http_status=None,
                duration_ms=0,
                error_message=(
                    f"[CHANNEL_NOT_CONFIGURED] Webhook URL is missing for channel {self._channel_name!r}"
                ),
            )

        target_url = self._resolve_target_url()
        payload = self._build_payload(message)
        headers = {
            "Content-Type": "application/json",
            "User-Agent": DEFAULT_NOTIFIER_USER_AGENT,
            "X-Idempotency-Key": message.idempotency_key,
            "Accept-Encoding": "identity",
        }
        timeout = httpx.Timeout(
            connect=self._connect_timeout_sec,
            read=self._read_timeout_sec,
            write=self._write_timeout_sec,
            pool=self._connect_timeout_sec,
        )

        t0 = time.perf_counter()
        try:
            response = execute_http_request_with_deadline(
                "POST",
                target_url,
                deadline_sec=self.worst_case_duration_sec,
                json=payload,
                headers=headers,
                transport=self._transport,
                timeout=timeout,
            )
        except httpx.TimeoutException as exc:
            duration_ms = max(0, int((time.perf_counter() - t0) * 1000))
            return ChannelSendResult(
                result=AlertDeliveryResult.TRANSIENT_FAILURE,
                http_status=None,
                duration_ms=duration_ms,
                error_message=self._sanitize(
                    f"Webhook ({self._channel_name}) HTTP timeout: {exc}"
                ),
            )
        except httpx.HTTPError as exc:
            duration_ms = max(0, int((time.perf_counter() - t0) * 1000))
            return ChannelSendResult(
                result=AlertDeliveryResult.TRANSIENT_FAILURE,
                http_status=None,
                duration_ms=duration_ms,
                error_message=self._sanitize(
                    f"Webhook ({self._channel_name}) network error: {exc}"
                ),
            )

        duration_ms = max(0, int((time.perf_counter() - t0) * 1000))
        status = response.status_code

        parsed_json: dict[str, Any] | None = None
        if response.content:
            try:
                candidate = response.json()
                if isinstance(candidate, dict):
                    parsed_json = candidate
            except Exception:
                parsed_json = None

        if 200 <= status < 300:
            return self._interpret_2xx_response(response, parsed_json, duration_ms)

        classified = classify_http_status(status)
        retry_after = (
            _extract_webhook_retry_after(parsed_json, response.headers)
            if status == 429
            else None
        )
        body_snippet = ""
        if parsed_json is not None:
            body_snippet = str(
                parsed_json.get("message") or parsed_json.get("error") or ""
            ).strip()
        elif response.text:
            body_snippet = response.text.strip()[:200]

        detail = f"HTTP {status}: {body_snippet}" if body_snippet else f"HTTP {status}"
        return ChannelSendResult(
            result=classified,
            http_status=status if 100 <= status <= 599 else None,
            retry_after_seconds=retry_after,
            duration_ms=duration_ms,
            error_message=self._sanitize(detail),
        )


class DiscordWebhookAdapter(_BaseWebhookAdapter):
    """Discord Incoming Webhook adapter using `?wait=true` to capture created message IDs."""

    def __init__(
        self,
        *,
        webhook_url: str | SecretStr | None,
        channel_name: str = "discord",
        connect_timeout_sec: float = 10.0,
        read_timeout_sec: float = 15.0,
        write_timeout_sec: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(
            webhook_url=webhook_url,
            channel_name=channel_name,
            connect_timeout_sec=connect_timeout_sec,
            read_timeout_sec=read_timeout_sec,
            write_timeout_sec=write_timeout_sec,
            transport=transport,
        )

    def _resolve_target_url(self) -> str:
        return _append_discord_wait_param(self._webhook_url)

    def _build_payload(self, message: AlertMessage) -> dict[str, Any]:
        color = _DISCORD_SEVERITY_COLORS.get(message.severity, 0x1E88E5)
        fields: list[dict[str, Any]] = [
            {"name": "심각도", "value": message.severity_label, "inline": True},
            {"name": "사실 확인", "value": message.verification_label, "inline": True},
            {"name": "지역", "value": message.region or "미지정", "inline": True},
            {"name": "구분", "value": message.change_identifier, "inline": True},
        ]
        if message.decision_reason:
            fields.append(
                {
                    "name": "판정 근거",
                    "value": message.decision_reason[:1024],
                    "inline": False,
                }
            )
        if message.ai_dissent:
            fields.append({"name": "AI 이견", "value": AI_DISSENT_NOTICE[:1024], "inline": False})
        if message.url:
            fields.append(
                {
                    "name": "원문 기사",
                    "value": f"[기사 원문 바로가기 ↗]({message.url})",
                    "inline": False,
                }
            )
        embed: dict[str, Any] = {
            "title": f"[{message.action_label}] {message.title}",
            "color": color,
            "fields": fields,
            "footer": {
                "text": (
                    (
                        "한반도 긴장도 지수 알림 · 사건 알림과 별개"
                        if message.action == "tension_index"
                        else f"Incident #{message.incident_id}"
                    )
                    + (f" | {message.decision_reason}" if message.decision_reason else "")
                )[:2048]
            },
        }
        if message.url:
            embed["url"] = message.url
        if message.summary:
            embed["description"] = message.summary[:4000]
        return {
            "content": f"[{message.action_label} | {message.verification_label}] {message.title}",
            "embeds": [embed],
        }

    def _interpret_2xx_response(
        self,
        response: httpx.Response,
        parsed_json: dict[str, Any] | None,
        duration_ms: int,
    ) -> ChannelSendResult:
        ext_id: str | None = None
        if parsed_json is not None and parsed_json.get("id") is not None:
            ext_id = str(parsed_json["id"])
        return ChannelSendResult(
            result=AlertDeliveryResult.SUCCESS,
            http_status=response.status_code,
            external_message_id=ext_id,
            duration_ms=duration_ms,
        )


class SlackWebhookAdapter(_BaseWebhookAdapter):
    """Slack Incoming Webhook adapter with Block Kit formatting and error envelope checks."""

    def __init__(
        self,
        *,
        webhook_url: str | SecretStr | None,
        channel_name: str = "slack",
        connect_timeout_sec: float = 3.0,
        read_timeout_sec: float = 10.0,
        write_timeout_sec: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(
            webhook_url=webhook_url,
            channel_name=channel_name,
            connect_timeout_sec=connect_timeout_sec,
            read_timeout_sec=read_timeout_sec,
            write_timeout_sec=write_timeout_sec,
            transport=transport,
        )

    def _build_payload(self, message: AlertMessage) -> dict[str, Any]:
        header_text = f"[{message.action_label} | {message.verification_label}] {message.title}"
        blocks: list[dict[str, Any]] = [
            {
                "type": "header",
                "text": {"type": "plain_text", "text": header_text[:150]},
            },
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": f"*사건 ID:*\n#{message.incident_id}"},
                    {"type": "mrkdwn", "text": f"*심각도:*\n{message.severity_label}"},
                    {"type": "mrkdwn", "text": f"*사실 확인:*\n{message.verification_label}"},
                    {"type": "mrkdwn", "text": f"*지역:*\n{message.region or '미지정'}"},
                ],
            },
        ]
        if message.decision_reason:
            blocks.append(
                {
                    "type": "context",
                    "elements": [
                        {
                            "type": "plain_text",
                            "text": f"판정 근거 ({message.change_identifier}): {message.decision_reason}"[:2000],
                        }
                    ],
                }
            )
        if message.ai_dissent:
            blocks.append({"type": "context", "elements": [{"type": "plain_text", "text": AI_DISSENT_NOTICE}]})
        return {
            "text": message.format_plain_text(),
            "blocks": blocks,
        }

    def _interpret_2xx_response(
        self,
        response: httpx.Response,
        parsed_json: dict[str, Any] | None,
        duration_ms: int,
    ) -> ChannelSendResult:
        if parsed_json is not None and parsed_json.get("ok") is False:
            err_code = str(parsed_json.get("error") or "unknown_error").strip().lower()
            if err_code == "ratelimited":
                ra = _extract_webhook_retry_after(parsed_json, response.headers)
                return ChannelSendResult(
                    result=AlertDeliveryResult.TRANSIENT_FAILURE,
                    http_status=429,
                    retry_after_seconds=ra,
                    duration_ms=duration_ms,
                    error_message=self._sanitize("Slack API error: ratelimited"),
                )
            classified = (
                AlertDeliveryResult.PERMANENT_FAILURE
                if err_code in _SLACK_PERMANENT_ERRORS
                else AlertDeliveryResult.TRANSIENT_FAILURE
            )
            return ChannelSendResult(
                result=classified,
                http_status=response.status_code,
                duration_ms=duration_ms,
                error_message=self._sanitize(f"Slack API error: {err_code}"),
            )

        ext_id: str | None = None
        if parsed_json is not None:
            ts = parsed_json.get("ts") or parsed_json.get("message_ts")
            if ts is not None:
                ext_id = str(ts)
        if ext_id is None:
            req_id = response.headers.get("x-slack-req-id")
            if req_id:
                ext_id = req_id.strip()

        return ChannelSendResult(
            result=AlertDeliveryResult.SUCCESS,
            http_status=response.status_code,
            external_message_id=ext_id,
            duration_ms=duration_ms,
        )

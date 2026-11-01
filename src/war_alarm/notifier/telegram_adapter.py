"""Telegram Bot API notification channel adapter (T06).

Implements safe plain-text delivery via `POST /bot<token>/sendMessage`:
- Avoids MarkdownV2 entity parse errors on arbitrary OSINT headlines (preventing false HTTP 400s)
- Disables external link previews
- Extracts `result.message_id` as `external_message_id`
- Honors Telegram `parameters.retry_after` and HTTP `Retry-After` on 429
- Strictly redacts bot token from all recorded error strings
"""

from __future__ import annotations

import math
import time
from typing import Any

import httpx
from pydantic import SecretStr

from war_alarm.collector.http_client import parse_retry_after
from war_alarm.domain.enums import AlertDeliveryResult
from war_alarm.notifier.base import (
    DEFAULT_NOTIFIER_USER_AGENT,
    AlertMessage,
    ChannelSendResult,
    NotificationChannelAdapter,
    classify_http_status,
    execute_http_request_with_deadline,
    sanitize_error_message,
)


def _extract_telegram_retry_after(
    json_body: dict[str, Any] | None,
    headers: httpx.Headers,
) -> int | None:
    if isinstance(json_body, dict):
        params = json_body.get("parameters")
        if isinstance(params, dict):
            raw_ra = params.get("retry_after")
            if isinstance(raw_ra, (int, float)) and raw_ra >= 0:
                return int(math.ceil(float(raw_ra)))
            if isinstance(raw_ra, str) and raw_ra.strip().isdigit():
                return int(raw_ra.strip())
    return parse_retry_after(headers.get("retry-after"))


class TelegramAdapter(NotificationChannelAdapter):
    """Telegram Bot API (`sendMessage`) adapter with structured error classification."""

    def __init__(
        self,
        *,
        bot_token: str | SecretStr | None,
        chat_id: str | None,
        api_base_url: str = "https://api.telegram.org",
        connect_timeout_sec: float = 3.0,
        read_timeout_sec: float = 10.0,
        write_timeout_sec: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        channel_name: str = "telegram",
    ) -> None:
        raw_token = (
            bot_token.get_secret_value()
            if isinstance(bot_token, SecretStr)
            else (bot_token or "")
        )
        self._bot_token = raw_token.strip()
        self._chat_id = (chat_id or "").strip()
        self._api_base_url = api_base_url.rstrip("/")
        self._connect_timeout_sec = connect_timeout_sec
        self._read_timeout_sec = read_timeout_sec
        self._write_timeout_sec = (
            write_timeout_sec if write_timeout_sec is not None else connect_timeout_sec
        )
        self._transport = transport
        self._channel_name = channel_name.strip().lower()

    @property
    def channel_name(self) -> str:
        return self._channel_name

    @property
    def worst_case_duration_sec(self) -> float:
        return self._connect_timeout_sec + self._write_timeout_sec + self._read_timeout_sec

    def _sanitize(self, message: str | None) -> str | None:
        secrets = [self._bot_token] if self._bot_token else []
        return sanitize_error_message(message, extra_secrets=secrets)

    def send(self, message: AlertMessage) -> ChannelSendResult:
        if not self._bot_token or not self._chat_id:
            return ChannelSendResult(
                result=AlertDeliveryResult.PERMANENT_FAILURE,
                http_status=None,
                duration_ms=0,
                error_message="[CHANNEL_NOT_CONFIGURED] Telegram bot_token or chat_id is missing",
            )

        endpoint = f"{self._api_base_url}/bot{self._bot_token}/sendMessage"
        payload: dict[str, Any] = {
            "chat_id": self._chat_id,
            "text": message.format_plain_text(),
            "link_preview_options": {"is_disabled": True},
        }
        headers = {
            "Content-Type": "application/json",
            "User-Agent": DEFAULT_NOTIFIER_USER_AGENT,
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
                endpoint,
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
                error_message=self._sanitize(f"Telegram HTTP timeout: {exc}"),
            )
        except httpx.HTTPError as exc:
            duration_ms = max(0, int((time.perf_counter() - t0) * 1000))
            return ChannelSendResult(
                result=AlertDeliveryResult.TRANSIENT_FAILURE,
                http_status=None,
                duration_ms=duration_ms,
                error_message=self._sanitize(f"Telegram network/HTTP transport error: {exc}"),
            )

        duration_ms = max(0, int((time.perf_counter() - t0) * 1000))
        status = response.status_code

        parsed_json: dict[str, Any] | None = None
        try:
            candidate_json = response.json()
            if isinstance(candidate_json, dict):
                parsed_json = candidate_json
        except Exception:
            parsed_json = None

        description = (
            str(parsed_json.get("description") or "").strip()
            if parsed_json is not None
            else ""
        )

        # Handle explicit Telegram JSON error envelope (`{"ok": false, ...}`) even on unexpected HTTP codes
        if parsed_json is not None and parsed_json.get("ok") is False:
            raw_err_code = parsed_json.get("error_code")
            effective_status = (
                int(raw_err_code)
                if isinstance(raw_err_code, int) and 100 <= raw_err_code <= 599
                else (status if 400 <= status <= 599 else 502)
            )
            classified = classify_http_status(effective_status)
            retry_after = (
                _extract_telegram_retry_after(parsed_json, response.headers)
                if effective_status == 429
                else None
            )
            err_detail = description or f"Telegram API returned ok=false (code {effective_status})"
            return ChannelSendResult(
                result=classified,
                http_status=status if 100 <= status <= 599 else effective_status,
                retry_after_seconds=retry_after,
                duration_ms=duration_ms,
                error_message=self._sanitize(f"HTTP {effective_status}: {err_detail}"),
            )

        if 200 <= status < 300:
            if parsed_json is None or parsed_json.get("ok") is not True:
                return ChannelSendResult(
                    result=AlertDeliveryResult.TRANSIENT_FAILURE,
                    http_status=status,
                    duration_ms=duration_ms,
                    error_message=self._sanitize(
                        "Telegram returned HTTP 2xx with invalid or non-JSON body"
                    ),
                )
            result_obj = parsed_json.get("result")
            raw_msg_id = result_obj.get("message_id") if isinstance(result_obj, dict) else None
            ext_id = str(raw_msg_id) if raw_msg_id is not None else None
            return ChannelSendResult(
                result=AlertDeliveryResult.SUCCESS,
                http_status=status,
                external_message_id=ext_id,
                duration_ms=duration_ms,
            )

        classified = classify_http_status(status)
        retry_after = (
            _extract_telegram_retry_after(parsed_json, response.headers)
            if status == 429
            else None
        )
        err_text = description or f"Telegram HTTP {status}"
        return ChannelSendResult(
            result=classified,
            http_status=status if 100 <= status <= 599 else None,
            retry_after_seconds=retry_after,
            duration_ms=duration_ms,
            error_message=self._sanitize(f"HTTP {status}: {err_text}"),
        )

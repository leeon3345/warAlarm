"""Alert outbox worker and multi-channel notification adapters (T06)."""

from __future__ import annotations

from war_alarm.notifier.base import (
    DEFAULT_NOTIFIER_USER_AGENT,
    AlertMessage,
    ChannelSendResult,
    ClaimedOutboxContext,
    NotificationChannelAdapter,
    NotifierBatchResult,
    OutboxFencingLostError,
    classify_http_status,
    execute_http_request_with_deadline,
    sanitize_error_message,
)
from war_alarm.notifier.mock_adapter import MockNotificationAdapter
from war_alarm.notifier.telegram_adapter import TelegramAdapter
from war_alarm.notifier.webhook_adapter import (
    DiscordWebhookAdapter,
    SlackWebhookAdapter,
)
from war_alarm.notifier.worker import (
    NotificationWorker,
    build_adapters_from_settings,
)

__all__ = [
    "AlertMessage",
    "ChannelSendResult",
    "ClaimedOutboxContext",
    "DEFAULT_NOTIFIER_USER_AGENT",
    "DiscordWebhookAdapter",
    "MockNotificationAdapter",
    "NotificationChannelAdapter",
    "NotificationWorker",
    "NotifierBatchResult",
    "OutboxFencingLostError",
    "SlackWebhookAdapter",
    "TelegramAdapter",
    "build_adapters_from_settings",
    "classify_http_status",
    "execute_http_request_with_deadline",
    "sanitize_error_message",
]

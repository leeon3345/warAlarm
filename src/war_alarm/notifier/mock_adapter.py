"""In-memory deterministic Mock notification adapter for offline testing (T06).

Performs zero network I/O and supports scriptable outcomes (transient failures,
429 rate limits, permanent 4xx errors, and latency/clock-advance hooks).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Sequence
import threading

from war_alarm.domain.enums import AlertDeliveryResult
from war_alarm.notifier.base import (
    AlertMessage,
    ChannelSendResult,
    NotificationChannelAdapter,
)

OutcomeSpec = ChannelSendResult | Callable[[AlertMessage], ChannelSendResult]


class MockNotificationAdapter(NotificationChannelAdapter):
    """Thread-safe in-memory notification adapter for unit and integration testing."""

    def __init__(
        self,
        *,
        channel_name: str = "mock",
        outcomes: Sequence[OutcomeSpec] = (),
        default_duration_ms: int = 1,
        worst_case_duration_sec: float | None = None,
    ) -> None:
        self._channel_name = channel_name.strip().lower()
        self._outcomes: deque[OutcomeSpec] = deque(outcomes)
        self._default_duration_ms = default_duration_ms
        self._worst_case_duration_sec = (
            worst_case_duration_sec
            if worst_case_duration_sec is not None
            else (default_duration_ms / 1000.0)
        )
        self._sent_messages: list[AlertMessage] = []
        self._call_count = 0
        self._lock = threading.Lock()

    @property
    def channel_name(self) -> str:
        return self._channel_name

    @property
    def worst_case_duration_sec(self) -> float:
        return self._worst_case_duration_sec

    @property
    def sent_messages(self) -> list[AlertMessage]:
        with self._lock:
            return list(self._sent_messages)

    @property
    def call_count(self) -> int:
        with self._lock:
            return self._call_count

    def enqueue_outcome(self, outcome: OutcomeSpec) -> None:
        """Append a scripted outcome or callback to be consumed on subsequent `send` calls."""
        with self._lock:
            self._outcomes.append(outcome)

    def reset(self) -> None:
        """Clear recorded messages, call counter, and remaining scripted outcomes."""
        with self._lock:
            self._sent_messages.clear()
            self._outcomes.clear()
            self._call_count = 0

    def send(self, message: AlertMessage) -> ChannelSendResult:
        with self._lock:
            self._call_count += 1
            seq = self._call_count
            self._sent_messages.append(message)
            next_spec: OutcomeSpec | None = (
                self._outcomes.popleft() if self._outcomes else None
            )

        if next_spec is not None:
            if callable(next_spec):
                return next_spec(message)
            return next_spec

        return ChannelSendResult(
            result=AlertDeliveryResult.SUCCESS,
            http_status=200,
            external_message_id=f"mock-{self._channel_name}-{message.outbox_id}-{seq}",
            duration_ms=self._default_duration_ms,
        )

"""Background queue sender, provider-specific adapters, and rate limiting for T08 Heartbeat.

Implements Blueprint Section 8.2, 8.3, and User Requirements:
- Dedicated background worker thread so business workers are NEVER blocked
- Bounded queue with configurable overflow policies (DROP_OLDEST, DROP_NEWEST)
- Explicit provider-specific behavior (Healthchecks.io vs. Better Stack)
- Empty-body requests for Healthchecks.io to avoid log storage data leakage
- Strict rate limiting: Healthchecks.io enforces max 5 requests / 60 seconds (>= 12s interval)
- Exponential backoff with rate-limit compliance
- Sanitized logging and safe shutdown draining
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
import logging
import queue
import threading
import time
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from war_alarm.config import Settings
from war_alarm.domain.enums import HeartbeatOverflowPolicy, HeartbeatProvider
from war_alarm.monitoring.security import (
    HeartbeatErrorCode,
    HeartbeatStatusPayload,
    build_safe_transport,
    validate_heartbeat_url,
)
from war_alarm.notifier.base import sanitize_error_message

logger = logging.getLogger(__name__)


class HeartbeatSignalType(StrEnum):
    """Heartbeat signal event types."""

    START = "start"
    SUCCESS = "success"
    DEGRADED = "degraded"
    FAILURE = "failure"


@dataclass(frozen=True)
class HeartbeatEvent:
    """Immutable heartbeat queue event."""

    signal_type: HeartbeatSignalType
    status: str = "healthy"
    error_code: HeartbeatErrorCode | None = None
    enqueued_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class DeadlineTimeoutMapping(dict):
    """Dynamic mapping that calculates the remaining wall-clock deadline for each phase."""

    def __init__(self, deadline: float, min_remaining: float = 0.05) -> None:
        self._deadline = deadline
        self._min_remaining = min_remaining
        super().__init__()

    def _rem(self) -> float:
        rem = self._deadline - time.monotonic()
        return max(self._min_remaining, rem)

    def __getitem__(self, key: str) -> float:
        return self._rem()

    def get(self, key: str, default: Any = None) -> float:
        return self._rem()


class WallClockDeadlineTimeout(httpx.Timeout):
    """Dynamic httpx.Timeout ensuring DNS/connect, write, and read header phases
    share a single unified wall-clock deadline, preventing sequential timeout accumulation.
    """

    def __init__(
        self,
        deadline: float,
        *,
        default_timeout: float | None = None,
        min_remaining: float = 0.05,
    ) -> None:
        self._deadline = deadline
        self._min_remaining = min_remaining
        super().__init__(default_timeout)

    def _remaining(self) -> float:
        rem = self._deadline - time.monotonic()
        if rem <= 0.0:
            return self._min_remaining
        return rem

    @property
    def connect(self) -> float:
        return self._remaining()

    @connect.setter
    def connect(self, val: Any) -> None:
        pass

    @property
    def read(self) -> float:
        return self._remaining()

    @read.setter
    def read(self, val: Any) -> None:
        pass

    @property
    def write(self) -> float:
        return self._remaining()

    @write.setter
    def write(self, val: Any) -> None:
        pass

    @property
    def pool(self) -> float:
        return self._remaining()

    @pool.setter
    def pool(self, val: Any) -> None:
        pass

    def as_dict(self) -> dict[str, float | None]:
        return DeadlineTimeoutMapping(self._deadline, self._min_remaining)


class HeartbeatRateLimiter:
    """Sliding-window rate limiter ensuring provider quotas are not breached.

    Specifically, Healthchecks.io restricts traffic to at most 5 requests per minute
    (averaging 1 request every 12 seconds). Exceeding this returns HTTP 429.

    Guarantees:
    - Atomic reservation: `acquire_slot()` reserves a slot immediately prior to starting
      the HTTP request attempt, preventing check-then-act races.
    - Comprehensive request tracking: All attempts (200, 429, 5xx, timeouts, connection errors)
      are recorded in the quota.
    - Cooperative wait: Sleeps or waits on stop_event/deadline without busy-spinning.
    """

    def __init__(
        self,
        *,
        max_requests_per_window: int = 5,
        window_seconds: float = 60.0,
        min_interval_seconds: float = 12.0,
    ) -> None:
        self.max_requests_per_window = max_requests_per_window
        self.window_seconds = window_seconds
        self.min_interval_seconds = min_interval_seconds
        self._timestamps: deque[float] = deque()
        self._lock = threading.Lock()

    @property
    def request_count(self) -> int:
        with self._lock:
            return len(self._timestamps)

    @property
    def timestamps(self) -> list[float]:
        with self._lock:
            return list(self._timestamps)

    def can_send(self, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else now
        with self._lock:
            self._purge_expired(ts)
            if len(self._timestamps) >= self.max_requests_per_window:
                return False
            if self._timestamps and (ts - self._timestamps[-1]) < self.min_interval_seconds:
                return False
            return True

    def wait_time_needed(self, now: float | None = None) -> float:
        ts = time.monotonic() if now is None else now
        with self._lock:
            self._purge_expired(ts)
            return self._calculate_wait_time(ts)

    def _calculate_wait_time(self, ts: float) -> float:
        wait = 0.0
        if len(self._timestamps) >= self.max_requests_per_window:
            oldest = self._timestamps[0]
            wait = max(wait, (oldest + self.window_seconds) - ts)
        if self._timestamps:
            last = self._timestamps[-1]
            wait = max(wait, (last + self.min_interval_seconds) - ts)
        return max(0.0, wait)

    def record_send(self, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        with self._lock:
            self._purge_expired(ts)
            self._timestamps.append(ts)

    def try_acquire(self, now: float | None = None) -> bool:
        """Atomically reserve a slot if currently available without waiting."""
        ts = time.monotonic() if now is None else now
        with self._lock:
            self._purge_expired(ts)
            if len(self._timestamps) >= self.max_requests_per_window:
                return False
            if self._timestamps and (ts - self._timestamps[-1]) < self.min_interval_seconds:
                return False
            self._timestamps.append(ts)
            return True

    def acquire_slot(
        self,
        *,
        deadline: float | None = None,
        stop_event: threading.Event | None = None,
    ) -> bool:
        """Atomically wait (if necessary) and reserve a request slot immediately before starting an HTTP request.

        Guarantees that every attempted request (whether it later succeeds, gets 429/5xx,
        or throws a connect/read exception) is atomically counted against provider quotas.
        Uses time.monotonic() so time advances naturally across waits, preventing infinite loops.
        """
        while True:
            if stop_event is not None and stop_event.is_set():
                return False

            now = time.monotonic()
            with self._lock:
                self._purge_expired(now)
                wait_sec = self._calculate_wait_time(now)
                if wait_sec <= 0.0:
                    self._timestamps.append(now)
                    return True

            if stop_event is not None and stop_event.is_set():
                return False
            if deadline is not None:
                remaining = deadline - now
                if wait_sec > (remaining - 0.05):
                    return False
                wait_sec = min(wait_sec, remaining)

            if stop_event is not None:
                if stop_event.wait(timeout=wait_sec):
                    return False
            else:
                time.sleep(wait_sec)

    def _purge_expired(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._timestamps and self._timestamps[0] <= cutoff:
            self._timestamps.popleft()


class HeartbeatAdapter(ABC):
    """Abstract contract for provider-specific heartbeat delivery."""

    @abstractmethod
    def send_signal(
        self,
        signal_type: HeartbeatSignalType,
        *,
        status: str = "healthy",
        error_code: HeartbeatErrorCode | None = None,
        timeout: float | None = None,
        deadline: float | None = None,
        stop_event: threading.Event | None = None,
    ) -> bool:
        """Send a heartbeat signal to the external monitoring provider."""

    @abstractmethod
    def close(self) -> None:
        """Close connection pools."""


class HealthchecksIoAdapter(HeartbeatAdapter):
    """Adapter for Healthchecks.io.

    Specifications:
    - Base ping (success): POST/GET to URL
    - Start signal: POST/GET to URL/start
    - Fail signal: POST/GET to URL/fail
    - Degraded policy: Healthchecks.io provides only binary endpoints (/start, /, /fail).
      DEGRADED is mapped to /fail (with error code logged) so that operational degradations
      (stalled worker, retry backlog, SLA breach) trigger operator alerts and are NOT masked as healthy.
    - Body: Healthchecks.io stores up to 10KB of POST body in check logs.
      To prevent credential and content leakage, ALL requests are sent with EMPTY BODY.
    - Rate Limit: At most 5 requests per minute (enforced via HeartbeatRateLimiter).
    """

    def __init__(
        self,
        url: str,
        *,
        client: httpx.Client,
        rate_limiter: HeartbeatRateLimiter | None = None,
    ) -> None:
        self._url = url.rstrip("/")
        self._client = client
        self._rate_limiter = rate_limiter or HeartbeatRateLimiter(
            max_requests_per_window=5,
            window_seconds=60.0,
            min_interval_seconds=12.0,
        )

    def send_signal(
        self,
        signal_type: HeartbeatSignalType,
        *,
        status: str = "healthy",
        error_code: HeartbeatErrorCode | None = None,
        timeout: float | None = None,
        deadline: float | None = None,
        stop_event: threading.Event | None = None,
    ) -> bool:
        if stop_event is not None and stop_event.is_set():
            return False
        if deadline is not None and time.monotonic() >= (deadline - 0.05):
            return False

        if signal_type == HeartbeatSignalType.START:
            target_url = f"{self._url}/start"
        elif signal_type in (HeartbeatSignalType.FAILURE, HeartbeatSignalType.DEGRADED):
            target_url = f"{self._url}/fail"
        else:
            target_url = self._url

        # Atomically reserve slot before making HTTP request attempt
        # Every request attempt (200, 429, 5xx, timeout, exception) is counted
        acquired = self._rate_limiter.acquire_slot(
            deadline=deadline,
            stop_event=stop_event,
        )
        if not acquired:
            return False

        if stop_event is not None and stop_event.is_set():
            return False
        if deadline is not None and time.monotonic() >= (deadline - 0.05):
            return False

        if deadline is not None:
            req_timeout = WallClockDeadlineTimeout(deadline, default_timeout=timeout)
        elif timeout is not None:
            req_timeout = httpx.Timeout(timeout)
        else:
            req_timeout = None

        # Stream response headers only, avoiding slow body trickling delays
        with self._client.stream(
            "POST",
            target_url,
            content=b"",
            headers={"User-Agent": "WarAlarm-Heartbeat/0.1.0"},
            timeout=req_timeout,
        ) as resp:
            return 200 <= resp.status_code < 300

    def close(self) -> None:
        self._client.close()


class BetterStackAdapter(HeartbeatAdapter):
    """Adapter for Better Stack (Better Uptime) Heartbeats.

    Specifications:
    - Base ping (success): POST to https://uptime.betterstack.com/api/v1/heartbeat/<token>
    - Fail signal: POST to https://.../heartbeat/<token>/fail
    - Degraded policy: Better Stack Heartbeat provides only binary endpoints (/ and /fail).
      DEGRADED is mapped to /fail so that degradations are NOT falsely masked as healthy.
    - Start signal: NOT SUPPORTED by Better Stack Heartbeat. Ignored as a safe no-op.
    - Body: Empty body.
    """

    def __init__(
        self,
        url: str,
        *,
        client: httpx.Client,
        rate_limiter: HeartbeatRateLimiter | None = None,
    ) -> None:
        self._url = url.rstrip("/")
        self._client = client
        self._rate_limiter = rate_limiter or HeartbeatRateLimiter(
            max_requests_per_window=10,
            window_seconds=60.0,
            min_interval_seconds=6.0,
        )

    def send_signal(
        self,
        signal_type: HeartbeatSignalType,
        *,
        status: str = "healthy",
        error_code: HeartbeatErrorCode | None = None,
        timeout: float | None = None,
        deadline: float | None = None,
        stop_event: threading.Event | None = None,
    ) -> bool:
        if stop_event is not None and stop_event.is_set():
            return False
        if signal_type == HeartbeatSignalType.START:
            # Better Stack does not support /start on heartbeat URLs. Safe no-op.
            logger.debug("Better Stack does not support /start endpoint; skipped.")
            return True

        if deadline is not None and time.monotonic() >= (deadline - 0.05):
            return False

        if signal_type in (HeartbeatSignalType.FAILURE, HeartbeatSignalType.DEGRADED):
            target_url = f"{self._url}/fail"
        else:
            target_url = self._url

        acquired = self._rate_limiter.acquire_slot(
            deadline=deadline,
            stop_event=stop_event,
        )
        if not acquired:
            return False

        if stop_event is not None and stop_event.is_set():
            return False
        if deadline is not None and time.monotonic() >= (deadline - 0.05):
            return False

        if deadline is not None:
            req_timeout = WallClockDeadlineTimeout(deadline, default_timeout=timeout)
        elif timeout is not None:
            req_timeout = httpx.Timeout(timeout)
        else:
            req_timeout = None

        # Stream response headers only, avoiding slow body trickling delays
        with self._client.stream(
            "POST",
            target_url,
            content=b"",
            headers={"User-Agent": "WarAlarm-Heartbeat/0.1.0"},
            timeout=req_timeout,
        ) as resp:
            return 200 <= resp.status_code < 300

    def close(self) -> None:
        self._client.close()


class GenericWebhookAdapter(HeartbeatAdapter):
    """Adapter for custom external monitoring VMs using sanitized JSON telemetry."""

    def __init__(
        self,
        url: str,
        *,
        client: httpx.Client,
        rate_limiter: HeartbeatRateLimiter | None = None,
    ) -> None:
        self._url = url
        self._client = client
        self._rate_limiter = rate_limiter or HeartbeatRateLimiter(
            max_requests_per_window=20,
            window_seconds=60.0,
            min_interval_seconds=2.0,
        )

    def send_signal(
        self,
        signal_type: HeartbeatSignalType,
        *,
        status: str = "healthy",
        error_code: HeartbeatErrorCode | None = None,
        timeout: float | None = None,
        deadline: float | None = None,
        stop_event: threading.Event | None = None,
    ) -> bool:
        if stop_event is not None and stop_event.is_set():
            return False
        if deadline is not None and time.monotonic() >= (deadline - 0.05):
            return False

        acquired = self._rate_limiter.acquire_slot(
            deadline=deadline,
            stop_event=stop_event,
        )
        if not acquired:
            return False

        if stop_event is not None and stop_event.is_set():
            return False
        if deadline is not None and time.monotonic() >= (deadline - 0.05):
            return False

        if deadline is not None:
            req_timeout = WallClockDeadlineTimeout(deadline, default_timeout=timeout)
        elif timeout is not None:
            req_timeout = httpx.Timeout(timeout)
        else:
            req_timeout = None

        # Preserves three-tier status: "healthy", "degraded", "unhealthy"
        payload_status = status
        if signal_type == HeartbeatSignalType.FAILURE:
            payload_status = "unhealthy"
        elif signal_type == HeartbeatSignalType.DEGRADED:
            payload_status = "degraded"
        elif signal_type == HeartbeatSignalType.SUCCESS and status not in ("degraded", "unhealthy"):
            payload_status = "healthy"

        payload = HeartbeatStatusPayload(
            status=payload_status,
            error_code=error_code,
        )

        # Stream response headers only, avoiding slow body trickling delays
        with self._client.stream(
            "POST",
            self._url,
            json=payload.model_dump(mode="json"),
            headers={"User-Agent": "WarAlarm-Heartbeat/0.1.0"},
            timeout=req_timeout,
        ) as resp:
            return 200 <= resp.status_code < 300

    def close(self) -> None:
        self._client.close()


class NullHeartbeatAdapter(HeartbeatAdapter):
    """Safe no-op adapter when heartbeat is disabled."""

    def send_signal(
        self,
        signal_type: HeartbeatSignalType,
        *,
        status: str = "healthy",
        error_code: HeartbeatErrorCode | None = None,
        timeout: float | None = None,
        deadline: float | None = None,
        stop_event: threading.Event | None = None,
    ) -> bool:
        return True

    def close(self) -> None:
        pass


def build_heartbeat_adapter(
    settings: Settings,
    *,
    transport: httpx.BaseTransport | None = None,
) -> HeartbeatAdapter:
    """Factory creating an authenticated, SSRF-safe HeartbeatAdapter matching configuration."""
    if not settings.heartbeat_enabled or settings.heartbeat_provider == HeartbeatProvider.DISABLED:
        return NullHeartbeatAdapter()

    if not settings.heartbeat_url:
        return NullHeartbeatAdapter()

    if transport is not None and settings.environment != "testing":
        from war_alarm.monitoring.security import SSRFSecurityError
        raise SSRFSecurityError(
            "Custom transport injection is strictly prohibited outside testing environment"
        )

    url_str = settings.heartbeat_url.get_secret_value()
    http_transport = transport or build_safe_transport(
        allow_insecure_http=settings.heartbeat_allow_insecure_http
    )

    client = httpx.Client(
        transport=http_transport,
        timeout=httpx.Timeout(settings.heartbeat_timeout_sec),
        follow_redirects=False,  # Strictly disable redirects for SSRF defense
    )

    if settings.heartbeat_provider == HeartbeatProvider.HEALTHCHECKS_IO:
        min_gap = (
            0.0
            if (settings.environment == "testing" and settings.heartbeat_allow_insecure_http)
            else max(12.0, float(settings.heartbeat_interval_sec))
        )
        limiter = HeartbeatRateLimiter(
            max_requests_per_window=5,
            window_seconds=60.0,
            min_interval_seconds=min_gap,
        )
        return HealthchecksIoAdapter(url_str, client=client, rate_limiter=limiter)

    if settings.heartbeat_provider == HeartbeatProvider.BETTER_STACK:
        limiter = HeartbeatRateLimiter(
            max_requests_per_window=10,
            window_seconds=60.0,
            min_interval_seconds=10.0,
        )
        return BetterStackAdapter(url_str, client=client, rate_limiter=limiter)

    if settings.heartbeat_provider == HeartbeatProvider.GENERIC_WEBHOOK:
        limiter = HeartbeatRateLimiter(
            max_requests_per_window=20,
            window_seconds=60.0,
            min_interval_seconds=5.0,
        )
        return GenericWebhookAdapter(url_str, client=client, rate_limiter=limiter)

    return NullHeartbeatAdapter()


class BackgroundHeartbeatPinger:
    """Isolated background thread queue worker for sending heartbeat signals.

    Guarantees:
    1. Single-thread ownership: The worker thread is the SOLE consumer, sender, and closer of the adapter.
    2. Business workers call `enqueue()` and return immediately (< 0.1ms).
    3. Rejects new enqueues once stop has been initiated.
    4. Strict drain deadline: Remaining items are drained up to `drain_timeout_sec`.
       If deadline expires, remaining queue items are explicitly dropped and counted.
    5. Safe shutdown: Adapter is closed only after the worker thread completes active transmissions.
    """

    def __init__(
        self,
        adapter: HeartbeatAdapter,
        *,
        max_queue_size: int = 50,
        overflow_policy: HeartbeatOverflowPolicy = HeartbeatOverflowPolicy.DROP_OLDEST,
        max_retries: int = 2,
        retry_backoff_sec: float = 12.0,
        drain_timeout_sec: float = 2.0,
    ) -> None:
        self._adapter = adapter
        self._queue: queue.Queue[HeartbeatEvent] = queue.Queue(maxsize=max_queue_size)
        self._overflow_policy = overflow_policy
        self._max_retries = max_retries
        self._retry_backoff_sec = retry_backoff_sec
        self._drain_timeout_sec = drain_timeout_sec

        self._stop_requested = threading.Event()
        self._is_stopped = False
        self._drain_deadline: float | None = None

        self._overflow_dropped_count = 0
        self._sent_count = 0
        self._failed_count = 0
        self._lock = threading.Lock()

        self._worker_thread = threading.Thread(
            target=self._run_loop,
            name="war_alarm_heartbeat_worker",
            daemon=True,
        )
        self._worker_thread.start()

    @property
    def is_stopped(self) -> bool:
        with self._lock:
            return self._is_stopped

    @property
    def overflow_dropped_count(self) -> int:
        with self._lock:
            return self._overflow_dropped_count

    @property
    def sent_count(self) -> int:
        with self._lock:
            return self._sent_count

    @property
    def failed_count(self) -> int:
        with self._lock:
            return self._failed_count

    @property
    def queue_size(self) -> int:
        return self._queue.qsize()

    def enqueue(
        self,
        signal_type: HeartbeatSignalType,
        *,
        status: str = "healthy",
        error_code: HeartbeatErrorCode | None = None,
    ) -> bool:
        """Enqueue a heartbeat signal non-blockingly. Returns True if accepted, False if dropped or stopped."""
        event = HeartbeatEvent(signal_type=signal_type, status=status, error_code=error_code)
        with self._lock:
            if self._is_stopped or self._stop_requested.is_set():
                logger.warning("Heartbeat pinger is stopped; rejecting new signal %s", signal_type.value)
                return False

            try:
                self._queue.put_nowait(event)
                return True
            except queue.Full:
                self._overflow_dropped_count += 1
                if self._overflow_policy == HeartbeatOverflowPolicy.DROP_OLDEST:
                    try:
                        self._queue.get_nowait()
                        self._queue.task_done()
                    except queue.Empty:
                        pass
                    try:
                        self._queue.put_nowait(event)
                        return True
                    except queue.Full:
                        return False
                else:
                    # DROP_NEWEST
                    logger.warning("Heartbeat queue full; dropped newest signal %s", signal_type.value)
                    return False

    def _run_loop(self) -> None:
        """Sole consumer loop owned completely by the worker thread."""
        while True:
            # 1. Normal operation (before stop requested)
            if not self._stop_requested.is_set():
                try:
                    event = self._queue.get(timeout=0.1)
                except queue.Empty:
                    continue

                self._process_event_with_retry(event)
                self._queue.task_done()
                continue

            # 2. Stop has been requested: Drain phase within deadline
            assert self._drain_deadline is not None
            now = time.monotonic()
            if now >= (self._drain_deadline - 0.05):
                self._drop_all_remaining()
                break

            try:
                event = self._queue.get_nowait()
            except queue.Empty:
                break

            remaining_time = self._drain_deadline - time.monotonic()
            if remaining_time <= 0.05:
                with self._lock:
                    self._overflow_dropped_count += 1
                self._queue.task_done()
                self._drop_all_remaining()
                break

            self._process_event_with_retry(event, deadline=self._drain_deadline)
            self._queue.task_done()

        # 3. All sends completed; safely close adapter in this single thread
        try:
            self._adapter.close()
        except Exception as exc:
            clean_err = sanitize_error_message(
                exc.__class__.__name__,
                extra_secrets=[getattr(self._adapter, "_url", "")],
            )
            logger.error("Error closing heartbeat adapter: %s", clean_err)

    def _drop_all_remaining(self) -> None:
        """Purge any remaining events from queue when drain deadline has passed."""
        with self._lock:
            self._drop_all_remaining_locked()

    def _drop_all_remaining_locked(self) -> None:
        dropped = 0
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
                dropped += 1
                self._queue.task_done()
            except queue.Empty:
                break
        if dropped > 0:
            self._overflow_dropped_count += dropped
            logger.warning("Drain timeout reached; dropped %d remaining heartbeat items", dropped)

    def _process_event_with_retry(
        self,
        event: HeartbeatEvent,
        *,
        deadline: float | None = None,
    ) -> None:
        attempts = 0
        while attempts <= self._max_retries:
            attempts += 1
            if deadline is not None and time.monotonic() >= (deadline - 0.05):
                with self._lock:
                    self._overflow_dropped_count += 1
                return

            try:
                success = self._adapter.send_signal(
                    event.signal_type,
                    status=event.status,
                    error_code=event.error_code,
                    deadline=deadline,
                    stop_event=self._stop_requested,
                )
                if success:
                    with self._lock:
                        self._sent_count += 1
                    return
                else:
                    if attempts <= self._max_retries:
                        sleep_time = self._retry_backoff_sec
                        if deadline is not None:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0.05:
                                with self._lock:
                                    self._overflow_dropped_count += 1
                                return
                            sleep_time = min(sleep_time, remaining)
                        if self._stop_requested.wait(timeout=sleep_time):
                            with self._lock:
                                self._overflow_dropped_count += 1
                            return
            except Exception as exc:
                clean_err = sanitize_error_message(
                    exc.__class__.__name__,
                    extra_secrets=[getattr(self._adapter, "_url", "")],
                )
                logger.warning(
                    "Heartbeat dispatch attempt %d/%d failed: %s",
                    attempts,
                    self._max_retries + 1,
                    clean_err,
                )
                if attempts <= self._max_retries:
                    sleep_time = self._retry_backoff_sec
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0.05:
                            with self._lock:
                                self._overflow_dropped_count += 1
                            return
                        sleep_time = min(sleep_time, remaining)
                    if self._stop_requested.wait(timeout=sleep_time):
                        with self._lock:
                            self._overflow_dropped_count += 1
                        return

        with self._lock:
            self._failed_count += 1
            self._overflow_dropped_count += 1

    def stop(self, drain_timeout_sec: float | None = None) -> bool:
        """Stop background worker cleanly within deadline. Thread-safe and idempotent."""
        timeout = drain_timeout_sec if drain_timeout_sec is not None else self._drain_timeout_sec
        with self._lock:
            if self._is_stopped and not self._worker_thread.is_alive():
                self._drop_all_remaining_locked()
                return True
            self._is_stopped = True
            if self._drain_deadline is None:
                self._drain_deadline = time.monotonic() + timeout
            self._stop_requested.set()

        remaining = max(0.01, self._drain_deadline - time.monotonic())
        if self._worker_thread.is_alive():
            self._worker_thread.join(timeout=remaining)

        with self._lock:
            self._drop_all_remaining_locked()
            if self._worker_thread.is_alive():
                logger.critical("BackgroundHeartbeatPinger worker thread did not terminate within drain deadline!")
                return False
            return True

"""Exponential backoff, Full Jitter, and failure classification policies (T03).

Implements Blueprint Section 4.1, 4.2, and 4.3:
- Exponential backoff cap: min(max_delay, base_delay * 2^(attempt-1))
- Full Jitter: random(0, delay_cap)
- HTTP 429 Retry-After precedence with validity bounds
- Permanent / access error suppression (HTTP 401/403)
- Transient error retry (5xx, timeouts, network)
- Parsing error checkpoint preservation
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
import random

from pydantic import BaseModel, ConfigDict, Field

from war_alarm.domain.enums import CollectionFailureType, SourceHealthStatus
from war_alarm.domain.keys import ensure_utc, utc_now

# Default retry parameters matching Section 4.2
DEFAULT_BASE_DELAY_SEC = 5.0
DEFAULT_MAX_DELAY_SEC = 900.0  # 15 minutes
MAX_ALLOWED_RETRY_AFTER_SEC = 900  # Cap extreme 429 Retry-After to 15m
AUTH_ERROR_RECOVERY_INTERVAL_SEC = 1800.0  # 30m suppression for 401/403


class RetryDecision(BaseModel):
    """Structured decision returned after classifying a collection failure."""

    model_config = ConfigDict(frozen=True)

    is_retryable: bool
    delay_seconds: float = Field(ge=0.0)
    next_retry_at: datetime
    health_status: SourceHealthStatus
    should_suppress_rapid: bool = False
    reason: str


def calculate_backoff_delay(
    attempt: int,
    base_delay: float = DEFAULT_BASE_DELAY_SEC,
    max_delay: float = DEFAULT_MAX_DELAY_SEC,
    *,
    rng: Callable[[float, float], float] | None = None,
) -> float:
    """Calculate exponential backoff with Full Jitter.

    delay_cap = min(max_delay, base_delay * 2^(attempt - 1))
    actual_delay = random(0, delay_cap)
    """
    if attempt <= 0:
        attempt = 1
    delay_cap = min(max_delay, base_delay * (2 ** (attempt - 1)))
    random_fn = rng or random.uniform
    return max(0.0, random_fn(0.0, delay_cap))


def classify_retry_decision(
    failure_type: CollectionFailureType,
    *,
    consecutive_failures: int,
    retry_after_seconds: int | None = None,
    base_delay: float = DEFAULT_BASE_DELAY_SEC,
    max_delay: float = DEFAULT_MAX_DELAY_SEC,
    now: datetime | None = None,
    rng: Callable[[float, float], float] | None = None,
) -> RetryDecision:
    """Classify failure and compute next retry time and health status."""
    current_time = ensure_utc(now, field_name="now") if now else utc_now()
    assert current_time is not None
    attempt = max(1, consecutive_failures + 1)

    # 1. HTTP 429 Too Many Requests: honor Retry-After within bounds
    if failure_type == CollectionFailureType.HTTP_429:
        if retry_after_seconds is not None and retry_after_seconds > 0:
            delay = float(min(retry_after_seconds, MAX_ALLOWED_RETRY_AFTER_SEC))
            reason = f"HTTP 429 with Retry-After: {retry_after_seconds}s (capped to {delay}s)"
        else:
            delay = calculate_backoff_delay(attempt, base_delay, max_delay, rng=rng)
            reason = f"HTTP 429 without valid Retry-After, backoff delay: {delay:.1f}s"

        return RetryDecision(
            is_retryable=True,
            delay_seconds=delay,
            next_retry_at=current_time + timedelta(seconds=delay),
            health_status=SourceHealthStatus.DEGRADED,
            should_suppress_rapid=True,
            reason=reason,
        )

    # 2. HTTP 401 / 403 Access Denied: suppress rapid retries, long recovery check
    if failure_type == CollectionFailureType.HTTP_401_403:
        delay = AUTH_ERROR_RECOVERY_INTERVAL_SEC
        return RetryDecision(
            is_retryable=False,
            delay_seconds=delay,
            next_retry_at=current_time + timedelta(seconds=delay),
            health_status=SourceHealthStatus.DEGRADED,
            should_suppress_rapid=True,
            reason=f"Access denied ({failure_type.value}), suppressing rapid calls for {delay:.0f}s",
        )

    # 3. HTTP 404 Not Found: URL change or broken endpoint
    if failure_type == CollectionFailureType.HTTP_404:
        delay = calculate_backoff_delay(attempt, base_delay, max_delay, rng=rng)
        return RetryDecision(
            is_retryable=True,
            delay_seconds=delay,
            next_retry_at=current_time + timedelta(seconds=delay),
            health_status=SourceHealthStatus.DEGRADED,
            should_suppress_rapid=True,
            reason=f"HTTP 404 Not Found, backoff delay: {delay:.1f}s",
        )

    # 4. Parsing Error: do not advance checkpoint, back off to avoid hammering
    if failure_type == CollectionFailureType.PARSE_ERROR:
        delay = calculate_backoff_delay(attempt, base_delay, max_delay, rng=rng)
        return RetryDecision(
            is_retryable=True,
            delay_seconds=delay,
            next_retry_at=current_time + timedelta(seconds=delay),
            health_status=SourceHealthStatus.DEGRADED,
            should_suppress_rapid=False,
            reason=f"Parse error, checkpoint frozen, backoff delay: {delay:.1f}s",
        )

    # 5. Transient Network / Server Errors: HTTP 5xx, Timeout, Network Error
    delay = calculate_backoff_delay(attempt, base_delay, max_delay, rng=rng)
    return RetryDecision(
        is_retryable=True,
        delay_seconds=delay,
        next_retry_at=current_time + timedelta(seconds=delay),
        health_status=SourceHealthStatus.DEGRADED,
        should_suppress_rapid=False,
        reason=f"Transient error ({failure_type.value}), Full Jitter backoff delay: {delay:.1f}s",
    )

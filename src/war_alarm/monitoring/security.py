"""Security guardrails, SSRF defense, DNS pinning, and Zero-PII DTOs for T08 Heartbeat & Monitoring.

Implements Blueprint Section 8.2 and User Security Requirements:
- Strictly enforces HTTPS-only schemes in production (insecure HTTP restricted to testing mode)
- Rejects userinfo, fragments, non-standard ports, and control characters in URLs
- Validates allowed hostnames and path formats per provider (Healthchecks.io vs. Better Stack)
- Connection-level DNS resolution validation and IP pinning (SSRFSafeSyncBackend)
- Blocks loopback (127.0.0.0/8), private RFC 1918, link-local (169.254.0.0/16 cloud metadata),
  multicast, and reserved IP ranges; rejects mixed public/private DNS responses
- Zero-PII DTO with `extra="forbid"` and fixed Enum error codes
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
import ipaddress
import logging
import re
import socket
import threading
import time
from typing import Any, Literal
from urllib.parse import urlsplit

import httpcore
import httpx
from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)


class HeartbeatErrorCode(str, Enum):
    """Abstract, non-sensitive system error codes for failure telemetry."""

    DB_UNAVAILABLE = "DB_UNAVAILABLE"
    STALE_LOCK_LIMIT = "STALE_LOCK_LIMIT"
    SLA_BREACH = "SLA_BREACH"
    DEAD_LETTER_LIMIT = "DEAD_LETTER_LIMIT"
    WORKER_STALLED = "WORKER_STALLED"
    NETWORK_ISOLATION = "NETWORK_ISOLATION"
    BACKUP_STALE = "BACKUP_STALE"
    BACKUP_FAILED = "BACKUP_FAILED"
    UNKNOWN_FAULT = "UNKNOWN_FAULT"


class HeartbeatStatusPayload(BaseModel):
    """Strictly constrained status payload for webhook monitoring.

    Zero-PII Guarantee:
    - Extra fields strictly forbidden (`extra="forbid"`)
    - Only contains enum status, abstract error code, and UTC timestamp
    - No raw exception strings, news text, URLs, candidate payloads, or credentials
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["healthy", "degraded", "unhealthy"]
    error_code: HeartbeatErrorCode | None = None
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class SSRFSecurityError(ValueError):
    """Raised when a destination URL or IP address violates SSRF security boundaries."""


# Allowed hostname whitelists per provider
HEALTHCHECKS_ALLOWED_HOSTS: frozenset[str] = frozenset(
    {"hc-ping.com", "hchk.io"}
)
BETTERSTACK_ALLOWED_HOSTS: frozenset[str] = frozenset(
    {"uptime.betterstack.com", "incidents.betterstack.com"}
)

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_HEALTHCHECKS_PATH_RE = re.compile(r"^/[0-9a-zA-Z_-]+/?$")
_BETTERSTACK_PATH_RE = re.compile(r"^/api/v1/heartbeat/[0-9a-zA-Z_-]+/?$")


def is_ip_forbidden(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if the IP address belongs to a private, loopback, link-local, or reserved network."""
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True

    # Carrier-grade NAT (100.64.0.0/10)
    if isinstance(ip, ipaddress.IPv4Address):
        cgnat = ipaddress.IPv4Network("100.64.0.0/10")
        if ip in cgnat:
            return True
        # Current network ("this host on this network": 0.0.0.0/8)
        this_net = ipaddress.IPv4Network("0.0.0.0/8")
        if ip in this_net:
            return True

    return False


def _try_parse_ip(host_str: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse an IP literal safely without masking policy exceptions."""
    try:
        return ipaddress.ip_address(host_str)
    except ValueError:
        return None


def validate_heartbeat_url(
    url: str,
    *,
    allowed_hosts: frozenset[str] | None = None,
    allow_insecure_http: bool = False,
    provider: str | None = None,
) -> tuple[str, str, int]:
    """Validate a heartbeat URL format, scheme, port, userinfo, and hostname against SSRF constraints.

    Returns:
        tuple of (scheme, host, port)
    """
    if not url or not isinstance(url, str):
        raise SSRFSecurityError("Heartbeat URL must be a non-empty string")

    stripped = url.strip()
    if _CONTROL_CHARS_RE.search(stripped):
        raise SSRFSecurityError("Heartbeat URL contains illegal control characters")

    parsed = urlsplit(stripped)
    scheme = parsed.scheme.lower()
    host = parsed.hostname
    port = parsed.port

    if not scheme or not host:
        raise SSRFSecurityError("Heartbeat URL missing scheme or hostname")

    # Reject user credentials (user:password@)
    if parsed.username is not None or parsed.password is not None:
        raise SSRFSecurityError("Heartbeat URL containing user credentials (user:password@) is strictly forbidden")

    # Reject URL fragments
    if parsed.fragment:
        raise SSRFSecurityError("Heartbeat URL containing fragments (#) is strictly forbidden")

    # Scheme and Port validation
    if scheme == "http":
        if not allow_insecure_http:
            raise SSRFSecurityError(
                f"Insecure HTTP scheme is strictly forbidden for heartbeat URLs in this environment: {scheme}://{host}"
            )
        default_port = 80
        if port is not None and port != 80:
            raise SSRFSecurityError(f"Non-standard HTTP port {port} is forbidden for heartbeat URLs; must use port 80")
    elif scheme == "https":
        default_port = 443
        if port is not None and port != 443:
            raise SSRFSecurityError(f"Non-standard HTTPS port {port} is forbidden for heartbeat URLs; must use standard port 443")
    else:
        raise SSRFSecurityError(f"Unsupported heartbeat scheme {scheme!r}; only 'https' is allowed")

    resolved_port = port if port is not None else default_port
    normalized_host = host.lower()

    # Reject direct IP addresses unless explicitly in testing mode with allow_insecure_http
    ip_obj = _try_parse_ip(normalized_host)
    if ip_obj is not None:
        if not allow_insecure_http:
            raise SSRFSecurityError(
                f"Direct IP address destination is strictly forbidden for heartbeat URLs ({normalized_host}); must use an approved FQDN"
            )
        if is_ip_forbidden(ip_obj):
            raise SSRFSecurityError(f"Heartbeat IP destination {normalized_host} is in a forbidden range")

    # Verify against provider hostname whitelist if specified
    if allowed_hosts is not None:
        if normalized_host not in allowed_hosts:
            raise SSRFSecurityError(
                f"Host {normalized_host!r} is not in the allowed hostname whitelist: {sorted(allowed_hosts)}"
            )

    # Provider-specific path and query constraints
    if provider == "healthchecks_io" or (allowed_hosts == HEALTHCHECKS_ALLOWED_HOSTS):
        if parsed.query:
            raise SSRFSecurityError("Healthchecks.io heartbeat URL must not contain query parameters")
        path = parsed.path.rstrip("/")
        if not _HEALTHCHECKS_PATH_RE.match(path):
            raise SSRFSecurityError("Invalid Healthchecks.io path format; expected '/<uuid>'")
    elif provider == "better_stack" or (allowed_hosts == BETTERSTACK_ALLOWED_HOSTS):
        if parsed.query:
            raise SSRFSecurityError("Better Stack heartbeat URL must not contain query parameters")
        path = parsed.path.rstrip("/")
        if not _BETTERSTACK_PATH_RE.match(path):
            raise SSRFSecurityError("Invalid Better Stack path format; expected '/api/v1/heartbeat/<token>'")

    return scheme, normalized_host, resolved_port


class DNSCircuitBreaker:
    """Circuit breaker for DNS resolution to prevent unbounded resource consumption and thread accumulation.

    States:
      - CLOSED: Normal operation. All DNS requests proceed.
      - OPEN: Tripped after consecutive DNS timeouts or pool saturation. Fast-fails requests without spawning threads.
      - HALF_OPEN: Cooldown elapsed. Allows exactly one trial probe request to test if DNS resolution has recovered.

    Transitions:
      - CLOSED -> OPEN: Triggered when consecutive failures/timeouts reach `consecutive_failure_threshold`
        or when the resolver thread pool is saturated and times out.
      - OPEN -> HALF_OPEN: Triggered when cooldown time (`cooldown_seconds`) has passed since tripping.
      - HALF_OPEN -> CLOSED: Triggered if probe request resolves successfully.
      - HALF_OPEN -> OPEN: Triggered if probe request fails or times out.
    """

    def __init__(
        self,
        *,
        consecutive_failure_threshold: int = 3,
        cooldown_seconds: float = 5.0,
    ) -> None:
        self.consecutive_failure_threshold = max(1, consecutive_failure_threshold)
        self.cooldown_seconds = max(0.01, cooldown_seconds)
        self._lock = threading.Lock()
        self._state: Literal["CLOSED", "OPEN", "HALF_OPEN"] = "CLOSED"
        self._consecutive_failures: int = 0
        self._opened_at: float | None = None
        self._probe_in_progress: bool = False

    @property
    def state(self) -> Literal["CLOSED", "OPEN", "HALF_OPEN"]:
        with self._lock:
            if self._state == "OPEN" and self._opened_at is not None:
                if (time.monotonic() - self._opened_at) >= self.cooldown_seconds:
                    return "HALF_OPEN"
            return self._state

    def check_can_attempt(self) -> None:
        """Check if DNS resolution can proceed. Raises httpcore.ConnectError if circuit is OPEN."""
        with self._lock:
            now = time.monotonic()
            if self._state == "OPEN":
                if self._opened_at is not None and (now - self._opened_at) >= self.cooldown_seconds:
                    self._state = "HALF_OPEN"
                    self._probe_in_progress = True
                    logger.info("DNS circuit breaker entered HALF_OPEN state; permitting single probe resolution")
                    return
                remaining = self.cooldown_seconds - (now - self._opened_at) if self._opened_at is not None else 0.0
                raise httpcore.ConnectError(
                    f"DNS resolution rejected: circuit breaker is OPEN (cooldown remaining: {max(0.0, remaining):.1f}s)"
                )
            elif self._state == "HALF_OPEN":
                if self._probe_in_progress:
                    raise httpcore.ConnectError(
                        "DNS resolution rejected: circuit breaker is HALF_OPEN (probe trial currently in progress)"
                    )
                self._probe_in_progress = True

    def record_success(self) -> None:
        """Record a successful DNS resolution, resetting the circuit breaker to CLOSED."""
        with self._lock:
            if self._state in ("OPEN", "HALF_OPEN"):
                logger.info("DNS circuit breaker recovered to CLOSED state after successful resolution")
            self._state = "CLOSED"
            self._consecutive_failures = 0
            self._opened_at = None
            self._probe_in_progress = False

    def record_failure(self) -> None:
        """Record a DNS resolution failure (e.g. timeout or pool saturation)."""
        with self._lock:
            self._consecutive_failures += 1
            if self._state == "HALF_OPEN" or self._consecutive_failures >= self.consecutive_failure_threshold:
                self._state = "OPEN"
                self._opened_at = time.monotonic()
                self._probe_in_progress = False
                logger.warning(
                    "DNS circuit breaker tripped to OPEN (consecutive_failures=%d, threshold=%d, cooldown=%.1fs)",
                    self._consecutive_failures,
                    self.consecutive_failure_threshold,
                    self.cooldown_seconds,
                )

    def reset(self) -> None:
        """Explicitly reset circuit breaker to initial CLOSED state."""
        with self._lock:
            self._state = "CLOSED"
            self._consecutive_failures = 0
            self._opened_at = None
            self._probe_in_progress = False


class DNSResolverResourcePool:
    """Resource pool that bounds concurrent DNS resolver worker threads and manages circuit breaking.

    Guarantees:
    - Bounded concurrency: At most `max_resolver_threads` (default 2) worker threads can execute
      blocking `socket.getaddrinfo()` concurrently across all backends sharing this pool.
    - Zero-leak slot lifecycle: Every acquired semaphore slot is guaranteed to be released exactly once:
      - Early abort before thread creation: `release_unstarted_slot()`
      - Thread start failure: `register_and_start_worker()` catches the exception, unregisters the thread,
        releases the slot, and re-raises cleanly.
      - Normal or timed-out thread termination: `release_worker()` in the worker thread's `finally` block.
    - Process-wide Circuit Breaker: Shared across all backends using this pool to fast-fail repeated DNS stalls.
    """

    def __init__(
        self,
        *,
        max_resolver_threads: int = 2,
        circuit_breaker: DNSCircuitBreaker | None = None,
    ) -> None:
        self.max_resolver_threads = max(1, max_resolver_threads)
        self._semaphore = threading.Semaphore(self.max_resolver_threads)
        self._active_threads: set[threading.Thread] = set()
        self._lock = threading.Lock()
        self.circuit_breaker = circuit_breaker or DNSCircuitBreaker(
            consecutive_failure_threshold=3,
            cooldown_seconds=5.0,
        )

    @property
    def active_resolver_count(self) -> int:
        """Return the number of resolver worker threads currently alive."""
        with self._lock:
            self._active_threads = {t for t in self._active_threads if t.is_alive()}
            return len(self._active_threads)

    def acquire_slot(self, timeout: float) -> bool:
        """Attempt to acquire a resolver thread slot within timeout."""
        return self._semaphore.acquire(timeout=timeout)

    def release_unstarted_slot(self) -> None:
        """Release a slot when an attempt is aborted before a thread is spawned."""
        self._semaphore.release()

    def register_and_start_worker(
        self,
        worker_target: Any,
        thread_name: str = "war_alarm_dns_resolver",
    ) -> threading.Thread:
        """Create, register, and start a daemon resolver thread.

        If thread.start() fails with any exception (e.g. system thread limit reached),
        unregisters the thread, releases the acquired semaphore slot exactly once,
        and re-raises the exception.
        """
        t = threading.Thread(target=worker_target, name=thread_name, daemon=True)
        with self._lock:
            self._active_threads.add(t)

        try:
            t.start()
        except BaseException:
            with self._lock:
                self._active_threads.discard(t)
            self._semaphore.release()
            raise
        return t

    def release_worker(self, thread_ref: threading.Thread) -> None:
        """Called by a running worker thread in its finally block to release its slot."""
        with self._lock:
            self._active_threads.discard(thread_ref)
        self._semaphore.release()

    def reset(self) -> None:
        """Reset circuit breaker and pool state (primarily for test cleanup)."""
        self.circuit_breaker.reset()


_DEFAULT_PROCESS_RESOLVER_POOL: DNSResolverResourcePool | None = None
_PROCESS_POOL_LOCK = threading.Lock()


def get_default_process_resolver_pool() -> DNSResolverResourcePool:
    """Return the singleton process-shared DNS resolver resource pool."""
    global _DEFAULT_PROCESS_RESOLVER_POOL
    if _DEFAULT_PROCESS_RESOLVER_POOL is None:
        with _PROCESS_POOL_LOCK:
            if _DEFAULT_PROCESS_RESOLVER_POOL is None:
                _DEFAULT_PROCESS_RESOLVER_POOL = DNSResolverResourcePool(max_resolver_threads=2)
    return _DEFAULT_PROCESS_RESOLVER_POOL


def reset_default_process_resolver_pool() -> None:
    """Reset the process-shared DNS resolver resource pool (useful for test isolation)."""
    global _DEFAULT_PROCESS_RESOLVER_POOL
    with _PROCESS_POOL_LOCK:
        _DEFAULT_PROCESS_RESOLVER_POOL = None


class SSRFSafeSyncBackend(httpcore.SyncBackend):
    """httpcore network backend that intercepts connect_tcp to perform DNS validation and IP pinning.

    Protects against DNS Rebinding (TOCTOU) attacks:
    1. Resolves all IP addresses for the target host via socket.getaddrinfo bounded by timeout and
       a process-wide strictly capped resolver thread pool (max_resolver_threads) to prevent thread exhaustion.
    2. Protects against hung OS resolvers via DNSCircuitBreaker: consecutive timeouts trip the breaker
       to OPEN, rejecting subsequent requests immediately without spawning threads.
    3. Verifies that NO resolved IP belongs to loopback, private, link-local (169.254.169.254), or reserved ranges.
       If a mixed response (public + private IP) is received, the ENTIRE connection is rejected immediately.
    4. Isolates query contexts so that late completions from timed-out queries are discarded and never reused
       or cached, ensuring SSRF validation is never bypassed.
    5. Pins the connection to the verified IP address so the underlying socket connects directly to it.
    6. Dynamically re-computes remaining timeout budget for TCP connection so DNS latency does not grant
       an unexpired stale budget.
    """

    def __init__(
        self,
        *,
        allow_insecure_http: bool = False,
        resolver_pool: DNSResolverResourcePool | None = None,
        max_resolver_threads: int | None = None,
        circuit_breaker: DNSCircuitBreaker | None = None,
    ) -> None:
        super().__init__()
        self._allow_insecure_http = allow_insecure_http
        if resolver_pool is not None:
            self._pool = resolver_pool
        elif max_resolver_threads is not None or circuit_breaker is not None:
            self._pool = DNSResolverResourcePool(
                max_resolver_threads=max_resolver_threads if max_resolver_threads is not None else 2,
                circuit_breaker=circuit_breaker,
            )
        else:
            self._pool = get_default_process_resolver_pool()

    @property
    def max_resolver_threads(self) -> int:
        return self._pool.max_resolver_threads

    @property
    def circuit_breaker(self) -> DNSCircuitBreaker:
        return self._pool.circuit_breaker

    @property
    def active_resolver_count(self) -> int:
        """Return the number of resolver worker threads currently executing getaddrinfo."""
        return self._pool.active_resolver_count

    def _resolve_addrinfo_with_timeout(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
    ) -> list[tuple[Any, ...]]:
        """Resolve DNS via socket.getaddrinfo bounded by timeout using a bounded worker pool.

        Note on System Resolver Limitation & Thread Management:
        The POSIX getaddrinfo() C system resolver cannot be forcibly cancelled from Python.
        Therefore, if the system resolver hangs beyond timeout:
        - The caller receives ConnectTimeout cooperatively and does not block indefinitely.
        - The hanging worker thread remains strictly confined within the bounded semaphore
          (capped at max_resolver_threads across all sharing backends) until the OS resolver returns.
        - No unbounded thread accumulation occurs even under repeated requests across multiple backends.
        - Late results from timed-out queries are discarded immediately and never reused or cached.
        - Consecutive timeouts trip the process-wide DNS circuit breaker to fast-fail subsequent queries.
        - If thread.start() fails, active thread registration and semaphore slot are safely rolled back.
        - pinger.stop() tracks only pinger._worker_thread and does NOT inspect or track background
          resolver threads.
        """
        if _try_parse_ip(host) is not None:
            return socket.getaddrinfo(host, port, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM)

        # 1. Circuit breaker guard: fast-fail if circuit is OPEN
        self.circuit_breaker.check_can_attempt()

        effective_timeout = timeout if (timeout is not None and timeout > 0.0) else 5.0

        # 2. Acquire a slot with timeout to strictly enforce concurrent thread upper bound
        t_start = time.monotonic()
        acquired = self._pool.acquire_slot(timeout=effective_timeout)
        if not acquired:
            self.circuit_breaker.record_failure()
            raise httpcore.ConnectTimeout(
                f"DNS resolver saturated (active={self.active_resolver_count}/{self.max_resolver_threads}), timed out waiting for resolver slot"
            )

        elapsed = time.monotonic() - t_start
        remaining_timeout = max(0.001, effective_timeout - elapsed)
        if remaining_timeout <= 0.005:
            self._pool.release_unstarted_slot()
            self.circuit_breaker.record_failure()
            raise httpcore.ConnectTimeout(f"DNS resolution timed out waiting for slot for host {host}")

        result_container: list[list[tuple[Any, ...]]] = []
        error_container: list[BaseException] = []
        done_event = threading.Event()
        state_lock = threading.Lock()
        is_timed_out = False

        def _worker() -> None:
            thread_ref = threading.current_thread()
            try:
                res = socket.getaddrinfo(host, port, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM)
                with state_lock:
                    if not is_timed_out:
                        result_container.append(res)
            except BaseException as exc:
                with state_lock:
                    if not is_timed_out:
                        error_container.append(exc)
            finally:
                done_event.set()
                self._pool.release_worker(thread_ref)

        try:
            self._pool.register_and_start_worker(_worker)
        except Exception as exc:
            self.circuit_breaker.record_failure()
            raise httpcore.ConnectError(f"Failed to start DNS resolver thread for {host}: {exc}") from exc

        if not done_event.wait(timeout=remaining_timeout):
            with state_lock:
                is_timed_out = True
            self.circuit_breaker.record_failure()
            raise httpcore.ConnectTimeout(f"DNS resolution timed out for host {host}")

        if error_container:
            self.circuit_breaker.record_failure()
            exc = error_container[0]
            if isinstance(exc, socket.gaierror):
                raise httpcore.ConnectError(f"DNS resolution failed for {host}: {exc}") from exc
            raise exc

        if not result_container or not result_container[0]:
            self.circuit_breaker.record_failure()
            raise httpcore.ConnectError(f"No IP addresses resolved for host {host}")

        self.circuit_breaker.record_success()
        return result_container[0]

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: object = None,
    ) -> httpcore.NetworkStream:
        t_start = time.monotonic()
        infos = self._resolve_addrinfo_with_timeout(host, port, timeout=timeout)

        # Check every resolved address against SSRF boundaries
        valid_ips: list[str] = []
        for family, socktype, proto, canonname, sockaddr in infos:
            ip_str = sockaddr[0]
            try:
                ip = ipaddress.ip_address(ip_str)
            except ValueError:
                raise SSRFSecurityError(f"Invalid resolved IP format: {ip_str!r}")

            if is_ip_forbidden(ip):
                if not (self._allow_insecure_http and ip.is_loopback):
                    logger.warning(
                        "SSRF defense blocked connection attempt to forbidden IP: %s (host=%s)",
                        ip_str,
                        host,
                    )
                    raise SSRFSecurityError(
                        f"SSRF destination blocked: resolved IP {ip_str} for host {host} is in a forbidden range"
                    )

            valid_ips.append(ip_str)

        if not valid_ips:
            raise SSRFSecurityError(f"All resolved IPs for {host} are forbidden")

        # Pin the TCP connection to the first verified IP address
        pinned_ip = valid_ips[0]

        # Dynamically recalculate remaining timeout budget for TCP connection after DNS phase
        tcp_timeout = timeout
        if timeout is not None:
            elapsed = time.monotonic() - t_start
            tcp_timeout = max(0.001, timeout - elapsed)
            if tcp_timeout <= 0.05:
                raise httpcore.ConnectTimeout(f"Connection timed out during DNS phase for host {host}")

        return super().connect_tcp(
            pinned_ip,
            port,
            timeout=tcp_timeout,
            local_address=local_address,
            socket_options=socket_options,  # type: ignore[arg-type]
        )


def build_safe_transport(
    *,
    allow_insecure_http: bool = False,
    resolver_pool: DNSResolverResourcePool | None = None,
    max_resolver_threads: int | None = None,
    circuit_breaker: DNSCircuitBreaker | None = None,
) -> httpx.HTTPTransport:
    """Build an httpx HTTPTransport hardened with SSRF DNS validation and IP pinning."""
    transport = httpx.HTTPTransport()
    transport._pool._network_backend = SSRFSafeSyncBackend(
        allow_insecure_http=allow_insecure_http,
        resolver_pool=resolver_pool,
        max_resolver_threads=max_resolver_threads,
        circuit_breaker=circuit_breaker,
    )
    return transport

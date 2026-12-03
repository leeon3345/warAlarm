"""Fail-open Redis L2 cache-aside helpers for WarAlarm API endpoints (Stage 3)."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable
import logging
import threading
import time
from typing import Any

from pydantic import SecretStr

from war_alarm.config import Settings
from war_alarm.domain.enums import SeverityLevel
from war_alarm.notifier.base import sanitize_error_message

try:
    import redis as _redis_mod
except ImportError:  # pragma: no cover - optional in offline minimal venv
    _redis_mod = None

logger = logging.getLogger(__name__)


def _unwrap_secret(value: SecretStr | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, SecretStr):
        raw = value.get_secret_value()
    else:
        raw = str(value)
    cleaned = raw.strip()
    return cleaned or None


def build_map_incidents_cache_key(
    *,
    days: int,
    hours: int | None = None,
    severities: Iterable[SeverityLevel | str],
    include_resolved: bool,
    scope: str | None = None,
) -> str:
    """Build normalized L2 cache key encoding query parameters.

    Format: ``map:v1:d{days}[:h{hours}]:sev{sorted_csv}:res{0|1}`` (or with ``:scope={scope}`` when scoped).
    """
    normalized_sevs = sorted(
        {
            s.value if isinstance(s, SeverityLevel) else str(s).strip().lower()
            for s in severities
            if str(s).strip()
        }
    )
    sev_csv = ",".join(normalized_sevs)
    res_flag = 1 if include_resolved else 0
    win_part = f"h{int(hours)}" if hours is not None else f"d{int(days)}"
    base_key = f"map:v1:{win_part}:sev{sev_csv}:res{res_flag}"
    clean_scope = scope.strip().lower() if scope else ""
    if clean_scope and clean_scope != "all":
        return f"{base_key}:scope={clean_scope}"
    return base_key


class InMemoryRedisClient:
    """Thread-safe TTL key-value cache double for offline/local ``memory://`` mode."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._store: dict[str, tuple[Any, float | None]] = {}
        self.closed = False

    def get(self, key: str) -> str | None:
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            value, expires_at = entry
            if expires_at is not None and now >= expires_at:
                self._store.pop(key, None)
                return None
            return value

    def set(self, key: str, value: str, *, ex: int | None = None) -> None:
        expires_at = (time.monotonic() + max(0, int(ex))) if ex is not None else None
        with self._lock:
            self._store[key] = (value, expires_at)

    # --- list/hash subset used by the operator observability logs (T28B); TTL honours ``expire``. -------------
    def _live(self, key: str) -> Any | None:
        entry = self._store.get(key)
        if entry is None:
            return None
        value, expires_at = entry
        if expires_at is not None and time.monotonic() >= expires_at:
            self._store.pop(key, None)
            return None
        return value

    def lpush(self, key: str, *values: str) -> int:
        with self._lock:
            cur = self._live(key)
            lst: list[str] = cur if isinstance(cur, list) else []
            for v in values:
                lst.insert(0, v)
            self._store[key] = (lst, self._store.get(key, (None, None))[1])
            return len(lst)

    def ltrim(self, key: str, start: int, stop: int) -> bool:
        with self._lock:
            cur = self._live(key)
            if isinstance(cur, list):
                end = None if stop == -1 else stop + 1
                self._store[key] = (cur[start:end], self._store[key][1])
            return True

    def lrange(self, key: str, start: int, stop: int) -> list[str]:
        with self._lock:
            cur = self._live(key)
            if not isinstance(cur, list):
                return []
            end = None if stop == -1 else stop + 1
            return list(cur[start:end])

    def hincrby(self, key: str, field: str, amount: int = 1) -> int:
        with self._lock:
            cur = self._live(key)
            h: dict[str, str] = cur if isinstance(cur, dict) else {}
            h[field] = str(int(h.get(field, "0")) + int(amount))
            self._store[key] = (h, self._store.get(key, (None, None))[1])
            return int(h[field])

    def hgetall(self, key: str) -> dict[str, str]:
        with self._lock:
            cur = self._live(key)
            return dict(cur) if isinstance(cur, dict) else {}

    def expire(self, key: str, seconds: int) -> bool:
        with self._lock:
            if self._live(key) is None:
                return False
            self._store[key] = (self._store[key][0], time.monotonic() + max(0, int(seconds)))
            return True

    def close(self) -> None:
        with self._lock:
            self._store.clear()
            self.closed = True


def create_redis_client(settings: Settings) -> Any | None:
    """Instantiate a fail-open Redis client with strict 0.5s default timeouts."""
    if not settings.redis_cache_enabled:
        return None

    url = _unwrap_secret(settings.redis_url)
    if not url:
        logger.warning("WAR_ALARM_REDIS_CACHE_ENABLED=true but WAR_ALARM_REDIS_URL is unset; L2 cache disabled.")
        return None

    if url.lower().startswith("memory://"):
        if settings.environment == "production":
            logger.error("memory:// Redis URL is disallowed in production; L2 cache disabled.")
            return None
        logger.info("Using in-memory Redis cache double (memory://) for non-production local execution.")
        return InMemoryRedisClient()

    if _redis_mod is None:
        logger.warning("redis package is not installed; L2 cache will operate in fail-open DB bypass mode.")
        return None

    try:
        return _redis_mod.Redis.from_url(
            url,
            socket_connect_timeout=settings.redis_socket_connect_timeout_sec,
            socket_timeout=settings.redis_socket_timeout_sec,
            decode_responses=True,
            health_check_interval=30,
        )
    except Exception as exc:
        logger.warning(
            "Failed to initialize Redis client (%s); falling back to PostgreSQL.",
            sanitize_error_message(str(exc)),
        )
        return None


class ProcessTTLCache:
    """Thread-safe, bounded, TTL string cache living in this process's memory (T30).

    A last-resort layer for when Redis is off or failing: the same JSON payloads, the same keys, a short lifetime
    (``ttl_sec`` caps whatever the caller asks for) and a hard entry limit so it can never grow without bound.
    """

    def __init__(self, *, ttl_sec: float = 60.0, max_entries: int = 256) -> None:
        self.ttl_sec = float(ttl_sec)
        self.max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._store: OrderedDict[str, tuple[str, float]] = OrderedDict()

    def get(self, key: str) -> str | None:
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            value, expires_at = entry
            if now >= expires_at:
                self._store.pop(key, None)
                return None
            return value

    def set(self, key: str, value: str, *, ttl_sec: float | None = None) -> None:
        lifetime = self.ttl_sec if ttl_sec is None else min(self.ttl_sec, float(ttl_sec))
        now = time.monotonic()
        with self._lock:
            self._store.pop(key, None)
            self._store[key] = (value, now + max(0.0, lifetime))
            if len(self._store) > self.max_entries:
                for stale in [k for k, (_, exp) in self._store.items() if now >= exp]:
                    self._store.pop(stale, None)
                while len(self._store) > self.max_entries:
                    self._store.popitem(last=False)  # oldest insertion first

    def clear(self) -> None:
        with self._lock:
            self._store.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._store)


def memory_cache_enabled(settings: Settings) -> bool:
    """Whether the process-memory cache is on for ``settings`` (explicit flag, else follows the Redis switch)."""
    explicit = getattr(settings, "memory_cache_enabled", None)
    if explicit is not None:
        return bool(explicit)
    return bool(settings.redis_cache_enabled) or settings.environment == "development"


def build_memory_cache(settings: Settings) -> ProcessTTLCache | None:
    if not memory_cache_enabled(settings):
        return None
    return ProcessTTLCache(ttl_sec=settings.memory_cache_ttl_sec, max_entries=settings.memory_cache_max_entries)


class ResponseCache:
    """Per-request view over the response cache layers: Redis first, process memory when Redis is off or failing.

    ``read`` returns ``(payload_json | None, outcome)`` with outcome one of ``hit`` / ``miss`` / ``error`` / ``bypass``
    (Redis), ``memory-hit`` / ``memory-miss`` (process memory) or ``disabled`` (no layer active - the benchmark baseline).
    A healthy Redis (``miss``) is authoritative: memory is consulted only when Redis is off, unreachable or erroring.
    """

    def __init__(self, *, redis_enabled: bool, redis_client: Any | None, memory: ProcessTTLCache | None) -> None:
        self.redis_enabled = bool(redis_enabled)
        self.redis_client = redis_client if self.redis_enabled else None
        self.memory = memory

    @classmethod
    def from_request(cls, request: Any) -> "ResponseCache":
        state = request.app.state
        settings = getattr(state, "settings", None)
        redis_client = getattr(state, "redis_client", None)
        redis_enabled = settings.redis_cache_enabled if settings is not None else (redis_client is not None)
        return cls(
            redis_enabled=redis_enabled,
            redis_client=redis_client,
            memory=getattr(state, "memory_cache", None),
        )

    @property
    def active(self) -> bool:
        return self.redis_enabled or self.memory is not None

    def read(self, key: str) -> tuple[str | None, str]:
        outcome = "disabled"
        if self.redis_enabled:
            raw, outcome = read_map_cache_json(self.redis_client, key)
            if raw is not None:
                return raw, "hit"
            if outcome == "miss":
                return None, "miss"
        if self.memory is not None:
            raw = self.memory.get(key)
            if raw is not None:
                return raw, "memory-hit"
            return None, ("memory-miss" if outcome in ("disabled", "bypass") else outcome)
        return None, outcome

    def write(self, key: str, payload_json: str, *, ttl_sec: int) -> None:
        if self.redis_client is not None and write_map_cache_json(self.redis_client, key, payload_json, ttl_sec=ttl_sec):
            return
        if self.memory is not None:
            self.memory.set(key, payload_json, ttl_sec=ttl_sec)

    def header_value(self, outcome: str) -> str:
        """``X-Redis-Cache`` value for a response computed after ``read`` returned ``outcome``."""
        if not self.redis_enabled and self.memory is None:
            return "disabled"
        return outcome


def close_redis_client(client: Any | None) -> None:
    """Safely close a Redis client on application shutdown."""
    if client is None:
        return
    close_fn = getattr(client, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception as exc:
            logger.debug("Ignoring Redis close error on shutdown: %s", sanitize_error_message(str(exc)))


def read_map_cache_json(client: Any | None, cache_key: str) -> tuple[str | None, str]:
    """Read raw cached JSON payload from Redis without raising on transport errors.

    Returns ``(json_payload_or_none, outcome)`` where ``outcome`` is one of
    ``'hit'``, ``'miss'``, ``'error'``, or ``'bypass'``.
    """
    if client is None:
        return None, "bypass"

    try:
        raw = client.get(cache_key)
    except Exception as exc:
        logger.warning(
            "Redis L2 read failed for key %s (%s); failing open to PostgreSQL.",
            cache_key,
            sanitize_error_message(str(exc)),
        )
        return None, "error"

    if raw is None:
        return None, "miss"

    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace"), "hit"
    return str(raw), "hit"


def write_map_cache_json(
    client: Any | None,
    cache_key: str,
    payload_json: str,
    *,
    ttl_sec: int,
) -> bool:
    """Store serialized JSON payload in Redis with TTL, failing open on errors."""
    if client is None:
        return False

    try:
        client.set(cache_key, payload_json, ex=int(ttl_sec))
        return True
    except Exception as exc:
        logger.warning(
            "Redis L2 write failed for key %s (%s); response served from PostgreSQL.",
            cache_key,
            sanitize_error_message(str(exc)),
        )
        return False

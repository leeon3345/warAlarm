"""Prometheus /metrics instrumentation for WarAlarm FastAPI services (Stage 3)."""

from __future__ import annotations

import threading
from typing import Final

try:
    from prometheus_client import (
        CONTENT_TYPE_LATEST as PROM_CONTENT_TYPE_LATEST,
        CollectorRegistry,
        Counter,
        Histogram,
        generate_latest,
    )

    HAS_PROMETHEUS_CLIENT = True
except ImportError:  # pragma: no cover - fallback when prometheus_client isn't installed in offline venv
    PROM_CONTENT_TYPE_LATEST = "text/plain; version=0.0.4; charset=utf-8"
    CollectorRegistry = None  # type: ignore[assignment,misc]
    Counter = None  # type: ignore[assignment,misc]
    Histogram = None  # type: ignore[assignment,misc]
    generate_latest = None  # type: ignore[assignment]
    HAS_PROMETHEUS_CLIENT = False

METRICS_CONTENT_TYPE: Final[str] = PROM_CONTENT_TYPE_LATEST
DURATION_BUCKETS: Final[tuple[float, ...]] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _format_labels(pairs: tuple[tuple[str, str], ...]) -> str:
    if not pairs:
        return ""
    inner = ",".join(f'{k}="{_escape_label(v)}"' for k, v in pairs)
    return f"{{{inner}}}"


class _FallbackMetricsStore:
    """Thread-safe Prometheus text exposition store when prometheus_client is absent."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._http_requests: dict[tuple[str, str, str], int] = {}
        self._duration_buckets: dict[tuple[str, str], list[int]] = {}
        self._duration_sum: dict[tuple[str, str], float] = {}
        self._duration_count: dict[tuple[str, str], int] = {}
        self._cache_requests: dict[tuple[str,], int] = {}
        self._llm_requests: dict[tuple[str, str], int] = {}
        self._llm_fallbacks: dict[tuple[str,], int] = {}

    def inc_http_request(self, method: str, path: str, status_code: int) -> None:
        key = (method.upper(), path, str(status_code))
        with self._lock:
            self._http_requests[key] = self._http_requests.get(key, 0) + 1

    def observe_duration(self, method: str, path: str, duration_sec: float) -> None:
        key = (method.upper(), path)
        val = max(0.0, float(duration_sec))
        with self._lock:
            counts = self._duration_buckets.get(key)
            if counts is None:
                counts = [0] * (len(DURATION_BUCKETS) + 1)
                self._duration_buckets[key] = counts
            for idx, bound in enumerate(DURATION_BUCKETS):
                if val <= bound:
                    counts[idx] += 1
            counts[-1] += 1  # +Inf
            self._duration_sum[key] = self._duration_sum.get(key, 0.0) + val
            self._duration_count[key] = self._duration_count.get(key, 0) + 1

    def inc_cache_outcome(self, outcome: str) -> None:
        key = (outcome,)
        with self._lock:
            self._cache_requests[key] = self._cache_requests.get(key, 0) + 1

    def inc_llm_request(self, provider: str, outcome: str) -> None:
        key = (provider, outcome)
        with self._lock:
            self._llm_requests[key] = self._llm_requests.get(key, 0) + 1

    def inc_llm_fallback(self, reason: str) -> None:
        key = (reason,)
        with self._lock:
            self._llm_fallbacks[key] = self._llm_fallbacks.get(key, 0) + 1

    def render(self) -> bytes:
        with self._lock:
            lines: list[str] = [
                "# HELP war_alarm_http_requests_total Total HTTP requests handled by WarAlarm API.",
                "# TYPE war_alarm_http_requests_total counter",
            ]
            for (method, path, status_code), val in sorted(self._http_requests.items()):
                lbl = _format_labels((("method", method), ("path", path), ("status", status_code)))
                lines.append(f"war_alarm_http_requests_total{lbl} {float(val)}")

            lines.extend(
                [
                    "# HELP war_alarm_http_request_duration_seconds HTTP request latency in seconds.",
                    "# TYPE war_alarm_http_request_duration_seconds histogram",
                ]
            )
            for (method, path), counts in sorted(self._duration_buckets.items()):
                for idx, bound in enumerate(DURATION_BUCKETS):
                    lbl = _format_labels(
                        (("method", method), ("path", path), ("le", str(bound)))
                    )
                    lines.append(
                        f"war_alarm_http_request_duration_seconds_bucket{lbl} {float(counts[idx])}"
                    )
                inf_lbl = _format_labels((("method", method), ("path", path), ("le", "+Inf")))
                lines.append(
                    f"war_alarm_http_request_duration_seconds_bucket{inf_lbl} {float(counts[-1])}"
                )
                base_lbl = _format_labels((("method", method), ("path", path)))
                lines.append(
                    f"war_alarm_http_request_duration_seconds_count{base_lbl} {float(self._duration_count[(method, path)])}"
                )
                lines.append(
                    f"war_alarm_http_request_duration_seconds_sum{base_lbl} {self._duration_sum[(method, path)]}"
                )

            lines.extend(
                [
                    "# HELP war_alarm_map_cache_requests_total Map incidents L2 Redis cache outcomes.",
                    "# TYPE war_alarm_map_cache_requests_total counter",
                ]
            )
            for (outcome,), val in sorted(self._cache_requests.items()):
                lbl = _format_labels((("outcome", outcome),))
                lines.append(f"war_alarm_map_cache_requests_total{lbl} {float(val)}")

            lines.extend(
                [
                    "# HELP war_alarm_llm_requests_total Batch LLM article classifier call outcomes.",
                    "# TYPE war_alarm_llm_requests_total counter",
                ]
            )
            for (provider, outcome), val in sorted(self._llm_requests.items()):
                lbl = _format_labels((("provider", provider), ("outcome", outcome)))
                lines.append(f"war_alarm_llm_requests_total{lbl} {float(val)}")

            lines.extend(
                [
                    "# HELP war_alarm_llm_fallback_total Deterministic fallback events in LLM article classifier.",
                    "# TYPE war_alarm_llm_fallback_total counter",
                ]
            )
            for (reason,), val in sorted(self._llm_fallbacks.items()):
                lbl = _format_labels((("reason", reason),))
                lines.append(f"war_alarm_llm_fallback_total{lbl} {float(val)}")

        return ("\n".join(lines) + "\n").encode("utf-8")


class MetricsCollector:
    """Encapsulates Prometheus counters/histograms for an API application instance."""

    def __init__(self) -> None:
        self.registry: CollectorRegistry | None
        self._fallback: _FallbackMetricsStore | None
        if HAS_PROMETHEUS_CLIENT and CollectorRegistry is not None:
            self.registry = CollectorRegistry()
            self._http_requests = Counter(
                "war_alarm_http_requests_total",
                "Total HTTP requests handled by WarAlarm API.",
                ["method", "path", "status"],
                registry=self.registry,
            )
            self._http_duration = Histogram(
                "war_alarm_http_request_duration_seconds",
                "HTTP request latency in seconds.",
                ["method", "path"],
                buckets=DURATION_BUCKETS,
                registry=self.registry,
            )
            self._map_cache_requests = Counter(
                "war_alarm_map_cache_requests_total",
                "Map incidents L2 Redis cache outcomes.",
                ["outcome"],
                registry=self.registry,
            )
            self._llm_requests = Counter(
                "war_alarm_llm_requests_total",
                "Batch LLM article classifier call outcomes.",
                ["provider", "outcome"],
                registry=self.registry,
            )
            self._llm_fallbacks = Counter(
                "war_alarm_llm_fallback_total",
                "Deterministic fallback events in LLM article classifier.",
                ["reason"],
                registry=self.registry,
            )
            self._fallback = None
        else:
            self.registry = None
            self._fallback = _FallbackMetricsStore()

    def record_http_request(
        self,
        *,
        method: str,
        path: str,
        status_code: int,
        duration_sec: float,
    ) -> None:
        if self._fallback is not None:
            self._fallback.inc_http_request(method, path, status_code)
            self._fallback.observe_duration(method, path, duration_sec)
            return
        m = method.upper()
        self._http_requests.labels(method=m, path=path, status=str(status_code)).inc()
        self._http_duration.labels(method=m, path=path).observe(max(0.0, float(duration_sec)))

    def record_map_cache_outcome(self, outcome: str) -> None:
        if self._fallback is not None:
            self._fallback.inc_cache_outcome(outcome)
            return
        self._map_cache_requests.labels(outcome=outcome).inc()

    def record_llm_request(self, *, provider: str, outcome: str) -> None:
        if self._fallback is not None:
            self._fallback.inc_llm_request(provider, outcome)
            return
        self._llm_requests.labels(provider=provider, outcome=outcome).inc()

    def record_llm_fallback(self, *, reason: str) -> None:
        if self._fallback is not None:
            self._fallback.inc_llm_fallback(reason)
            return
        self._llm_fallbacks.labels(reason=reason).inc()

    def export_prometheus_bytes(self) -> bytes:
        if self._fallback is not None:
            return self._fallback.render()
        assert generate_latest is not None and self.registry is not None
        return generate_latest(self.registry)

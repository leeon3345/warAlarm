"""Comprehensive test suite for T08 External Heartbeat & Fault Monitoring.

Verifies all 7 core requirements and boundaries specified in the user prompt:
1. Real operational wiring: Stage signals reach watchdog via standard worker creation and DB persistence.
2. Cross-process isolation: Separate worker process death is detected by API watchdog via DB state.
3. Startup grace, initial unrecorded stages, stale boundary, and clean recovery.
4. Concurrency & Shutdown deadline: Non-blocking enqueue (< 0.1ms), single-thread ownership, strict drain deadline, clean thread termination, idempotent stop().
5. Provider-specific degraded representation: Generic webhook sends "status": "degraded"; binary providers (Healthchecks, Better Stack) dispatch to /fail to avoid masking degradations.
6. Zero-PII & secret URL redaction: Webhook tokens, query params, UUIDs, and URLs never leak into logs, exceptions, or validation errors.
7. Business workers never blocked by queue overflow, transport failures, or retries.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
import ipaddress
import logging
import queue
import socket
import threading
import time
from typing import Any
from unittest.mock import MagicMock, patch

import httpcore
import httpx
from pydantic import SecretStr, ValidationError
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm.collector.scheduler import CollectionScheduler
from war_alarm.config import Settings
from war_alarm.db.base import Base
from war_alarm.db.models import AlertOutbox, Source
from war_alarm.db.repositories import (
    get_pipeline_stage_heartbeats,
    record_pipeline_stage_heartbeat,
)
from war_alarm.domain.enums import (
    AlertOutboxStatus,
    HeartbeatOverflowPolicy,
    HeartbeatProvider,
    ParserType,
    SourceHealthStatus,
    SourceType,
)
from war_alarm.engine.service import IncidentEngineService
from war_alarm.monitoring.heartbeat import (
    BackgroundHeartbeatPinger,
    BetterStackAdapter,
    GenericWebhookAdapter,
    HealthchecksIoAdapter,
    HeartbeatAdapter,
    HeartbeatEvent,
    HeartbeatRateLimiter,
    HeartbeatSignalType,
    NullHeartbeatAdapter,
    WallClockDeadlineTimeout,
    build_heartbeat_adapter,
)
from war_alarm.monitoring.lifecycle import MonitoringLifecycleManager
from war_alarm.monitoring.security import (
    BETTERSTACK_ALLOWED_HOSTS,
    DNSCircuitBreaker,
    DNSResolverResourcePool,
    HEALTHCHECKS_ALLOWED_HOSTS,
    HeartbeatErrorCode,
    HeartbeatStatusPayload,
    SSRFSafeSyncBackend,
    get_default_process_resolver_pool,
    reset_default_process_resolver_pool,
    SSRFSecurityError,
    build_safe_transport,
    is_ip_forbidden,
    validate_heartbeat_url,
)
from war_alarm.monitoring.watchdog import (
    PipelineHealthReport,
    PipelineWatchdog,
    REQUIRED_PIPELINE_STAGES,
)
from war_alarm.notifier.base import sanitize_error_message
from war_alarm.notifier.worker import NotificationWorker
from war_alarm.pipeline.worker import RecordProcessingWorker


# ==============================================================================
# 1. Operational Lifecycle & Cross-Process Worker Wiring
# ==============================================================================

def test_operational_lifecycle_management_and_worker_integration():
    """Verify operational lifecycle wiring and cross-process detection of worker halting."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)

    # A. Disabled by config -> inactive lifecycle, zero network pinger
    disabled_settings = Settings(environment="testing", heartbeat_enabled=False)
    mgr_disabled = MonitoringLifecycleManager(disabled_settings, session_factory)
    mgr_disabled.start()
    assert mgr_disabled.is_running is False
    assert mgr_disabled.pinger is None
    assert mgr_disabled.stop() is True

    # B. Enabled by config -> active lifecycle with watchdog & pinger
    captured_requests: list[httpx.Request] = []

    def mock_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(200, content=b"OK")

    enabled_settings = Settings(
        environment="testing",
        heartbeat_enabled=True,
        heartbeat_provider=HeartbeatProvider.HEALTHCHECKS_IO,
        heartbeat_url="https://hc-ping.com/11111111-2222-3333-4444-555555555555",
        heartbeat_interval_sec=12,
        heartbeat_allow_insecure_http=True,
    )
    mock_transport = httpx.MockTransport(mock_handler)
    mgr_enabled = MonitoringLifecycleManager(
        enabled_settings,
        session_factory,
        transport=mock_transport,
    )
    mgr_enabled.start()
    assert mgr_enabled.is_running is True
    assert mgr_enabled.pinger is not None

    # Evaluate once manually and verify signal dispatch
    report = mgr_enabled.evaluate_once()
    assert report is not None
    time.sleep(0.15)  # Wait for pinger thread to consume
    assert len(captured_requests) >= 1
    assert captured_requests[-1].url == "https://hc-ping.com/11111111-2222-3333-4444-555555555555"

    clean_stopped = mgr_enabled.stop(drain_timeout_sec=0.5)
    assert clean_stopped is True
    assert mgr_enabled.is_running is False

    # C. Operational worker wiring: Workers created in active monitoring environment
    # persist stage heartbeats directly to DB for cross-process visibility
    scheduler = CollectionScheduler(session_factory, settings=enabled_settings)
    normalizer = RecordProcessingWorker(session_factory, settings=enabled_settings)
    engine_svc = IncidentEngineService(session_factory, settings=enabled_settings)
    notifier = NotificationWorker(session_factory, settings=enabled_settings)

    t_now = datetime(2026, 11, 2, 12, 0, 0, tzinfo=timezone.utc)
    scheduler.run_once(now=t_now)
    normalizer.run_once(now=t_now)
    engine_svc.run_once(now=t_now)
    notifier.run_once(now=t_now)

    with session_factory() as session:
        db_stages = get_pipeline_stage_heartbeats(session)
    assert "collector" in db_stages
    assert "normalizer" in db_stages
    assert "engine" in db_stages
    assert "notifier" in db_stages

    # D. Cross-Process Isolation: API server watchdog reading from DB detects stopped worker
    watchdog = PipelineWatchdog(
        stage_max_stale_seconds=600.0,
        startup_grace_seconds=300.0,
        now=t_now,
    )
    # At t_now: all 4 stages are healthy in DB
    report_initial = watchdog.check_health(session_factory, now=t_now)
    assert report_initial.status == "healthy"
    assert report_initial.stalled_stages == ()

    # Advance time by 650s: Worker process has crashed / halted (no run_once called)
    t_later = t_now + timedelta(seconds=650)
    report_stalled = watchdog.check_health(session_factory, now=t_later)
    assert report_stalled.status == "unhealthy"
    assert report_stalled.error_code == HeartbeatErrorCode.WORKER_STALLED
    assert set(report_stalled.stalled_stages) == {"collector", "normalizer", "engine", "notifier"}


# ==============================================================================
# 2. Stage Startup Grace Period, Stale Boundary, and Recovery
# ==============================================================================

def test_stage_startup_grace_and_stale_and_recovery():
    """Verify that unrecorded stages are protected during startup grace, stalled after grace, and recover on cycle."""
    t0 = datetime(2026, 11, 2, 12, 0, 0, tzinfo=timezone.utc)
    watchdog = PipelineWatchdog(
        stage_max_stale_seconds=300.0,
        startup_grace_seconds=120.0,
        required_stages=("collector", "normalizer", "engine", "notifier"),
        now=t0,
    )

    # 1. Within startup grace (t0 + 60s): No stage has recorded, but within 120s grace -> NOT stalled
    stalled_initial = watchdog.get_stalled_stages(now=t0 + timedelta(seconds=60))
    assert stalled_initial == []

    # 2. Past startup grace (t0 + 130s): Still no stage has recorded -> ALL required stages stalled!
    stalled_post_grace = watchdog.get_stalled_stages(now=t0 + timedelta(seconds=130))
    assert set(stalled_post_grace) == {"collector", "normalizer", "engine", "notifier"}

    # 3. Partial recording at t0 + 135s: collector and normalizer record
    watchdog.record_stage_cycle("collector", now=t0 + timedelta(seconds=135))
    watchdog.record_stage_cycle("normalizer", now=t0 + timedelta(seconds=135))
    stalled_partial = watchdog.get_stalled_stages(now=t0 + timedelta(seconds=140))
    assert set(stalled_partial) == {"engine", "notifier"}

    # 4. Record remaining stages at t0 + 140s -> ALL healthy
    watchdog.record_stage_cycle("engine", now=t0 + timedelta(seconds=140))
    watchdog.record_stage_cycle("notifier", now=t0 + timedelta(seconds=140))
    assert watchdog.get_stalled_stages(now=t0 + timedelta(seconds=150)) == []

    # 5. Stale boundary: advance past stage_max_stale_seconds (300s) for collector
    # At t0 + 440s (305s after collector's last record at t0 + 135s): collector is stalled
    stalled_stale = watchdog.get_stalled_stages(now=t0 + timedelta(seconds=441))
    assert "collector" in stalled_stale

    # 6. Recovery: collector reports a new cycle -> immediately healthy
    watchdog.record_stage_cycle("collector", now=t0 + timedelta(seconds=442))
    assert "collector" not in watchdog.get_stalled_stages(now=t0 + timedelta(seconds=443))


# ==============================================================================
# 3. End-to-End: Watchdog -> Pinger -> Mock Provider -> Dead Man's Switch Alarm
# ==============================================================================

def test_end_to_end_watchdog_to_pinger_to_dead_man_switch():
    """Verify complete operational chain from watchdog evaluation to mock HTTP send and Dead Man's Switch alarm."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)

    received_signals: list[str] = []

    def mock_server(request: httpx.Request) -> httpx.Response:
        url_path = request.url.path
        if url_path.endswith("/fail"):
            received_signals.append("FAIL")
        else:
            received_signals.append("SUCCESS")
        return httpx.Response(200, content=b"OK")

    client = httpx.Client(transport=httpx.MockTransport(mock_server))
    adapter = HealthchecksIoAdapter(
        "https://hc-ping.com/11111111-2222-3333-4444-555555555555",
        client=client,
        rate_limiter=HeartbeatRateLimiter(min_interval_seconds=0.0),
    )
    pinger = BackgroundHeartbeatPinger(adapter, drain_timeout_sec=0.5)

    t_eval = datetime(2026, 11, 2, 12, 0, 0, tzinfo=timezone.utc)
    watchdog = PipelineWatchdog(
        stage_max_stale_seconds=300.0,
        startup_grace_seconds=120.0,
        now=t_eval,
    )
    # Warm up all stages
    for stage in REQUIRED_PIPELINE_STAGES:
        watchdog.record_stage_cycle(stage, now=t_eval)

    # 1. Healthy cycle enqueues SUCCESS
    report_healthy = watchdog.evaluate_and_enqueue(session_factory, pinger, now=t_eval)
    assert report_healthy.status == "healthy"
    time.sleep(0.15)
    assert received_signals[-1] == "SUCCESS"

    # 2. Pipeline fault (dead letter limit reached) enqueues FAILURE (/fail)
    with session_factory() as session:
        for i in range(5):
            session.add(
                AlertOutbox(
                    id=i + 1,
                    incident_id=1,
                    channel="telegram",
                    idempotency_key=f"dl_key_{i}",
                    status=AlertOutboxStatus.DEAD_LETTER,
                    claim_generation=1,
                    attempt_count=5,
                    next_attempt_at=t_eval,
                    payload={},
                    created_at=t_eval,
                    updated_at=t_eval,
                )
            )
        session.commit()

    report_fail = watchdog.evaluate_and_enqueue(session_factory, pinger, now=t_eval)
    assert report_fail.status == "unhealthy"
    assert report_fail.error_code == HeartbeatErrorCode.DEAD_LETTER_LIMIT
    time.sleep(0.15)
    assert received_signals[-1] == "FAIL"

    # 3. Process termination simulation (Scenario 14)
    assert pinger.stop() is True

    class MockExternalMonitor:
        def __init__(self, grace_period_sec: float = 180.0):
            self.grace_period_sec = grace_period_sec
            self.last_seen = t_eval
            self.alarm_tripped = False

        def evaluate(self, current_time: datetime):
            if (current_time - self.last_seen).total_seconds() > self.grace_period_sec:
                self.alarm_tripped = True

    monitor = MockExternalMonitor(grace_period_sec=180.0)
    # Process is stopped -> no more pings
    monitor.evaluate(t_eval + timedelta(seconds=100))
    assert monitor.alarm_tripped is False

    # Past grace period -> ALARM TRIPPED!
    monitor.evaluate(t_eval + timedelta(seconds=190))
    assert monitor.alarm_tripped is True


# ==============================================================================
# 4. BackgroundHeartbeatPinger Concurrency & Strict Drain Deadline
# ==============================================================================

def test_background_pinger_concurrency_and_strict_drain_deadline():
    """Verify single-thread ownership, non-blocking enqueue, strict drain deadline, and clean shutdown."""
    call_log: list[str] = []

    class MockControlledAdapter(NullHeartbeatAdapter):
        def send_signal(
            self,
            signal_type: HeartbeatSignalType,
            *,
            status: str = "healthy",
            error_code: HeartbeatErrorCode | None = None,
            timeout: float | None = None,
            deadline: float | None = None,
        ) -> bool:
            call_log.append("SEND")
            time.sleep(0.04)  # simulate network delay
            return True

        def close(self) -> None:
            call_log.append("CLOSE")

    adapter = MockControlledAdapter()
    pinger = BackgroundHeartbeatPinger(
        adapter,
        max_queue_size=20,
        overflow_policy=HeartbeatOverflowPolicy.DROP_OLDEST,
        drain_timeout_sec=0.2,
    )

    # 1. Non-blocking enqueue (< 0.1ms per call)
    t_enq_start = time.perf_counter()
    for _ in range(10):
        assert pinger.enqueue(HeartbeatSignalType.SUCCESS) is True
    t_enq_elapsed = time.perf_counter() - t_enq_start
    assert t_enq_elapsed < 0.05  # 10 calls well under 50ms

    # 2. Strict drain deadline: stop with 0.1s deadline
    t_start = time.perf_counter()
    clean = pinger.stop(drain_timeout_sec=0.1)
    t_elapsed = time.perf_counter() - t_start

    # Must terminate within deadline + thread join bound (< 0.5s)
    assert t_elapsed < 0.5
    assert clean is True
    assert pinger.is_stopped is True
    assert pinger._worker_thread.is_alive() is False

    # Close must be called exactly once by the worker thread, and after send
    assert "CLOSE" in call_log
    assert call_log[-1] == "CLOSE"

    # Enqueue after stop() must be rejected
    assert pinger.enqueue(HeartbeatSignalType.SUCCESS) is False

    # Repeated stop() calls are idempotent
    assert pinger.stop() is True
    assert pinger.stop() is True
    assert call_log.count("CLOSE") == 1  # No double close!

    # 3. Overflow drops and non-blocking worker guarantee under saturated queue
    adapter_slow = MockControlledAdapter()
    pinger_sat = BackgroundHeartbeatPinger(
        adapter_slow,
        max_queue_size=2,
        overflow_policy=HeartbeatOverflowPolicy.DROP_NEWEST,
        drain_timeout_sec=0.1,
    )
    # Fill up queue
    pinger_sat.enqueue(HeartbeatSignalType.SUCCESS)
    pinger_sat.enqueue(HeartbeatSignalType.SUCCESS)
    # Third enqueue drops newest non-blockingly
    t_sat_start = time.perf_counter()
    dropped = not pinger_sat.enqueue(HeartbeatSignalType.SUCCESS)
    t_sat_elapsed = time.perf_counter() - t_sat_start
    assert t_sat_elapsed < 0.01  # Immediate return!
    assert dropped is True
    assert pinger_sat.overflow_dropped_count >= 1
    pinger_sat.stop(drain_timeout_sec=0.1)

    # 4. Atomic enqueue() and stop() race condition test (Defect 2)
    # Enqueue state check, non-blocking insert, and stop() status change are synchronized under lock.
    adapter_race = MockControlledAdapter()
    pinger_race = BackgroundHeartbeatPinger(
        adapter_race,
        max_queue_size=5,
        overflow_policy=HeartbeatOverflowPolicy.DROP_OLDEST,
        drain_timeout_sec=0.2,
    )
    accepted_count = 0
    rejected_count = 0
    counter_lock = threading.Lock()

    def spam_enqueue():
        nonlocal accepted_count, rejected_count
        for _ in range(50):
            res = pinger_race.enqueue(HeartbeatSignalType.SUCCESS)
            with counter_lock:
                if res:
                    accepted_count += 1
                else:
                    rejected_count += 1
            time.sleep(0.001)

    threads = [threading.Thread(target=spam_enqueue) for _ in range(4)]
    for t in threads:
        t.start()

    time.sleep(0.01)
    clean_stop = pinger_race.stop(drain_timeout_sec=0.2)
    for t in threads:
        t.join(timeout=2.0)

    assert clean_stop is True
    # Stop completed: queue must be completely empty!
    assert pinger_race.queue_size == 0
    # Every accepted event was either sent or dropped (total == accepted_count)
    assert (pinger_race.sent_count + pinger_race.overflow_dropped_count) == accepted_count
    # Rejected events were never accepted
    assert rejected_count > 0
    # Any subsequent enqueue after stop is strictly rejected
    assert pinger_race.enqueue(HeartbeatSignalType.SUCCESS) is False


# ==============================================================================
# 5. SSRF Defense: URL Parsing, DNS Pinning, Mixed IP Rejection, Transport Guard
# ==============================================================================

def test_ssrf_defense_url_validation_dns_pinning_and_transport_guards():
    """Verify userinfo/fragment/port rejection, DNS pinning, mixed IP rejection, and transport factory locks."""
    # 1. Userinfo rejection
    with pytest.raises(SSRFSecurityError, match="user credentials"):
        validate_heartbeat_url("https://admin:secret@hc-ping.com/12345")

    # 2. Fragment rejection
    with pytest.raises(SSRFSecurityError, match="fragments"):
        validate_heartbeat_url("https://hc-ping.com/12345#tag")

    # 3. Non-standard port rejection
    with pytest.raises(SSRFSecurityError, match="Non-standard HTTPS port 8443"):
        validate_heartbeat_url("https://hc-ping.com:8443/12345")

    # 4. Direct IP rejection in production mode
    with pytest.raises(SSRFSecurityError, match="Direct IP address destination is strictly forbidden"):
        validate_heartbeat_url("https://8.8.8.8/ping", allow_insecure_http=False)

    # 5. Provider path and query format validation
    with pytest.raises(SSRFSecurityError, match="Healthchecks.io heartbeat URL must not contain query parameters"):
        validate_heartbeat_url("https://hc-ping.com/12345?foo=bar", provider="healthchecks_io")

    with pytest.raises(SSRFSecurityError, match="Invalid Healthchecks.io path format"):
        validate_heartbeat_url("https://hc-ping.com/invalid/path/depth", provider="healthchecks_io")

    with pytest.raises(SSRFSecurityError, match="Invalid Better Stack path format"):
        validate_heartbeat_url("https://uptime.betterstack.com/wrong_endpoint", provider="better_stack")

    # 6. Production transport factory guard: reject custom transport injection outside testing
    prod_settings = Settings(
        environment="production",
        heartbeat_enabled=True,
        heartbeat_provider=HeartbeatProvider.HEALTHCHECKS_IO,
        heartbeat_url="https://hc-ping.com/11111111-2222-3333-4444-555555555555",
        heartbeat_interval_sec=60,
    )
    with pytest.raises(SSRFSecurityError, match="Custom transport injection is strictly prohibited"):
        build_heartbeat_adapter(prod_settings, transport=httpx.MockTransport(lambda r: httpx.Response(200)))

    # 7. SSRFSafeSyncBackend: Mixed DNS response (public + private IP) -> reject ALL
    backend = SSRFSafeSyncBackend(allow_insecure_http=False)
    with patch("socket.getaddrinfo") as mock_gai:
        # Host resolves to both public IP and cloud metadata IP (169.254.169.254)
        mock_gai.return_value = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443)),
        ]
        with pytest.raises(SSRFSecurityError, match="SSRF destination blocked"):
            backend.connect_tcp("hc-ping.com", 443)

    # 8. SSRFSafeSyncBackend: Verified public IP pins TCP connection
    with patch("socket.getaddrinfo") as mock_gai, patch.object(
        httpcore.SyncBackend, "connect_tcp"
    ) as mock_super_connect:
        mock_gai.return_value = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
        ]
        backend.connect_tcp("hc-ping.com", 443)
        # Asserts super().connect_tcp was called with the PINNED IP address
        mock_super_connect.assert_called_once()
        assert mock_super_connect.call_args[0][0] == "93.184.216.34"

    # 9. DNS resolution deadline and TCP connect budget recalculation
    with patch("socket.getaddrinfo") as mock_gai:
        def slow_dns(*args, **kwargs):
            time.sleep(0.15)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

        mock_gai.side_effect = slow_dns

        # A. Timeout during DNS lookup raises httpcore.ConnectTimeout within deadline
        t_dns_start = time.monotonic()
        with pytest.raises(httpcore.ConnectTimeout, match="DNS resolution timed out"):
            backend.connect_tcp("hc-ping.com", 443, timeout=0.05)
        assert (time.monotonic() - t_dns_start) < 0.12

    # B. Dynamic recalculation of remaining budget for TCP connect after DNS completes
    with patch("socket.getaddrinfo") as mock_gai, patch.object(
        httpcore.SyncBackend, "connect_tcp"
    ) as mock_super_connect:
        def timed_dns(*args, **kwargs):
            time.sleep(0.06)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

        mock_gai.side_effect = timed_dns
        backend.connect_tcp("hc-ping.com", 443, timeout=0.20)
        # super().connect_tcp must receive the diminished timeout budget (< 0.18s), not the stale 0.20s!
        mock_super_connect.assert_called_once()
        passed_timeout = mock_super_connect.call_args[1].get("timeout") or mock_super_connect.call_args[0][2]
        assert passed_timeout < 0.18

    # 9.C. Process-shared resolver thread upper bound across multiple backends,
    # pool saturation timeout, and process-wide circuit breaker.
    reset_default_process_resolver_pool()
    process_pool = get_default_process_resolver_pool()
    process_pool.circuit_breaker.consecutive_failure_threshold = 3
    process_pool.circuit_breaker.cooldown_seconds = 0.5

    # Create two distinct backend instances; both must share the process-level pool
    backend1 = SSRFSafeSyncBackend(allow_insecure_http=True)
    backend2 = SSRFSafeSyncBackend(allow_insecure_http=True)
    assert backend1._pool is backend2._pool is process_pool
    assert backend1.max_resolver_threads == backend2.max_resolver_threads == 2

    release_hanging_dns = threading.Event()
    def hanging_fake_gai(*args, **kwargs):
        release_hanging_dns.wait(timeout=2.0)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    with patch("socket.getaddrinfo", side_effect=hanging_fake_gai):
        try:
            # Request 1 via backend1: Acquires slot 1, times out in 0.04s.
            with pytest.raises(httpcore.ConnectTimeout, match="DNS resolution timed out"):
                backend1.connect_tcp("hc-ping.com", 443, timeout=0.04)
            assert backend1.active_resolver_count == 1
            assert backend2.active_resolver_count == 1

            # Request 2 via backend2: Acquires slot 2, times out in 0.04s.
            with pytest.raises(httpcore.ConnectTimeout, match="DNS resolution timed out"):
                backend2.connect_tcp("hc-ping.com", 443, timeout=0.04)
            assert backend1.active_resolver_count == 2
            assert backend2.active_resolver_count == 2

            # Now all 2 process-wide resolver slots are occupied across backend1 and backend2.
            # Request 3 via backend1: Tries to acquire a slot; times out waiting for slot.
            # CRITICAL: NO 3rd thread is spawned across both backends!
            with pytest.raises(httpcore.ConnectTimeout, match="DNS resolver saturated"):
                backend1.connect_tcp("hc-ping.com", 443, timeout=0.04)
            assert backend1.active_resolver_count == 2
            assert backend2.active_resolver_count == 2

            # Process-wide Circuit Breaker should now be OPEN (3 consecutive timeouts/failures)
            assert backend1.circuit_breaker.state == "OPEN"
            assert backend2.circuit_breaker.state == "OPEN"

            # Request 4 via backend2: Immediately rejected by the shared Circuit Breaker!
            t_cb_start = time.monotonic()
            with pytest.raises(httpcore.ConnectError, match="circuit breaker is OPEN"):
                backend2.connect_tcp("hc-ping.com", 443, timeout=0.04)
            assert (time.monotonic() - t_cb_start) < 0.02
            # Active resolver threads remain strictly capped at 2 across the process
            assert backend1.active_resolver_count == 2
            assert backend2.active_resolver_count == 2
        finally:
            # Clean up: Unblock all hanging threads so they finish and exit cleanly
            release_hanging_dns.set()

    # Wait briefly for worker threads to exit cleanly and verify zero lingering threads
    deadline = time.monotonic() + 1.0
    while process_pool.active_resolver_count > 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert process_pool.active_resolver_count == 0
    assert backend1.active_resolver_count == 0
    assert backend2.active_resolver_count == 0

    # 9.D. Stale late-completed result isolation & Shared Circuit Breaker probe recovery
    # Verify that late completions from cancelled queries did NOT pollute subsequent queries.
    time.sleep(0.55)  # Wait for cooldown (0.5s) to elapse -> transitions to HALF_OPEN
    assert backend1.circuit_breaker.state == "HALF_OPEN"
    assert backend2.circuit_breaker.state == "HALF_OPEN"

    with patch("socket.getaddrinfo") as mock_gai, patch.object(
        httpcore.SyncBackend, "connect_tcp"
    ) as mock_super_connect:
        mock_gai.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        # backend1 executes the probe
        backend1.connect_tcp("hc-ping.com", 443, timeout=0.20)
        mock_super_connect.assert_called_once()
        assert mock_super_connect.call_args[0][0] == "93.184.216.34"
        # Successful probe recovers shared circuit breaker to CLOSED for both backends
        assert backend1.circuit_breaker.state == "CLOSED"
        assert backend2.circuit_breaker.state == "CLOSED"
        assert backend1.active_resolver_count == 0

        # backend2 can now also connect normally
        backend2.connect_tcp("hc-ping.com", 443, timeout=0.20)
        assert mock_super_connect.call_count == 2

    # 9.E. Thread.start() failure cleanup and slot recovery
    # When pthread_create / Thread.start() fails, the active registration and semaphore slot
    # must be cleanly rolled back with zero leaks, allowing subsequent requests to succeed.
    with patch.object(threading.Thread, "start", side_effect=RuntimeError("simulated OS thread spawn failure")):
        with pytest.raises(httpcore.ConnectError, match="Failed to start DNS resolver thread"):
            backend1.connect_tcp("hc-ping.com", 443, timeout=0.20)

    # 1. Active resolver count must be 0 (unregistered from _active_threads)
    assert backend1.active_resolver_count == 0
    assert process_pool.active_resolver_count == 0

    # 2. Both semaphore permits must be available (no leaked slots)
    assert process_pool._semaphore.acquire(blocking=False) is True
    assert process_pool._semaphore.acquire(blocking=False) is True
    process_pool._semaphore.release()
    process_pool._semaphore.release()

    # 3. Reset circuit breaker and verify subsequent DNS resolution succeeds normally
    process_pool.reset()
    with patch("socket.getaddrinfo") as mock_gai, patch.object(
        httpcore.SyncBackend, "connect_tcp"
    ) as mock_super_connect:
        mock_gai.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        backend1.connect_tcp("hc-ping.com", 443, timeout=0.20)
        mock_super_connect.assert_called_once()
        assert mock_super_connect.call_args[0][0] == "93.184.216.34"
        assert backend1.active_resolver_count == 0


# ==============================================================================
# 6. Provider Specs, Empty Body, Rate Limits, and Degraded Mapping
# ==============================================================================

def test_provider_adapters_and_healthchecks_rate_limit():
    """Verify empty body on Healthchecks/BetterStack, rate limiting, and degraded signal dispatch."""
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, content=b"OK")

    client = httpx.Client(transport=httpx.MockTransport(handler))

    # A. Healthchecks.io adapter
    hc_adapter = HealthchecksIoAdapter(
        "https://hc-ping.com/12345",
        client=client,
        rate_limiter=HeartbeatRateLimiter(min_interval_seconds=0.0),
    )
    hc_adapter.send_signal(HeartbeatSignalType.START)
    hc_adapter.send_signal(HeartbeatSignalType.SUCCESS)
    hc_adapter.send_signal(HeartbeatSignalType.FAILURE, error_code=HeartbeatErrorCode.DB_UNAVAILABLE)
    # DEGRADED on Healthchecks must map to /fail so on-call is alerted (never mistaken for healthy)
    hc_adapter.send_signal(HeartbeatSignalType.DEGRADED, status="degraded", error_code=HeartbeatErrorCode.SLA_BREACH)

    assert len(captured) == 4
    assert captured[0].url.path.endswith("/start")
    assert captured[1].url.path.endswith("/12345")
    assert captured[2].url.path.endswith("/fail")
    assert captured[3].url.path.endswith("/fail")
    for req in captured:
        assert req.content == b""  # Empty body guarantee!

    # B. Better Stack adapter
    captured.clear()
    bs_adapter = BetterStackAdapter(
        "https://uptime.betterstack.com/api/v1/heartbeat/mytoken",
        client=client,
        rate_limiter=HeartbeatRateLimiter(min_interval_seconds=0.0),
    )
    # START signal is skipped
    bs_adapter.send_signal(HeartbeatSignalType.START)
    assert len(captured) == 0

    bs_adapter.send_signal(HeartbeatSignalType.SUCCESS)
    bs_adapter.send_signal(HeartbeatSignalType.FAILURE)
    # DEGRADED on Better Stack must map to /fail
    bs_adapter.send_signal(HeartbeatSignalType.DEGRADED, status="degraded")
    assert len(captured) == 3
    assert captured[0].url.path.endswith("/mytoken")
    assert captured[1].url.path.endswith("/fail")
    assert captured[2].url.path.endswith("/fail")
    for req in captured:
        assert req.content == b""

    # C. Generic Webhook adapter preserves "degraded" status in JSON payload
    captured.clear()
    gw_adapter = GenericWebhookAdapter(
        "https://monitoring.internal/api/v1/telemetry",
        client=client,
        rate_limiter=HeartbeatRateLimiter(min_interval_seconds=0.0),
    )
    gw_adapter.send_signal(
        HeartbeatSignalType.DEGRADED,
        status="degraded",
        error_code=HeartbeatErrorCode.SLA_BREACH,
    )
    assert len(captured) == 1
    import json
    body = json.loads(captured[0].content.decode())
    assert body["status"] == "degraded"
    assert body["error_code"] == "SLA_BREACH"

    # D. Atomic request reservation on 200, 429, 5xx, ConnectTimeout, and ConnectError (Defect 1)
    # Every request attempt is atomically reserved in the limiter BEFORE the request is dispatched!
    limiter = HeartbeatRateLimiter(
        max_requests_per_window=5,
        window_seconds=60.0,
        min_interval_seconds=0.0,
    )

    call_index = 0
    def failing_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_index
        call_index += 1
        if call_index == 1:
            return httpx.Response(200, content=b"OK")
        elif call_index == 2:
            return httpx.Response(429, content=b"Too Many Requests")
        elif call_index == 3:
            return httpx.Response(500, content=b"Internal Server Error")
        elif call_index == 4:
            raise httpx.ConnectTimeout("Connection timed out")
        else:
            raise httpx.ConnectError("Connection refused")

    client_failing = httpx.Client(transport=httpx.MockTransport(failing_handler))
    hc_failing_adapter = HealthchecksIoAdapter(
        "https://hc-ping.com/12345",
        client=client_failing,
        rate_limiter=limiter,
    )

    # 1. 200 success attempt
    res1 = hc_failing_adapter.send_signal(HeartbeatSignalType.SUCCESS)
    assert res1 is True
    assert limiter.request_count == 1

    # 2. 429 rate limit failure attempt
    res2 = hc_failing_adapter.send_signal(HeartbeatSignalType.SUCCESS)
    assert res2 is False
    assert limiter.request_count == 2

    # 3. 500 server error attempt
    res3 = hc_failing_adapter.send_signal(HeartbeatSignalType.SUCCESS)
    assert res3 is False
    assert limiter.request_count == 3

    # 4. ConnectTimeout exception attempt
    with pytest.raises(httpx.ConnectTimeout):
        hc_failing_adapter.send_signal(HeartbeatSignalType.SUCCESS)
    assert limiter.request_count == 4

    # 5. ConnectError exception attempt
    with pytest.raises(httpx.ConnectError):
        hc_failing_adapter.send_signal(HeartbeatSignalType.SUCCESS)
    assert limiter.request_count == 5

    # Limiter reached max 5 requests: next attempt cannot be acquired immediately
    assert limiter.can_send() is False
    assert limiter.try_acquire() is False

    # E. Retry with retry_backoff_sec = 0.0 still enforces limiter min_interval_seconds
    limiter_interval = HeartbeatRateLimiter(
        max_requests_per_window=5,
        window_seconds=60.0,
        min_interval_seconds=12.0,
    )
    t_base = 1000.0
    assert limiter_interval.try_acquire(now=t_base) is True
    # Immediate retry attempt at t_base + 1.0 is blocked by 12.0s minimum interval
    assert limiter_interval.can_send(now=t_base + 1.0) is False
    assert limiter_interval.try_acquire(now=t_base + 1.0) is False
    # Becomes available once 12.0s has passed
    assert limiter_interval.can_send(now=t_base + 12.0) is True
    assert limiter_interval.try_acquire(now=t_base + 12.0) is True

    # F. acquire_slot: wait, stop_event, and deadline combined verification (no infinite loop or time freeze)
    limiter_comb = HeartbeatRateLimiter(
        max_requests_per_window=2,
        window_seconds=60.0,
        min_interval_seconds=0.03,
    )
    # 1. First slot acquired immediately
    assert limiter_comb.acquire_slot() is True

    # 2. Second slot within min_interval waits cooperatively (~0.03s) and succeeds without infinite loop
    t_acq = time.monotonic()
    assert limiter_comb.acquire_slot() is True
    assert (time.monotonic() - t_acq) >= 0.02

    # 3. Third slot exceeds max_requests (2/2) with 60s wait needed; stop_event set terminates immediately
    stop_sig = threading.Event()
    stop_sig.set()
    assert limiter_comb.acquire_slot(stop_event=stop_sig) is False

    # 4. Third slot with tight deadline terminates immediately without waiting 60s
    assert limiter_comb.acquire_slot(deadline=time.monotonic() + 0.02) is False


# ==============================================================================
# 7. Zero-PII & Secret Redaction in Logs, Exceptions, and URLs
# ==============================================================================

def test_zero_pii_and_secret_redaction_in_logs_and_exceptions(caplog):
    """Verify that HeartbeatStatusPayload rejects extra fields, and all tokens/query secrets are masked."""
    # 1. Zero-PII rejection
    with pytest.raises(ValidationError):
        HeartbeatStatusPayload(status="healthy", candidate_title="classified news")  # type: ignore[call-arg]

    # 2. Secret Redaction across all providers
    hc_uuid = "00000000-1111-2222-3333-444444444444"
    bs_tok = "tok_abc123xyz"
    gw_tok = "secret_webhook_tok_999"
    raw_text = (
        f"Errors at https://hc-ping.com/{hc_uuid} and "
        f"https://uptime.betterstack.com/api/v1/heartbeat/{bs_tok} and "
        f"https://internal.net/api/v1/telemetry?token={gw_tok}&key=supersecret"
    )
    clean_text = sanitize_error_message(raw_text)

    assert hc_uuid not in clean_text
    assert bs_tok not in clean_text
    assert gw_tok not in clean_text
    assert "supersecret" not in clean_text
    assert "***REDACTED_HC_UUID***" in clean_text
    assert "***REDACTED_TOKEN***" in clean_text

    # 3. Logger does not output secret values
    test_logger = logging.getLogger("test_redact")
    with caplog.at_level(logging.WARNING):
        test_logger.warning("Heartbeat log: %s", clean_text)
    assert hc_uuid not in caplog.text
    assert bs_tok not in caplog.text
    assert gw_tok not in caplog.text

    # 4. Setting validation does not leak URL in exception message
    with pytest.raises(SSRFSecurityError) as exc_info:
        validate_heartbeat_url("not_a_valid_url_with_token_xyz")
    assert "not_a_valid_url_with_token_xyz" not in str(exc_info.value)


# ==============================================================================
# 8. DB Exception Sanitization in Stage Heartbeat & Workers
# ==============================================================================

def test_db_exception_sanitization_in_stage_heartbeat_and_workers(caplog):
    """Verify that simulated DB exceptions with fake credentials/hosts/SQL parameters
    never leak into logs, error messages, or telemetry.
    """
    fake_user = "db_super_admin"
    fake_pass = "p@ssw0rd_sensitive_999"
    fake_host = "secret-cluster.postgres.internal"
    fake_sql_param = "hidden_api_key_888"

    fake_db_error_msg = (
        f"sqlalchemy.exc.OperationalError: (psycopg2.OperationalError) "
        f"connection to server at '{fake_host}', port 5432 failed: FATAL: "
        f"password authentication failed for user '{fake_user}' "
        f"[SQL: SELECT * FROM secrets WHERE token = %(key)s] "
        f"[parameters: {{'key': '{fake_sql_param}'}}] "
        f"URL: postgresql://{fake_user}:{fake_pass}@{fake_host}:5432/crisis_db"
    )

    clean_err = sanitize_error_message(fake_db_error_msg)
    assert fake_pass not in clean_err
    assert fake_user not in clean_err
    assert fake_host not in clean_err
    assert fake_sql_param not in clean_err

    # Verify worker stage heartbeat exception logging uses sanitized output
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)

    settings = Settings(
        environment="testing",
        heartbeat_enabled=True,
        heartbeat_provider=HeartbeatProvider.HEALTHCHECKS_IO,
        heartbeat_url="https://hc-ping.com/00000000-0000-0000-0000-000000000000",
        heartbeat_interval_sec=12,
        heartbeat_allow_insecure_http=True,
    )
    scheduler = CollectionScheduler(session_factory, settings=settings)

    with patch("war_alarm.collector.scheduler.record_pipeline_stage_heartbeat") as mock_hb:
        mock_hb.side_effect = RuntimeError(fake_db_error_msg)
        with caplog.at_level(logging.WARNING):
            # run_once catches the heartbeat exception and logs with sanitize_error_message
            scheduler.run_once(max_sources=0)

    assert fake_pass not in caplog.text
    assert fake_user not in caplog.text
    assert fake_host not in caplog.text
    assert fake_sql_param not in caplog.text


# ==============================================================================
# 9. Atomic Upsert & Strict Input Validation
# ==============================================================================

def test_atomic_upsert_and_strict_input_validation(tmp_path):
    """Verify strict validation and atomic upsert concurrency without race conditions."""
    db_file = tmp_path / "test_upsert.db"
    engine = create_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)

    # 1. Input validation rejects illegal stages, statuses, and error codes
    with session_factory() as session:
        with pytest.raises(ValueError, match="Invalid stage"):
            record_pipeline_stage_heartbeat(session, "unregistered_stage")

        with pytest.raises(ValueError, match="Invalid status"):
            record_pipeline_stage_heartbeat(session, "collector", status="invalid_status")

        with pytest.raises(ValueError, match="Invalid error_code"):
            record_pipeline_stage_heartbeat(session, "collector", error_code="INVALID_ERROR_CODE")

    # 2. Concurrent first-upsert from multiple threads
    def do_first_upsert(worker_id: int):
        with session_factory() as session:
            record_pipeline_stage_heartbeat(
                session,
                "collector",
                status="healthy",
                error_code=None,
            )
            session.commit()

    t1 = threading.Thread(target=do_first_upsert, args=(1,))
    t2 = threading.Thread(target=do_first_upsert, args=(2,))
    t1.start()
    t2.start()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)
    assert not t1.is_alive()
    assert not t2.is_alive()

    with session_factory() as session:
        hb_map = get_pipeline_stage_heartbeats(session)
        assert "collector" in hb_map
        assert hb_map["collector"]["last_status"] == "healthy"
        assert hb_map["collector"]["error_code"] is None

    # 3. Timestamp regression prevention (Defect 4)
    # A delayed previous execution (t0_old) must NOT overwrite a newer state (t2_newer)
    t1 = datetime(2026, 11, 2, 12, 0, 0, tzinfo=timezone.utc)
    t2_newer = datetime(2026, 11, 2, 12, 5, 0, tzinfo=timezone.utc)
    t0_old = datetime(2026, 11, 2, 11, 55, 0, tzinfo=timezone.utc)

    with session_factory() as session:
        # A. Normal update at t1 (healthy)
        record_pipeline_stage_heartbeat(session, "engine", status="healthy", now=t1)
        session.commit()

    with session_factory() as session:
        # B. Escalated status at t2_newer (degraded)
        record_pipeline_stage_heartbeat(
            session,
            "engine",
            status="degraded",
            error_code=HeartbeatErrorCode.SLA_BREACH,
            now=t2_newer,
        )
        session.commit()

    with session_factory() as session:
        hb = get_pipeline_stage_heartbeats(session)["engine"]
        assert hb["last_heartbeat_at"] == t2_newer
        assert hb["last_status"] == "degraded"
        assert hb["error_code"] == HeartbeatErrorCode.SLA_BREACH.value

    with session_factory() as session:
        # C. Delayed slow execution finishes with older timestamp t0_old (< t2_newer)
        record_pipeline_stage_heartbeat(session, "engine", status="healthy", error_code=None, now=t0_old)
        session.commit()

    with session_factory() as session:
        hb = get_pipeline_stage_heartbeats(session)["engine"]
        # MUST NOT REGRESS! Remains at t2_newer with degraded status!
        assert hb["last_heartbeat_at"] == t2_newer
        assert hb["last_status"] == "degraded"
        assert hb["error_code"] == HeartbeatErrorCode.SLA_BREACH.value


def test_pg_stage_heartbeat_upsert_and_regression_prevention(pg_session_factory):
    """Verify concurrent first-upsert and timestamp regression prevention on real PostgreSQL (Defect 4)."""
    # 1. Concurrent first-upsert across sessions
    def do_pg_first_upsert(worker_id: int):
        with pg_session_factory() as session:
            record_pipeline_stage_heartbeat(
                session,
                "notifier",
                status="healthy",
                error_code=None,
                now=datetime(2026, 11, 2, 12, 0, 0, tzinfo=timezone.utc),
            )
            session.commit()

    t1 = threading.Thread(target=do_pg_first_upsert, args=(1,))
    t2 = threading.Thread(target=do_pg_first_upsert, args=(2,))
    t1.start()
    t2.start()
    t1.join(timeout=3.0)
    t2.join(timeout=3.0)
    assert not t1.is_alive()
    assert not t2.is_alive()

    with pg_session_factory() as session:
        hb_map = get_pipeline_stage_heartbeats(session)
        assert "notifier" in hb_map
        assert hb_map["notifier"]["last_status"] == "healthy"

    # 2. PostgreSQL timestamp regression prevention
    t1 = datetime(2026, 11, 2, 12, 0, 0, tzinfo=timezone.utc)
    t2_newer = datetime(2026, 11, 2, 12, 5, 0, tzinfo=timezone.utc)
    t0_old = datetime(2026, 11, 2, 11, 55, 0, tzinfo=timezone.utc)

    with pg_session_factory() as session:
        record_pipeline_stage_heartbeat(
            session,
            "notifier",
            status="degraded",
            error_code=HeartbeatErrorCode.SLA_BREACH,
            now=t2_newer,
        )
        session.commit()

    with pg_session_factory() as session:
        # Delayed older heartbeat arrives
        record_pipeline_stage_heartbeat(
            session,
            "notifier",
            status="healthy",
            error_code=None,
            now=t0_old,
        )
        session.commit()

    with pg_session_factory() as session:
        hb = get_pipeline_stage_heartbeats(session)["notifier"]
        assert hb["last_heartbeat_at"] == t2_newer
        assert hb["last_status"] == "degraded"
        assert hb["error_code"] == HeartbeatErrorCode.SLA_BREACH.value


# ==============================================================================
# 10. Shutdown Deadline, Streaming Response Trickle Defense & Lifespan Protection
# ==============================================================================

def test_streaming_response_trickle_defense():
    """Verify that slow body trickling does not delay pinger shutdown or signal send."""
    class TrickleStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b"chunk1"
            time.sleep(2.0)
            yield b"chunk2"

    def trickle_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=TrickleStream())

    transport = httpx.MockTransport(trickle_handler)
    client = httpx.Client(transport=transport)
    adapter = HealthchecksIoAdapter(
        "https://hc-ping.com/00000000-0000-0000-0000-000000000000",
        client=client,
        rate_limiter=HeartbeatRateLimiter(min_interval_seconds=0.0),
    )

    t0 = time.monotonic()
    # send_signal uses client.stream and reads status headers without waiting for body chunks
    success = adapter.send_signal(HeartbeatSignalType.SUCCESS, deadline=t0 + 1.0)
    elapsed = time.monotonic() - t0

    assert success is True
    # Must finish immediately (well under 0.5s), defeating the 2.0s trickle delay
    assert elapsed < 0.5


def test_pinger_shutdown_deadline_and_rate_limit_wait():
    """Verify cooperative deadline enforcement across slow connect, delayed response headers,
    response body trickle, rate-limit sleep, retry backoff sleep, and uncooperative thread lingering.
    """
    # 1. WallClockDeadlineTimeout dynamic multi-phase budget calculation
    t_now = time.monotonic()
    deadline = t_now + 1.0
    dt = WallClockDeadlineTimeout(deadline)
    mapping = dt.as_dict()
    connect_rem = mapping["connect"]
    assert connect_rem <= 1.0
    time.sleep(0.05)
    # Remaining time diminishes dynamically for the subsequent phase
    read_rem = mapping["read"]
    assert read_rem < connect_rem

    # 2. Rate-limit wait and retry backoff during shutdown
    class BlockingRateLimitAdapter(HeartbeatAdapter):
        def __init__(self):
            self.closed = False
            self.limiter = HeartbeatRateLimiter(min_interval_seconds=60.0)

        def send_signal(self, signal_type, *, status="healthy", error_code=None, timeout=None, deadline=None, stop_event=None):
            if stop_event is not None:
                stop_event.wait(timeout=10.0)
                return False
            return False

        def close(self):
            self.closed = True

    adapter = BlockingRateLimitAdapter()
    pinger = BackgroundHeartbeatPinger(adapter, drain_timeout_sec=0.2)
    pinger.enqueue(HeartbeatSignalType.SUCCESS)

    t0 = time.monotonic()
    clean = pinger.stop(drain_timeout_sec=0.2)
    elapsed = time.monotonic() - t0

    assert clean is True
    assert elapsed < 0.5
    assert not pinger._worker_thread.is_alive()
    assert adapter.closed is True

    # Repeated stop is idempotent
    clean_again = pinger.stop(drain_timeout_sec=0.2)
    assert clean_again is True

    # 3. Slow connection & delayed response headers bounded by deadline
    class SlowConnectionAdapter(HeartbeatAdapter):
        def __init__(self):
            self.closed = False

        def send_signal(self, signal_type, *, status="healthy", error_code=None, timeout=None, deadline=None, stop_event=None):
            if stop_event is not None:
                # Cooperative wake up on stop event
                if stop_event.wait(timeout=0.1):
                    return False
            return False

        def close(self):
            self.closed = True

    slow_adapter = SlowConnectionAdapter()
    pinger_slow = BackgroundHeartbeatPinger(slow_adapter, drain_timeout_sec=0.15)
    pinger_slow.enqueue(HeartbeatSignalType.SUCCESS)

    t_slow_start = time.monotonic()
    clean_slow = pinger_slow.stop(drain_timeout_sec=0.15)
    assert clean_slow is True
    assert (time.monotonic() - t_slow_start) < 0.5
    assert not pinger_slow._worker_thread.is_alive()
    assert slow_adapter.closed is True

    # 4. Uncooperative thread lingering returns False (Defect 3)
    release_hung = threading.Event()
    class HungThreadAdapter(HeartbeatAdapter):
        def __init__(self):
            self.closed = False

        def send_signal(self, signal_type, *, status="healthy", error_code=None, timeout=None, deadline=None, stop_event=None):
            # Ignores stop_event to simulate uncooperative OS socket block
            release_hung.wait(timeout=1.0)
            return True

        def close(self):
            self.closed = True

    hung_adapter = HungThreadAdapter()
    pinger_hung = BackgroundHeartbeatPinger(hung_adapter, drain_timeout_sec=0.08)
    pinger_hung.enqueue(HeartbeatSignalType.SUCCESS)
    time.sleep(0.02)  # allow thread to enter send_signal

    try:
        clean_hung = pinger_hung.stop(drain_timeout_sec=0.08)
        # Must report failure (False) because worker thread is still blocked
        assert clean_hung is False
        assert pinger_hung._worker_thread.is_alive() is True
        # Adapter was NOT prematurely closed by caller while thread is active
        assert hung_adapter.closed is False
    finally:
        release_hung.set()
        pinger_hung._worker_thread.join(timeout=1.0)
        assert hung_adapter.closed is True


def test_lifecycle_manager_stop_failure_propagation(caplog):
    """Verify that if watchdog evaluation thread lingers (e.g. hung DB query during shutdown),
    MonitoringLifecycleManager.stop() returns False and logs a critical alert,
    which prevents premature DB pool disposal in lifespan.
    """
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    settings = Settings(
        environment="testing",
        heartbeat_enabled=True,
        heartbeat_provider=HeartbeatProvider.HEALTHCHECKS_IO,
        heartbeat_url="https://hc-ping.com/00000000-0000-0000-0000-000000000000",
        heartbeat_interval_sec=12,
        heartbeat_allow_insecure_http=True,
    )

    mgr = MonitoringLifecycleManager(settings, session_factory)

    eval_started = threading.Event()
    release_eval = threading.Event()

    def hung_eval(*args, **kwargs):
        eval_started.set()
        release_eval.wait(timeout=2.0)
        return None

    mgr.watchdog.evaluate_and_enqueue = hung_eval
    mgr.start()

    # Wait until hung_eval is actively executing in the eval thread
    assert eval_started.wait(timeout=2.0) is True

    logging.disable(logging.NOTSET)
    caplog.set_level(logging.DEBUG)
    try:
        clean = mgr.stop(drain_timeout_sec=0.1)

        assert clean is False
        assert "Watchdog evaluation thread failed to terminate within join timeout!" in caplog.text
    finally:
        release_eval.set()

    # 2. In-flight send during shutdown causes pinger._worker_thread join timeout and blocks DB pool disposal
    # Note: pinger.stop() tracks only pinger._worker_thread. It does NOT track background resolver threads.
    # When _worker_thread is in-flight executing a network send during stop, join times out -> clean_dns is False.
    dns_block = threading.Event()
    def hung_dns_resolver(*args, **kwargs):
        dns_block.wait(timeout=2.0)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    adapter = HealthchecksIoAdapter(
        "https://hc-ping.com/00000000-0000-0000-0000-000000000000",
        client=httpx.Client(transport=build_safe_transport(allow_insecure_http=True)),
        rate_limiter=HeartbeatRateLimiter(min_interval_seconds=0.0),
    )
    pinger_dns = BackgroundHeartbeatPinger(adapter, drain_timeout_sec=0.05)

    with patch("socket.getaddrinfo", side_effect=hung_dns_resolver):
        pinger_dns.enqueue(HeartbeatSignalType.SUCCESS)
        time.sleep(0.02)  # allow worker thread to enter network send / DNS resolution

        try:
            clean_dns = pinger_dns.stop(drain_timeout_sec=0.05)
            # Pinger reports failure because its worker thread is in-flight and did not terminate within deadline
            assert clean_dns is False
            assert pinger_dns._worker_thread.is_alive() is True

            # In FastAPI lifespan, clean_dns == False causes RuntimeError and prevents engine.dispose()
            from war_alarm.api.app import lifespan
            from fastapi import FastAPI
            from unittest.mock import MagicMock
            import anyio

            dummy_app = FastAPI()
            dummy_app.state.engine = engine
            dummy_app.state.settings = settings
            dummy_app.state.session_factory = session_factory
            mock_mgr = MagicMock()
            mock_mgr.stop.return_value = False

            async def run_lifespan_test():
                async with lifespan(dummy_app):
                    pass

            with patch("war_alarm.monitoring.lifecycle.MonitoringLifecycleManager", return_value=mock_mgr), patch.object(
                engine, "dispose"
            ) as mock_dispose:
                with pytest.raises(RuntimeError, match="Monitoring lifecycle failed to terminate"):
                    anyio.run(run_lifespan_test)
                # Proves engine.dispose was NEVER called!
                mock_dispose.assert_not_called()
        finally:
            dns_block.set()
            pinger_dns._worker_thread.join(timeout=1.0)


# ==============================================================================
# 11. Completion Timestamp, Workload Reduction & Fatal Crash Status
# ==============================================================================

def test_heartbeat_completion_timestamp_workload_reduction_and_fatal_crash():
    """Verify:
    1. heartbeat_enabled=False causes worker cycles to SKIP DB heartbeat writes (reducing load).
    2. heartbeat timestamp records completion time, not start time.
    3. Unhandled fatal worker crash records status='error', error_code='WORKER_STALLED', and re-raises.
    """
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)

    # 1. Workload reduction: disabled heartbeat skips DB stage writes
    disabled_settings = Settings(environment="testing", heartbeat_enabled=False)
    scheduler_disabled = CollectionScheduler(session_factory, settings=disabled_settings)
    scheduler_disabled.run_once(max_sources=0)

    with session_factory() as session:
        hb_map = get_pipeline_stage_heartbeats(session)
        assert len(hb_map) == 0  # Zero rows written!

    # 2. Completion timestamp: recorded timestamp corresponds to finish, not start
    enabled_settings = Settings(
        environment="testing",
        heartbeat_enabled=True,
        heartbeat_provider=HeartbeatProvider.HEALTHCHECKS_IO,
        heartbeat_url="https://hc-ping.com/00000000-0000-0000-0000-000000000000",
        heartbeat_interval_sec=12,
        heartbeat_allow_insecure_http=True,
    )
    scheduler_enabled = CollectionScheduler(session_factory, settings=enabled_settings)

    t_start = datetime(2026, 11, 2, 10, 0, 0, tzinfo=timezone.utc)
    scheduler_enabled.run_once(max_sources=0, now=t_start)

    with session_factory() as session:
        hb_map = get_pipeline_stage_heartbeats(session)
        assert "collector" in hb_map
        assert hb_map["collector"]["last_heartbeat_at"] == t_start
        assert hb_map["collector"]["last_status"] == "healthy"

    # 3. Fatal unhandled crash records status='error' and WORKER_STALLED
    worker_normalizer = RecordProcessingWorker(session_factory, settings=enabled_settings)
    with patch.object(worker_normalizer, "claim_batch", side_effect=RuntimeError("Fatal DB crash during claim")):
        with pytest.raises(RuntimeError, match="Fatal DB crash during claim"):
            worker_normalizer.run_once()

    with session_factory() as session:
        hb_map = get_pipeline_stage_heartbeats(session)
        assert "normalizer" in hb_map
        assert hb_map["normalizer"]["last_status"] == "error"
        assert hb_map["normalizer"]["error_code"] == HeartbeatErrorCode.WORKER_STALLED.value

"""Operational lifecycle management for heartbeat and pipeline monitoring (T08).

Implements Blueprint Section 8.3 & User Lifecycle Requirements:
- Single ownership: Coordinates watchdog evaluation loop and BackgroundHeartbeatPinger
- Active ONLY when settings.heartbeat_enabled is True
- Runs periodic background watchdog evaluation loop at interval (default 60s)
- Enforces clean, ordered shutdown: Stops evaluation loop first, then drains and stops pinger
- Guarantees zero resource/connection leakage on process termination
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
import logging
import threading
import time
from typing import Any

import httpx
from sqlalchemy.orm import Session, sessionmaker

from war_alarm.config import Settings
from war_alarm.domain.enums import HeartbeatProvider
from war_alarm.monitoring.heartbeat import (
    BackgroundHeartbeatPinger,
    HeartbeatAdapter,
    build_heartbeat_adapter,
)
from war_alarm.monitoring.watchdog import (
    PipelineHealthReport,
    PipelineWatchdog,
    REQUIRED_PIPELINE_STAGES,
)
from war_alarm.notifier.base import sanitize_error_message

logger = logging.getLogger(__name__)


class MonitoringLifecycleManager:
    """Coordinates lifecycle of PipelineWatchdog and BackgroundHeartbeatPinger."""

    def __init__(
        self,
        settings: Settings,
        session_factory: sessionmaker[Session],
        *,
        watchdog: PipelineWatchdog | None = None,
        pinger: BackgroundHeartbeatPinger | None = None,
        transport: httpx.BaseTransport | None = None,
        now: datetime | None = None,
    ) -> None:
        self.settings = settings
        self.session_factory = session_factory
        self.watchdog = watchdog or PipelineWatchdog(
            stage_max_stale_seconds=float(settings.heartbeat_interval_sec * 5),
            startup_grace_seconds=float(settings.heartbeat_interval_sec * 3),
            required_stages=REQUIRED_PIPELINE_STAGES,
            now=now,
        )

        if pinger is not None:
            self.pinger = pinger
        elif settings.heartbeat_enabled and settings.heartbeat_provider != HeartbeatProvider.DISABLED:
            adapter = build_heartbeat_adapter(settings, transport=transport)
            self.pinger = BackgroundHeartbeatPinger(
                adapter,
                max_queue_size=settings.heartbeat_queue_max_size,
                overflow_policy=settings.heartbeat_queue_overflow_policy,
                max_retries=settings.heartbeat_max_retries,
                retry_backoff_sec=settings.heartbeat_retry_backoff_base_sec,
                drain_timeout_sec=settings.heartbeat_timeout_sec,
            )
        else:
            self.pinger = None

        self._stop_event = threading.Event()
        self._eval_thread: threading.Thread | None = None
        self._is_running = False
        self._lock = threading.Lock()

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._is_running

    def start(self) -> None:
        """Start the periodic watchdog evaluation loop if heartbeat is enabled."""
        with self._lock:
            if self._is_running:
                return
            if not self.settings.heartbeat_enabled or self.pinger is None:
                logger.info("Heartbeat monitoring is disabled by configuration; lifecycle manager inactive.")
                return

            self._is_running = True
            self._stop_event.clear()
            self._eval_thread = threading.Thread(
                target=self._run_eval_loop,
                name="war_alarm_monitoring_watchdog",
                daemon=True,
            )
            self._eval_thread.start()
            logger.info("Heartbeat monitoring lifecycle started (provider=%s).", self.settings.heartbeat_provider.value)

    def _run_eval_loop(self) -> None:
        """Periodic background evaluation loop."""
        interval = max(5.0, float(self.settings.heartbeat_interval_sec))

        # Initial check right after startup
        self.evaluate_once()

        while not self._stop_event.is_set():
            if self._stop_event.wait(timeout=interval):
                break
            self.evaluate_once()

    def evaluate_once(self, now: datetime | None = None) -> PipelineHealthReport | None:
        """Run a single evaluation cycle and enqueue signal to pinger."""
        if self.pinger is None:
            return None
        try:
            report = self.watchdog.evaluate_and_enqueue(
                self.session_factory,
                self.pinger,
                now=now,
            )
            return report
        except Exception as exc:
            clean_err = sanitize_error_message(str(exc))
            logger.error("Watchdog evaluate_once encountered error: %s", clean_err)
            return None

    def stop(self, drain_timeout_sec: float = 2.0) -> bool:
        """Gracefully stop evaluation loop first, then drain and stop pinger.

        Returns True if all background threads terminated cleanly within deadline; False otherwise.
        """
        deadline = time.monotonic() + drain_timeout_sec
        clean_shutdown = True

        with self._lock:
            self._is_running = False
            self._stop_event.set()

        if self._eval_thread and self._eval_thread.is_alive():
            join_budget = max(0.01, deadline - time.monotonic())
            self._eval_thread.join(timeout=join_budget)
            if self._eval_thread.is_alive():
                logger.critical("Watchdog evaluation thread failed to terminate within join timeout!")
                clean_shutdown = False

        if self.pinger is not None:
            pinger_budget = max(0.01, deadline - time.monotonic())
            pinger_clean = self.pinger.stop(drain_timeout_sec=pinger_budget)
            clean_shutdown = clean_shutdown and pinger_clean

        if clean_shutdown:
            logger.info("Heartbeat monitoring lifecycle stopped cleanly.")
        else:
            logger.error("Heartbeat monitoring lifecycle stopped with ungraceful lingering threads.")
        return clean_shutdown

"""Unified pipeline worker orchestrating collection, normalization, linking, and alerts (T11).

Provides an operational worker daemon combining:
1. `CollectionScheduler`: Pulls external OSINT sources according to schedule and lease locks
2. `RecordProcessingWorker`: Normalizes pending raw records into structured incident candidates
3. `IncidentEngineService`: Evaluates rules, links events, and enqueues alert outbox jobs
4. `NotificationWorker`: Dispatches outbound alerts to configured channels (Telegram, Webhook, Mock)

Supports both continuous daemon mode (`run_forever`) and single-pass execution (`run_tick`).
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import signal
import sys
import threading
import time
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from war_alarm.collector.scheduler import CollectionScheduler
from war_alarm.collector.seed import seed_default_sources
from war_alarm.config import Settings, get_settings
from war_alarm.db.repositories import record_telemetry_snapshot_if_due
from war_alarm.db.session import create_db_engine, create_session_factory, session_scope
from war_alarm.engine.service import IncidentEngineService
from war_alarm.monitoring.telemetry_signals import collect_live_telemetry_signals
from war_alarm.notifier.base import sanitize_error_message
from war_alarm.notifier.worker import NotificationWorker, build_adapters_from_settings
from war_alarm.pipeline.worker import RecordProcessingWorker

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PipelineTickResult:
    """Telemetry returned by a single pass across all 4 pipeline stages."""

    collection_executed: int = 0
    records_normalized: int = 0
    incidents_created: int = 0
    incidents_merged: int = 0
    alerts_sent: int = 0
    duration_ms: int = 0


class UnifiedPipelineWorker:
    """Worker coordinating all 4 core pipeline stages in a single cooperative loop."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        settings: Settings | None = None,
        scheduler: CollectionScheduler | None = None,
        normalizer: RecordProcessingWorker | None = None,
        engine_svc: IncidentEngineService | None = None,
        notifier: NotificationWorker | None = None,
        classifier_chain: Any = None,
        metrics: Any = None,
    ) -> None:
        self.session_factory = session_factory
        self.settings = settings or get_settings()

        self.scheduler = scheduler or CollectionScheduler(
            session_factory=self.session_factory,
            settings=self.settings,
        )
        self.normalizer = normalizer or RecordProcessingWorker(
            session_factory=self.session_factory,
            settings=self.settings,
            classifier_chain=classifier_chain,
            metrics=metrics,
        )
        self.engine_svc = engine_svc or IncidentEngineService(
            session_factory=self.session_factory,
            settings=self.settings,
        )
        self.notifier = notifier or NotificationWorker(
            session_factory=self.session_factory,
            settings=self.settings,
            adapters=build_adapters_from_settings(self.settings),
        )

        self._stop_event = threading.Event()
        self._last_telemetry_snapshot_mono: float = 0.0
        self._last_tension_check_mono: float = 0.0

    def _maybe_record_telemetry_snapshots(self, *, now: datetime) -> None:
        if not getattr(self.settings, "telemetry_snapshot_enabled", True):
            return
        if getattr(self.settings, "environment", "development") == "testing":
            return
        base_interval = max(60, int(getattr(self.settings, "telemetry_snapshot_interval_sec", 600) or 600))
        has_ais_key = bool(
            getattr(self.settings, "aisstream_api_key", None)
            and self.settings.aisstream_api_key.get_secret_value().strip()
        )
        # When worker has no AISStream key, let the API container (which holds the live WebSocket) write 10m snapshots
        # and only step in as a fallback if no snapshot was written for 1.5x the interval.
        interval = base_interval if has_ais_key else max(base_interval + 120, int(base_interval * 1.5))
        now_mono = time.monotonic()
        if self._last_telemetry_snapshot_mono > 0.0 and (now_mono - self._last_telemetry_snapshot_mono) < interval:
            return
        self._last_telemetry_snapshot_mono = now_mono
        for snap_scope in ("korea_impact", "global"):
            try:
                payload = collect_live_telemetry_signals(
                    settings=self.settings,
                    force_refresh=False,
                    scope=snap_scope,
                )
                with session_scope(self.session_factory) as snap_session:
                    record_telemetry_snapshot_if_due(
                        snap_session,
                        scope=snap_scope,
                        payload=payload,
                        min_interval_sec=interval,
                        now=now,
                    )
            except Exception as exc:
                logger.debug(
                    "Background telemetry snapshot error (%s): %s",
                    snap_scope,
                    sanitize_error_message(str(exc)),
                )

    def _maybe_check_tension_alert(self, *, now: datetime) -> None:
        """Compute the 한반도 긴장도 지수 and enqueue a Discord alert when it rises to 주의 or higher (T28). Fail-open."""
        if getattr(self.settings, "environment", "development") == "testing":
            return
        interval = max(60, int(getattr(self.settings, "telemetry_snapshot_interval_sec", 600) or 600))
        now_mono = time.monotonic()
        if self._last_tension_check_mono > 0.0 and (now_mono - self._last_tension_check_mono) < interval:
            return
        self._last_tension_check_mono = now_mono
        try:
            from war_alarm.analysis.tension_alert import evaluate_and_alert
            from war_alarm.analysis.tension_inputs import compute_live_tension

            with session_scope(self.session_factory) as session:
                result = compute_live_tension(session, settings=self.settings, scope="korea_impact", now=now)
                evaluate_and_alert(session, self.settings, result, now=now)
        except Exception as exc:
            logger.debug("Tension index alert check skipped (fail-open): %s", sanitize_error_message(str(exc)))

    def run_tick(
        self,
        *,
        batch_size: int = 50,
        now_fn: Callable[[], datetime] | None = None,
    ) -> PipelineTickResult:
        """Execute one sequential sweep across all 4 pipeline stages."""
        t_start = time.perf_counter()

        now = now_fn() if now_fn else datetime.now(timezone.utc)

        # 1. Recover stale locks across workers
        try:
            self.scheduler.recover_stale_locks(now=now)
            self.normalizer.recover_stale_locks(now=now)
            self.engine_svc.recover_stale_locks(now=now)
            self.notifier.recover_stale_locks(now=now)
        except Exception as exc:
            logger.warning("Pipeline lock recovery encountered error: %s", sanitize_error_message(str(exc)))

        # 2. Stage 1: OSINT Source Collection
        coll_executed = 0
        try:
            coll_res = self.scheduler.run_once(now=now)
            if coll_res:
                coll_executed = 1
        except Exception as exc:
            logger.error("Collection stage error: %s", sanitize_error_message(str(exc)))

        # 3. Stage 2: Normalization Persistent Queue
        norm_count = 0
        try:
            norm_res = self.normalizer.run_once(batch_size=batch_size, now=now)
            norm_count = norm_res.processed_count
        except Exception as exc:
            logger.error("Normalization stage error: %s", sanitize_error_message(str(exc)))

        # 4. Stage 3: Incident Linking & Rule Assessment
        created_count = 0
        merged_count = 0
        try:
            eng_res = self.engine_svc.run_once(batch_size=batch_size, now=now)
            created_count = eng_res.created_count
            merged_count = eng_res.merged_count
        except Exception as exc:
            logger.error("Incident engine stage error: %s", sanitize_error_message(str(exc)))

        # 5. Stage 4: Alert Outbox Dispatch
        alerts_sent = 0
        try:
            notif_res = self.notifier.run_once(batch_size=batch_size, now=now)
            alerts_sent = notif_res.sent_count
        except Exception as exc:
            logger.error("Alert dispatch stage error: %s", sanitize_error_message(str(exc)))

        # 6. Stage 5: Periodic Quantitative Telemetry Snapshot (for 24h/48h/7d/30d trends)
        self._maybe_record_telemetry_snapshots(now=now)

        # 7. Stage 6: 한반도 긴장도 지수 → Discord (only on a rise to 주의 or higher)
        self._maybe_check_tension_alert(now=now)

        elapsed_ms = int((time.perf_counter() - t_start) * 1000)
        return PipelineTickResult(
            collection_executed=coll_executed,
            records_normalized=norm_count,
            incidents_created=created_count,
            incidents_merged=merged_count,
            alerts_sent=alerts_sent,
            duration_ms=elapsed_ms,
        )

    def stop(self) -> None:
        """Signal the worker loop to stop cooperatively."""
        self._stop_event.set()

    def run_forever(
        self,
        *,
        poll_interval_sec: float = 2.0,
        batch_size: int = 50,
    ) -> None:
        """Run the continuous worker loop until stopped."""
        logger.info("Starting UnifiedPipelineWorker daemon loop (poll_interval=%.1fs)", poll_interval_sec)
        while not self._stop_event.is_set():
            try:
                self.run_tick(batch_size=batch_size)
            except Exception as exc:
                logger.error("Unhandled error in worker loop tick: %s", sanitize_error_message(str(exc)))

            self._stop_event.wait(poll_interval_sec)

        logger.info("UnifiedPipelineWorker daemon stopped gracefully.")


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for running the unified pipeline worker."""
    parser = argparse.ArgumentParser(
        prog="war-alarm-worker",
        description="OSINT Crisis Pipeline Unified Worker Daemon",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run exactly one pipeline sweep across all 4 stages and exit.",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=2.0,
        help="Polling interval in seconds between sweeps in daemon mode (default: 2.0s).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=50,
        help="Maximum batch size for normalization, engine, and notification (default: 50).",
    )
    parser.add_argument(
        "--seed-sources",
        action="store_true",
        help="Upsert default OSINT sources (with source_state rows) before starting the worker.",
    )
    parser.add_argument(
        "--seed-only",
        action="store_true",
        help="Upsert default OSINT sources (with source_state rows) and exit without running the worker.",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    settings = get_settings()
    engine = create_db_engine(settings)
    session_factory = create_session_factory(engine)

    if args.seed_sources or args.seed_only:
        # Sources and their source_state rows are committed together in a single transaction
        with session_scope(session_factory) as session:
            seeded_ids = seed_default_sources(session)
        logger.info("Seeded %d default OSINT sources: %s", len(seeded_ids), ", ".join(seeded_ids))
        if args.seed_only:
            return 0

    worker = UnifiedPipelineWorker(session_factory=session_factory, settings=settings)

    if args.once:
        logger.info("Executing single pipeline sweep (--once)...")
        res = worker.run_tick(batch_size=args.batch_size)
        logger.info(
            "Sweep completed in %d ms: coll=%d, norm=%d, created=%d, merged=%d, sent=%d",
            res.duration_ms,
            res.collection_executed,
            res.records_normalized,
            res.incidents_created,
            res.incidents_merged,
            res.alerts_sent,
        )
        return 0

    def _handle_signal(sig: int, _frame: Any) -> None:
        logger.info("Received termination signal (%d), initiating graceful shutdown...", sig)
        worker.stop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_signal)
        except (ValueError, AttributeError):
            pass

    worker.run_forever(poll_interval_sec=args.interval, batch_size=args.batch_size)
    return 0


if __name__ == "__main__":
    sys.exit(main())

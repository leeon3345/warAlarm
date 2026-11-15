"""Command-line interface for Pipeline Orchestrator (T10).

Usage examples:
  python -m war_alarm.orchestrator --once
  python -m war_alarm.orchestrator --job backup
  python -m war_alarm.orchestrator --daemon
"""

from __future__ import annotations

import argparse
import logging
import sys
import time

from war_alarm.config import get_settings
from war_alarm.db.session import create_db_engine, create_session_factory
from war_alarm.orchestrator.scheduler import PipelineOrchestrator

logger = logging.getLogger("war_alarm.orchestrator")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Pipeline Orchestrator & Scheduler (T10)",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Execute all currently due jobs once and exit immediately.",
    )
    parser.add_argument(
        "--job",
        type=str,
        default=None,
        help="Force execution of a single job by name (e.g. 'backup', 'restore_drill', 'watchdog').",
    )
    parser.add_argument(
        "--daemon",
        action="store_true",
        help="Run continuously in the foreground as a daemon with SIGINT/SIGTERM handlers.",
    )
    parser.add_argument(
        "--tick-interval",
        type=float,
        default=None,
        help="Override scheduler tick interval in seconds.",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Enable verbose DEBUG logging.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    settings = get_settings()
    if args.tick_interval is not None:
        settings = settings.model_copy(
            update={"scheduler_tick_interval_sec": args.tick_interval}
        )

    engine = create_db_engine(settings)
    session_factory = create_session_factory(engine)

    orchestrator = PipelineOrchestrator(
        settings=settings,
        session_factory=session_factory,
    )

    if args.job:
        logger.info("Triggering single job %r...", args.job)
        try:
            result = orchestrator.run_job(args.job)
            logger.info("Job result: %s", result)
            return 0 if result.status.value in ("success", "skipped") else 1
        except Exception as exc:
            logger.error("Job execution failed: %s", exc)
            return 1

    if args.once:
        logger.info("Running pending jobs once...")
        results = orchestrator.run_pending()
        logger.info("Executed %d job(s).", len(results))
        for r in results:
            logger.info(" - %s: %s (%.2fs)", r.job_name, r.status.value, r.duration_seconds)
        failed = any(r.status.value == "failed" for r in results)
        return 1 if failed else 0

    if args.daemon:
        logger.info("Starting orchestrator in daemon mode...")
        orchestrator.install_signal_handlers()
        orchestrator.start()
        try:
            while orchestrator.is_running and not orchestrator._stop_event.is_set():
                time.sleep(0.5)
        except KeyboardInterrupt:
            logger.info("KeyboardInterrupt received.")
        finally:
            orchestrator.stop()
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())

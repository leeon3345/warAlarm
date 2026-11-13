"""Command-line management interface for war-alarm (T13).

Provides operational maintenance subcommands including `war-alarm incidents mark-stale`.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta
import json
import logging
from pathlib import Path
import sys
from typing import Any, Sequence

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from war_alarm.backup.service import BackupService
from war_alarm.config import get_settings
from war_alarm.db.models import Incident
from war_alarm.db.session import create_session_factory
from war_alarm.domain.keys import ensure_utc, utc_now
from war_alarm.notifier.base import sanitize_error_message

logger = logging.getLogger("war_alarm.cli")


def mark_stale_incidents(
    session: Session,
    *,
    max_age_hours: int = 72,
    apply: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Identify and optionally mark existing incidents as stale or missing published timestamp (T13).

    Rules:
    1. `event_time IS NULL`:
       - `map_eligible` -> False
       - `map_exclusion_reason` -> "published_at_missing"
    2. `event_time < (now - max_age_hours)`:
       - `map_eligible` -> False
       - `map_exclusion_reason` -> "stale_article"

    Idempotent:
    - Incidents that already have `map_eligible == False` and matching exclusion reason are ignored.
    - Repeated execution produces zero further updates once applied.
    - Dry-run by default unless `apply=True`.
    """
    now_utc = ensure_utc(now) if now else utc_now()
    assert now_utc is not None
    cutoff_utc = now_utc - timedelta(hours=max_age_hours)

    # 1. Missing event time candidates: event_time is None and not already marked
    stmt_missing = (
        select(Incident)
        .where(
            Incident.event_time.is_(None),
            or_(
                Incident.map_eligible.is_(True),
                Incident.map_exclusion_reason != "published_at_missing",
                Incident.map_exclusion_reason.is_(None),
            ),
        )
        .order_by(Incident.id.asc())
    )
    missing_targets = list(session.scalars(stmt_missing).all())

    # 2. Stale event time candidates: event_time < cutoff_utc and not already marked
    stmt_stale = (
        select(Incident)
        .where(
            Incident.event_time.is_not(None),
            Incident.event_time < cutoff_utc,
            or_(
                Incident.map_eligible.is_(True),
                Incident.map_exclusion_reason != "stale_article",
                Incident.map_exclusion_reason.is_(None),
            ),
        )
        .order_by(Incident.id.asc())
    )
    stale_targets = list(session.scalars(stmt_stale).all())

    sample_missing = [
        {
            "id": inc.id,
            "title": inc.representative_title,
            "event_time": None,
            "prev_eligible": inc.map_eligible,
            "prev_reason": inc.map_exclusion_reason,
            "new_reason": "published_at_missing",
        }
        for inc in missing_targets[:5]
    ]

    sample_stale = [
        {
            "id": inc.id,
            "title": inc.representative_title,
            "event_time": inc.event_time.isoformat() if inc.event_time else None,
            "prev_eligible": inc.map_eligible,
            "prev_reason": inc.map_exclusion_reason,
            "new_reason": "stale_article",
        }
        for inc in stale_targets[:5]
    ]

    updated_count = 0
    if apply:
        for inc in missing_targets:
            inc.map_eligible = False
            inc.map_exclusion_reason = "published_at_missing"
            inc.updated_at = now_utc
            updated_count += 1

        for inc in stale_targets:
            inc.map_eligible = False
            inc.map_exclusion_reason = "stale_article"
            inc.updated_at = now_utc
            updated_count += 1

        session.flush()

    return {
        "apply": apply,
        "max_age_hours": max_age_hours,
        "cutoff_utc": cutoff_utc.isoformat(),
        "missing_count": len(missing_targets),
        "stale_count": len(stale_targets),
        "total_targets": len(missing_targets) + len(stale_targets),
        "updated_count": updated_count,
        "sample_missing": sample_missing,
        "sample_stale": sample_stale,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="war-alarm",
        description="WAR-ALARM OSINT Crisis Management CLI",
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    incidents_parser = subparsers.add_parser("incidents", help="Incident operations")
    incidents_sub = incidents_parser.add_subparsers(dest="incident_command", required=True)

    mark_stale_cmd = incidents_sub.add_parser(
        "mark-stale",
        help="Mark stale or missing-pubdate incidents to exclude them from map marking",
    )
    mark_stale_cmd.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Apply modifications to the database (defaults to dry-run mode)",
    )
    mark_stale_cmd.add_argument(
        "--max-age-hours",
        type=int,
        default=None,
        help="Threshold age in hours (defaults to WAR_ALARM_MAX_ARTICLE_AGE_HOURS, standard 72h)",
    )

    backup_parser = subparsers.add_parser("backup", help="Encrypted backup and SFTP DR operations")
    backup_sub = backup_parser.add_subparsers(dest="backup_command", required=True)

    fetch_sftp_cmd = backup_sub.add_parser(
        "fetch-sftp",
        help="Download and verify a staged backup set from remote SFTP /restore directory",
    )
    fetch_sftp_cmd.add_argument(
        "--remote-root",
        default="/restore",
        help="Remote SFTP directory containing staged backup sets (default: /restore)",
    )
    fetch_sftp_cmd.add_argument(
        "--backup-id",
        required=True,
        help="Strict backup identifier (war_alarm_YYYYMMDDTHHMMSSZ_<8hex>)",
    )
    fetch_sftp_cmd.add_argument(
        "--backup-dir",
        type=Path,
        default=None,
        help="Local destination directory (defaults to WAR_ALARM_BACKUP_DIR)",
    )
    fetch_sftp_cmd.add_argument(
        "--restore-drill",
        action="store_true",
        default=False,
        help="Immediately run DisasterRecoveryRestorer verification after SFTP fetch",
    )
    fetch_sftp_cmd.add_argument(
        "--target-database-url",
        default=None,
        help="Explicit restore target database URL (implies running DisasterRecoveryRestorer)",
    )
    fetch_sftp_cmd.add_argument(
        "--allow-destructive-restore",
        action="store_true",
        default=False,
        help="Explicit opt-in required if target DB is not an isolated drill instance",
    )
    fetch_sftp_cmd.add_argument(
        "--keep-drill-db",
        action="store_true",
        default=False,
        help="Retain ephemeral drill DB after verification",
    )

    return parser


def _json_default(obj: Any) -> str:
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, datetime):
        return obj.isoformat()
    return str(obj)


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.subcommand == "incidents" and args.incident_command == "mark-stale":
        settings = get_settings()
        max_age_hours = (
            args.max_age_hours
            if args.max_age_hours is not None
            else settings.max_article_age_hours
        )

        session_factory = create_session_factory(settings.database_url)
        with session_factory() as session:
            try:
                res = mark_stale_incidents(
                    session,
                    max_age_hours=max_age_hours,
                    apply=args.apply,
                )
                if args.apply:
                    session.commit()
                    print(
                        f"[APPLIED] Successfully updated {res['updated_count']} incidents "
                        f"(stale: {res['stale_count']}, missing: {res['missing_count']}, "
                        f"cutoff: {res['cutoff_utc']})."
                    )
                else:
                    session.rollback()
                    print(
                        f"[DRY-RUN] Found {res['total_targets']} eligible incidents to mark "
                        f"(stale: {res['stale_count']}, missing: {res['missing_count']}, "
                        f"cutoff: {res['cutoff_utc']})."
                    )
                    if res["sample_stale"]:
                        print("Sample stale incidents:")
                        for s in res["sample_stale"]:
                            print(f"  - ID {s['id']}: '{s['title'][:60]}' (event_time: {s['event_time']})")
                    if res["sample_missing"]:
                        print("Sample missing published_at incidents:")
                        for s in res["sample_missing"]:
                            print(f"  - ID {s['id']}: '{s['title'][:60]}'")
                    print("Run with '--apply' to persist these updates to the database.")
                return 0
            except Exception as e:
                session.rollback()
                print(f"[ERROR] Failed to execute mark-stale: {e}", file=sys.stderr)
                return 1

    if args.subcommand == "backup" and args.backup_command == "fetch-sftp":
        settings = get_settings()
        try:
            service = BackupService(settings=settings)
            result = service.fetch_sftp(
                args.backup_id,
                remote_root=args.remote_root,
                backup_dir=args.backup_dir,
                run_drill=bool(args.restore_drill),
                target_database_url=args.target_database_url,
                allow_destructive_restore=bool(args.allow_destructive_restore),
                drop_after_drill=not bool(args.keep_drill_db),
            )
            print(json.dumps(result, indent=2, default=_json_default))
            return 0
        except Exception as e:
            clean = sanitize_error_message(str(e))
            print(f"[ERROR] Failed to execute backup fetch-sftp: {clean}", file=sys.stderr)
            return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())

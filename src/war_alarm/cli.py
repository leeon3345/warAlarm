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
from war_alarm.db.models import AlertOutbox, Incident
from war_alarm.db.repositories import (
    backfill_missing_ai_classifications,
    recalculate_map_eligibility,
    requeue_dead_letter_alert,
)
from war_alarm.db.session import create_session_factory
from war_alarm.domain.coordinates import KOREA_THEATER_GAZETTEER
from war_alarm.domain.enums import AlertOutboxStatus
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


def recalculate_map_incidents(
    session: Session,
    *,
    apply: bool = False,
    use_llm: bool = False,
    classifier_chain: Any | None = None,
) -> dict[str, Any]:
    """Re-evaluate map eligibility and exclusion reasons across existing incidents (Task S-07, T14-3)."""
    owned_chain: Any | None = None
    resolved_chain = classifier_chain
    max_age_hours: int | None = None

    if use_llm or resolved_chain is not None:
        settings = get_settings()
        max_age_hours = getattr(settings, "max_article_age_hours", None)
        if use_llm and resolved_chain is None:
            from war_alarm.pipeline.classifier import build_classifier_chain_from_settings

            owned_chain = build_classifier_chain_from_settings(
                settings.model_copy(update={"llm_enabled": True})
            )
            if owned_chain is None:
                raise ValueError("WAR_ALARM_GEMINI_API_KEY is required when using --use-llm")
            resolved_chain = owned_chain

    try:
        stats = recalculate_map_eligibility(
            session,
            classifier_chain=resolved_chain,
            max_article_age_hours=max_age_hours,
        )
    finally:
        if owned_chain is not None:
            owned_chain.close()

    out: dict[str, Any] = {
        "apply": apply,
        "total": stats["total"],
        "map_eligible": stats["map_eligible"],
        "map_excluded": stats["map_excluded"],
    }
    if resolved_chain is not None:
        out["use_llm"] = True
        out["ai_classified"] = stats.get("ai_classified", 0)
    return out


def backfill_ai_incidents(
    session: Session,
    *,
    hours: int = 168,
    limit: int = 100,
    include_low_priority: bool = False,
    apply: bool = False,
    classifier_chain: Any | None = None,
) -> dict[str, Any]:
    """Backfill missing `ai_classification` records within `hours` using Priority-1 dual-check routing (T18 Step 2)."""
    owned_chain: Any | None = None
    resolved_chain = classifier_chain

    if apply and resolved_chain is None:
        settings = get_settings()
        from war_alarm.pipeline.classifier import build_classifier_chain_from_settings

        owned_chain = build_classifier_chain_from_settings(
            settings.model_copy(update={"llm_enabled": True})
        )
        if owned_chain is None:
            raise ValueError("WAR_ALARM_GEMINI_API_KEY is required when running backfill-ai --apply")
        resolved_chain = owned_chain

    try:
        stats = backfill_missing_ai_classifications(
            session,
            hours=hours,
            limit=limit,
            include_low_priority=include_low_priority,
            classifier_chain=resolved_chain,
        )
    finally:
        if owned_chain is not None:
            owned_chain.close()

    return {
        "apply": apply,
        **stats,
    }


def consolidate_incidents(
    session: Session,
    *,
    hours: int = 72,
    max_incidents: int = 500,
    window_hours: int = 24,
    apply: bool = False,
) -> dict[str, Any]:
    """Plan (or perform) duplicate-incident consolidation; the caller commits on `apply` and rolls back otherwise (T19)."""
    from war_alarm.db.repositories import consolidate_duplicate_incidents

    stats = consolidate_duplicate_incidents(
        session,
        window_hours=window_hours,
        since_hours=hours,
        max_incidents=max_incidents,
    )
    return {"apply": apply, **stats}


def recheck_corrections(
    session: Session,
    *,
    hours: int = 72,
    apply: bool = False,
) -> dict[str, Any]:
    """Re-judge recent incidents with the current correction patterns; links only, no new outbox rows (T20 Step 2)."""
    from war_alarm.db.repositories import recheck_correction_links

    return recheck_correction_links(session, hours=hours, apply=apply)


def requeue_dead_letter_alerts(
    session: Session,
    *,
    outbox_id: int | None = None,
    requeue_all: bool = False,
) -> dict[str, Any]:
    """Re-queue either a specific dead-letter alert or all dead-letter alerts (Task S-07)."""
    if outbox_id is not None and requeue_all:
        raise ValueError("Specify either outbox_id or requeue_all, not both")
    if outbox_id is None and not requeue_all:
        raise ValueError("Must specify either outbox_id or requeue_all")

    if outbox_id is not None:
        requeue_dead_letter_alert(session, outbox_id=outbox_id)
        return {"requeued_count": 1, "requeued_ids": [outbox_id]}

    dead_ids = list(
        session.scalars(
            select(AlertOutbox.id)
            .where(AlertOutbox.status == AlertOutboxStatus.DEAD_LETTER)
            .order_by(AlertOutbox.id.asc())
        ).all()
    )
    for oid in dead_ids:
        requeue_dead_letter_alert(session, outbox_id=oid)
    return {"requeued_count": len(dead_ids), "requeued_ids": dead_ids}


def audit_gazetteer_entries(
    *,
    needs_review_only: bool = False,
    verification_path: Path | None = None,
) -> dict[str, Any]:
    """Inspect KOREA_THEATER_GAZETTEER provenance, precision, and review state offline (Task S-05)."""
    resolved_path = verification_path
    if resolved_path is None:
        cwd_candidate = Path("scripts/output/gazetteer_wikidata_verification.json")
        if cwd_candidate.exists():
            resolved_path = cwd_candidate
        else:
            repo_candidate = (
                Path(__file__).resolve().parents[2]
                / "scripts"
                / "output"
                / "gazetteer_wikidata_verification.json"
            )
            resolved_path = repo_candidate

    verification_rows: dict[str, dict[str, Any]] = {}
    if resolved_path is not None and resolved_path.exists():
        raw_report = json.loads(resolved_path.read_text(encoding="utf-8"))
        for row in raw_report.get("results", []):
            name = row.get("name")
            if isinstance(name, str):
                verification_rows[name] = row

    total_entries = len(KOREA_THEATER_GAZETTEER)
    needs_review_count = 0
    by_precision: dict[str, int] = {"exact": 0, "representative": 0, "area": 0}
    by_source_kind: dict[str, int] = {
        "official_gazetteer": 0,
        "wikidata": 0,
        "unverified": 0,
        "other": 0,
    }
    items: list[dict[str, Any]] = []

    for name, entry in KOREA_THEATER_GAZETTEER.items():
        by_precision[entry.precision] = by_precision.get(entry.precision, 0) + 1

        if entry.source == "official_gazetteer":
            source_kind = "official_gazetteer"
        elif entry.source.startswith("wikidata/"):
            source_kind = "wikidata"
        elif entry.source == "unverified":
            source_kind = "unverified"
        else:
            source_kind = "other"
        by_source_kind[source_kind] += 1

        if entry.needs_review:
            needs_review_count += 1

        if needs_review_only and not (entry.needs_review or entry.precision == "area"):
            continue

        item: dict[str, Any] = {
            "name": name,
            "type": entry.type,
            "precision": entry.precision,
            "lat": entry.latitude,
            "lon": entry.longitude,
            "needs_review": entry.needs_review,
            "source": entry.source,
            "approved_en_labels": list(entry.approved_en_labels),
        }
        wrow = verification_rows.get(name)
        if wrow is not None:
            item["wikidata_verdict"] = wrow.get("verdict")
            item["distance_km"] = wrow.get("distance_km")
            item["reason"] = wrow.get("reason")
        items.append(item)

    return {
        "total_entries": total_entries,
        "needs_review_count": needs_review_count,
        "verified_count": total_entries - needs_review_count,
        "by_precision": by_precision,
        "by_source_kind": by_source_kind,
        "items": items,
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

    recalc_cmd = incidents_sub.add_parser(
        "recalculate-map",
        help="Re-evaluate incident_type, region, and map_eligible across existing incidents",
    )
    recalc_cmd.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Apply modifications to the database (defaults to dry-run mode)",
    )
    recalc_cmd.add_argument(
        "--use-llm",
        action="store_true",
        default=False,
        help=(
            "Run batch LLM semantic re-classification before recalculating map eligibility "
            "(requires WAR_ALARM_GEMINI_API_KEY). Note: even in default dry-run mode (where DB writes "
            "roll back), --use-llm issues live external Gemini API requests and writes to the local LLM cache."
        ),
    )

    backfill_ai_cmd = incidents_sub.add_parser(
        "backfill-ai",
        help="Retroactively run AI dual-check on recent unverified (ai_classification IS NULL) priority records",
    )
    backfill_ai_cmd.add_argument(
        "--hours",
        type=int,
        default=168,
        help="Lookback window in hours (default: 168 = 7 days)",
    )
    backfill_ai_cmd.add_argument(
        "--limit",
        type=int,
        default=100,
        help="Maximum number of priority candidates to classify in one batch run (default: 100)",
    )
    backfill_ai_cmd.add_argument(
        "--include-low-priority",
        action="store_true",
        default=False,
        help="Include Priority-2 (residual caution/info) candidates after Priority-1 candidates",
    )
    backfill_ai_cmd.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Execute live LLM classification and persist updates to the database (defaults to dry-run inspection)",
    )

    consolidate_cmd = incidents_sub.add_parser(
        "consolidate",
        help="Merge fragmented duplicate incidents (recent ACTIVE incidents only; never creates alerts)",
    )
    consolidate_cmd.add_argument("--hours", type=int, default=72, help="Lookback window in hours (default: 72)")
    consolidate_cmd.add_argument(
        "--max-incidents", type=int, default=500, help="Maximum incidents examined in one pass (default: 500)"
    )
    consolidate_cmd.add_argument(
        "--window-hours", type=int, default=24, help="Maximum observation gap between mergeable incidents (default: 24)"
    )
    mode_group = consolidate_cmd.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Print the merge plan and roll everything back (this is also the default)",
    )
    mode_group.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Persist the merges (deletes the merged duplicate incidents; defaults to dry-run like the other commands)",
    )

    recheck_cmd = incidents_sub.add_parser(
        "recheck-corrections",
        help="Re-judge recent incidents against the current correction patterns and refresh correction links (no alerts)",
    )
    recheck_cmd.add_argument("--hours", type=int, default=72, help="Lookback window in hours (default: 72)")
    recheck_cmd.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Persist the correction links (defaults to dry-run, which rolls everything back)",
    )

    alerts_parser = subparsers.add_parser("alerts", help="Alert outbox operations")
    alerts_sub = alerts_parser.add_subparsers(dest="alert_command", required=True)

    requeue_cmd = alerts_sub.add_parser(
        "requeue-dead-letter",
        help=(
            "Re-queue dead-letter alert outbox jobs back to pending "
            "(CAUTION: resets attempt_count=0 and triggers immediate retry by active workers)"
        ),
        description=(
            "Re-queue quarantined dead_letter alert_outbox rows back to PENDING status. "
            "CAUTION: Re-queued rows immediately reset attempt_count=0 and next_attempt_at=NOW(), "
            "so any running notification worker will immediately resume external transmission."
        ),
    )
    requeue_target = requeue_cmd.add_mutually_exclusive_group(required=True)
    requeue_target.add_argument(
        "--id",
        type=int,
        default=None,
        help="Single AlertOutbox ID to re-queue to PENDING (resets attempt_count=0)",
    )
    requeue_target.add_argument(
        "--all",
        action="store_true",
        default=False,
        help=(
            "CAUTION: Immediately reset ALL dead_letter rows to PENDING with attempt_count=0 "
            "(active workers will immediately begin re-sending all queued alerts)"
        ),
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

    gazetteer_parser = subparsers.add_parser(
        "gazetteer",
        help="Gazetteer coordinate provenance and review inspection",
    )
    gazetteer_sub = gazetteer_parser.add_subparsers(dest="gazetteer_command", required=True)
    gazetteer_audit_cmd = gazetteer_sub.add_parser(
        "audit",
        help="Inspect KOREA_THEATER_GAZETTEER precision, provenance, and needs_review entries offline",
    )
    gazetteer_audit_cmd.add_argument(
        "--needs-review-only",
        action="store_true",
        default=False,
        help="Show only entries flagged with needs_review=True or precision='area'",
    )
    gazetteer_audit_cmd.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Output audit report as JSON",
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

    if args.subcommand == "incidents" and args.incident_command == "recalculate-map":
        settings = get_settings()
        session_factory = create_session_factory(settings.database_url)
        with session_factory() as session:
            try:
                res = recalculate_map_incidents(
                    session,
                    apply=bool(args.apply),
                    use_llm=bool(args.use_llm),
                )
                ai_note = (
                    f", ai_classified: {res['ai_classified']}"
                    if "ai_classified" in res
                    else ""
                )
                if args.apply:
                    session.commit()
                    print(
                        f"[APPLIED] Recalculated {res['total']} incidents "
                        f"(map_eligible: {res['map_eligible']}, map_excluded: {res['map_excluded']}{ai_note})."
                    )
                else:
                    session.rollback()
                    print(
                        f"[DRY-RUN] Would recalculate {res['total']} incidents "
                        f"(map_eligible: {res['map_eligible']}, map_excluded: {res['map_excluded']}{ai_note})."
                    )
                    if args.use_llm:
                        print(
                            "Note: DB changes were rolled back in dry-run mode, but external LLM API "
                            "requests and local cache writes are not rolled back."
                        )
                    print("Run with '--apply' to persist these updates to the database.")
                return 0
            except Exception as e:
                session.rollback()
                print(
                    f"[ERROR] Failed to execute recalculate-map: {sanitize_error_message(str(e))}",
                    file=sys.stderr,
                )
                return 1

    if args.subcommand == "incidents" and args.incident_command == "consolidate":
        settings = get_settings()
        session_factory = create_session_factory(settings.database_url)
        with session_factory() as session:
            try:
                res = consolidate_incidents(
                    session,
                    hours=int(args.hours),
                    max_incidents=int(args.max_incidents),
                    window_hours=int(args.window_hours),
                    apply=bool(args.apply),
                )
                header = (
                    f"scanned {res['scanned']} incidents, merges {res['merged_incidents']}, "
                    f"re-pointed links {res['repointed_links']}, skipped (PROCESSING outbox) {res['skipped_processing']}, "
                    f"remaining {res['remaining_incidents']}"
                )
                if args.apply:
                    session.commit()
                    print(f"[APPLIED] {header}.")
                else:
                    session.rollback()
                    print(f"[DRY-RUN] {header}.")
                for item in res["plan"]:
                    print(
                        f"  - #{item['merged_id']} -> #{item['into_id']} [{item['incident_type']}/{item['region'] or '-'}] "
                        f"'{(item['title'] or '')[:50]}' (links {item['links']}, alerts {item['alerts']})"
                    )
                if not args.apply:
                    print("Nothing was changed. Run with '--apply' to persist these merges.")
                return 0
            except Exception as e:
                session.rollback()
                print(
                    f"[ERROR] Failed to execute consolidate: {sanitize_error_message(str(e))}",
                    file=sys.stderr,
                )
                return 1

    if args.subcommand == "incidents" and args.incident_command == "recheck-corrections":
        settings = get_settings()
        session_factory = create_session_factory(settings.database_url)
        with session_factory() as session:
            try:
                res = recheck_corrections(session, hours=int(args.hours), apply=bool(args.apply))
                header = (
                    f"scanned {res['scanned_incidents']} incidents, correction incidents {len(res['correction_incidents'])}, "
                    f"newly corrected {res['newly_corrected_ids']}, already corrected {res['already_corrected_ids']}, "
                    f"relabeled {res['relabeled_ids']}, mixed {len(res['mixed_incidents'])}, unmatched {res['unmatched']}"
                )
                if args.apply:
                    session.commit()
                    print(f"[APPLIED] {header}.")
                else:
                    session.rollback()
                    print(f"[DRY-RUN] {header}.")
                print(
                    "  kinds: "
                    f"alert_misfire (alerts NOT suppressed) {res['by_kind']['alert_misfire']}, "
                    f"incident_denial (alerts suppressed) {res['by_kind']['incident_denial']}"
                )
                for item in res["correction_incidents"]:
                    print(
                        f"  - #{item['incident_id']} ({item['previous_report_kind']} -> correction, {item['correction_kind']}) "
                        f"'{(item['title'] or '')[:50]}' corrects {item['target_incident_ids'] or 'nothing found'}"
                    )
                for item in res["mixed_incidents"]:
                    print(f"  - #{item['incident_id']} (correction merged in) '{(item['title'] or '')[:50]}'")
                if not args.apply:
                    print("Nothing was changed. Run with '--apply' to persist these correction links.")
                return 0
            except Exception as e:
                session.rollback()
                print(
                    f"[ERROR] Failed to execute recheck-corrections: {sanitize_error_message(str(e))}",
                    file=sys.stderr,
                )
                return 1

    if args.subcommand == "incidents" and args.incident_command == "backfill-ai":
        settings = get_settings()
        session_factory = create_session_factory(settings.database_url)
        with session_factory() as session:
            try:
                res = backfill_ai_incidents(
                    session,
                    hours=int(args.hours),
                    limit=int(args.limit),
                    include_low_priority=bool(args.include_low_priority),
                    apply=bool(args.apply),
                )
                if args.apply:
                    session.commit()
                    print(
                        f"[APPLIED] Backfilled AI classification for {res['ai_classified']}/{res['selected_count']} "
                        f"priority records (scanned: {res['scanned_records']}, unverified: {res['unverified_records']}, "
                        f"skipped_prefilter: {res['skipped_prefilter']}, P1: {res['priority_1_candidates']}, "
                        f"P2: {res['priority_2_candidates']})."
                    )
                else:
                    session.rollback()
                    print(
                        f"[DRY-RUN] Scanned {res['scanned_records']} records in last {res['hours']}h "
                        f"(unverified: {res['unverified_records']}, skipped_prefilter: {res['skipped_prefilter']}, "
                        f"P1: {res['priority_1_candidates']}, P2: {res['priority_2_candidates']}, "
                        f"selected: {res['selected_count']})."
                    )
                    if res["sample_priority_1"]:
                        print("Sample Priority-1 candidates for AI backfill:")
                        for item in res["sample_priority_1"]:
                            print(f"  - ID {item['id']} [{item['incident_type']}]: '{item['title']}'")
                    print("Run with '--apply' to classify via LLM and persist updates.")
                return 0
            except Exception as e:
                session.rollback()
                print(
                    f"[ERROR] Failed to execute backfill-ai: {sanitize_error_message(str(e))}",
                    file=sys.stderr,
                )
                return 1

    if args.subcommand == "alerts" and args.alert_command == "requeue-dead-letter":
        settings = get_settings()
        session_factory = create_session_factory(settings.database_url)
        with session_factory() as session:
            try:
                res = requeue_dead_letter_alerts(
                    session,
                    outbox_id=args.id,
                    requeue_all=bool(args.all),
                )
                session.commit()
                print(
                    f"[APPLIED] Requeued {res['requeued_count']} dead-letter alert(s): "
                    f"{res['requeued_ids']}"
                )
                return 0
            except Exception as e:
                session.rollback()
                print(
                    f"[ERROR] Failed to execute requeue-dead-letter: {sanitize_error_message(str(e))}",
                    file=sys.stderr,
                )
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

    if args.subcommand == "gazetteer" and args.gazetteer_command == "audit":
        try:
            report = audit_gazetteer_entries(
                needs_review_only=bool(args.needs_review_only),
            )
            if args.json:
                print(json.dumps(report, ensure_ascii=False, indent=2, default=_json_default))
            else:
                print(
                    f"[GAZETTEER AUDIT] Total: {report['total_entries']}, "
                    f"No-Review-Flag: {report['verified_count']}, "
                    f"Needs Review: {report['needs_review_count']}"
                )
                print(
                    f"  Precision: {report['by_precision']} | "
                    f"Source kinds: {report['by_source_kind']}"
                )
                for item in report["items"]:
                    flag = (
                        "NEEDS_REVIEW"
                        if item["needs_review"]
                        else ("AREA" if item["precision"] == "area" else "OK")
                    )
                    details = (
                        f" verdict={item['wikidata_verdict']} dist_km={item['distance_km']}"
                        if "wikidata_verdict" in item
                        else ""
                    )
                    print(
                        f"  - [{flag}] {item['name']} ({item['type']}, {item['precision']}) "
                        f"@ ({item['lat']}, {item['lon']}) source={item['source']}{details}"
                    )
            return 0
        except Exception as e:
            clean = sanitize_error_message(str(e))
            print(f"[ERROR] Failed to execute gazetteer audit: {clean}", file=sys.stderr)
            return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())

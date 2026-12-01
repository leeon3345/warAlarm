"""Restore the newest backup into the drill cluster, compare row counts with the live database, then drop the drill DB.

Runs INSIDE the orchestrator container (it needs the backup keyring, pg tools and the isolated drill DB settings):

    docker compose exec -T -e WAR_ALARM_OPERATIONAL_CLUSTER_SYSTEM_IDENTIFIER=... \
        -e WAR_ALARM_RESTORE_DRILL_EXPECTED_CLUSTER_ID=... orchestrator python - < deploy/ncp/web02-data/scripts/drill_rowcount.py

It only calls the public restore API (src/ is not modified) with ``drop_after_drill=False`` so the restored copy can be
counted, and then drops the copy with the restorer's own ownership-verified drop. The isolation guards (separate
cluster, system identifiers, war_alarm_drill_ name) are the same as for ``--job restore_drill``.

Row counts: the live database keeps receiving rows after the backup, so "restored <= live" is the expected relation and
the difference is the number of rows written since the backup. A restored table with MORE rows than the live one (or a
table missing from the restore) is reported as a mismatch and the exit code is 1.

Output: key=value lines for scripts (RESTORED_BACKUP_ID, BACKUP_CREATED_AT_UTC, DRILL_STARTED_AT_UTC,
DRILL_FINISHED_AT_UTC, RESTORE_SECONDS, ROWCOUNT_RESULT) followed by a Markdown table.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine, text

from war_alarm.backup.restorer import DisasterRecoveryRestorer
from war_alarm.backup.service import BackupService
from war_alarm.config import get_settings


def _count_tables(url: str) -> dict[str, int]:
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            names = [
                r[0]
                for r in conn.execute(
                    text(
                        "SELECT table_name FROM information_schema.tables "
                        "WHERE table_schema = 'public' AND table_type = 'BASE TABLE' ORDER BY table_name"
                    )
                )
            ]
            quote = engine.dialect.identifier_preparer.quote
            return {n: int(conn.execute(text(f"SELECT count(*) FROM public.{quote(n)}")).scalar() or 0) for n in names}
    finally:
        engine.dispose()


def main() -> int:
    settings = get_settings()
    service = BackupService(settings)
    latest_path = Path(settings.backup_dir) / "backup_latest.json"
    latest = json.loads(latest_path.read_text(encoding="utf-8"))
    backup_id = latest["backup_id"]
    created_at = latest.get("created_at_utc", "")

    restorer = DisasterRecoveryRestorer(
        drill_database_url=settings.restore_drill_database_url,
        operational_database_url=settings.database_url,
        protected_database_urls=(settings.test_database_url,),
        drill_admin_url=settings.restore_drill_admin_url,
        expected_drill_cluster_id=settings.restore_drill_expected_cluster_id,
        operational_cluster_id=settings.operational_cluster_system_identifier,
        optional_guc_marker=settings.restore_drill_required_role,
        keyring_manager=service.keyring_manager,
        timeout_sec=settings.backup_timeout_sec,
    )

    started = datetime.now(timezone.utc)
    report = restorer.restore_and_verify(
        backup_id=backup_id,
        backup_dir=Path(settings.backup_dir),
        allow_destructive_restore=True,
        drop_after_drill=False,
    )
    finished = datetime.now(timezone.utc)
    admin_url = settings.restore_drill_admin_url
    restored: dict[str, int] = {}
    try:
        restored = _count_tables(settings.restore_drill_database_url)
    finally:
        if admin_url:
            restorer._drop_ephemeral_db(admin_url, report.target_database)  # noqa: SLF001 - ownership-verified drop
    live_after = _count_tables(settings.database_url)

    rows: list[tuple[str, int, int, int, str]] = []
    ok = report.status == "success"
    for name in sorted(set(live_after) | set(restored)):
        r = restored.get(name)
        hi = live_after.get(name)
        if r is None or hi is None:
            rows.append((name, r if r is not None else -1, hi if hi is not None else -1, 0, "MISSING"))
            ok = False
            continue
        delta = hi - r
        verdict = "OK" if 0 <= r <= hi else "MISMATCH"
        if verdict != "OK":
            ok = False
        rows.append((name, r, hi, delta, verdict))

    print(f"RESTORED_BACKUP_ID={backup_id}")
    print(f"BACKUP_CREATED_AT_UTC={created_at}")
    print(f"DRILL_STARTED_AT_UTC={started.isoformat()}")
    print(f"DRILL_FINISHED_AT_UTC={finished.isoformat()}")
    print(f"RESTORE_SECONDS={(finished - started).total_seconds():.3f}")
    print(f"DRILL_STATUS={report.status} (ciphertext={report.ciphertext_verified}, plaintext={report.plaintext_verified}, "
          f"schema={report.schema_verified}, tables={report.tables_verified}, sequences={report.sequences_verified}, "
          f"alembic={report.alembic_version})")
    print(f"ROWCOUNT_RESULT={'PASS' if ok else 'FAIL'}")
    print()
    print("| table | restored | live (after) | written since backup | verdict |")
    print("| :--- | ---: | ---: | ---: | :--- |")
    for name, r, hi, delta, verdict in rows:
        print(f"| {name} | {r} | {hi} | {delta} | {verdict} |")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

"""B''-5 measurement: IncidentLinker units vs crisis-map cluster units on the Yonhap-83 fixture.

``demo.db`` holds 2 incidents and 0 source_records, so it cannot be used for this analysis.
This script instead replays the real pipeline over ``tests/fixtures/yonhap_northkorea_83.xml``:

    RSS fixture -> RecordNormalizer -> IncidentLinker (write time, persisted)
                -> EventClusterer   (read time, in-memory, via list_active_map_incidents)

into a throwaway SQLite database, and then reports where the two groupings disagree.

This is a measurement/report script only - it changes no production behaviour (B''-5 is
design-only until the proposal is approved).

Usage:
    .venv/bin/python scripts/analyze_linker_vs_cluster.py
    .venv/bin/python scripts/analyze_linker_vs_cluster.py --db-path /tmp/b5.sqlite3 --keep-db
"""

from __future__ import annotations

from typing import Any

import argparse
from collections import defaultdict
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import xml.etree.ElementTree as ET

from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.orm import Session, sessionmaker

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from war_alarm.db.base import Base  # noqa: E402
from war_alarm.db.models import Incident, Source, SourceRecord  # noqa: E402
from war_alarm.db.repositories import (  # noqa: E402
    create_incident_with_link,
    fetch_open_incidents_in_window,
    link_record_to_incident,
    query_clustered_map_incidents_and_unlocated,
)
from war_alarm.domain.enums import (  # noqa: E402
    NormalizationStatus,
    ParserType,
    RecordProcessingStatus,
    SeverityLevel,
    SourceType,
)
from war_alarm.engine.base import LinkDecision  # noqa: E402
from war_alarm.engine.linker import IncidentLinker  # noqa: E402
from war_alarm.config import get_settings  # noqa: E402
from war_alarm.pipeline.normalizer import RecordNormalizer  # noqa: E402

FIXTURE = REPO_ROOT / "tests" / "fixtures" / "yonhap_northkorea_83.xml"
SOURCE_ID = "kr-yonhap-nk-rss"


def _sqlite_engine(db_path: Path):
    """SQLite engine with BigInteger PKs mapped to Integer so autoincrement works."""
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(col.type, "_variant_mapping", {}):
                col.type = col.type.with_variant(Integer, "sqlite")
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    return engine


def load_fixture_candidates() -> list[tuple[int, Any]]:  # noqa: ANN401 - local alias
    """Normalize every fixture item; returns (1-based item number, candidate) in feed order."""
    root = ET.fromstring(FIXTURE.read_text(encoding="utf-8"))
    normalizer = RecordNormalizer()
    out = []
    for idx, item in enumerate(root.findall(".//item"), start=1):
        pub_str = (item.findtext("pubDate") or "").strip()
        try:
            pub_dt = parsedate_to_datetime(pub_str).astimezone(timezone.utc)
        except Exception:
            pub_dt = datetime(2026, 11, 7, 12, 0, tzinfo=timezone.utc)
        raw = SimpleNamespace(
            id=idx,
            source_id=SOURCE_ID,
            title=(item.findtext("title") or "").strip(),
            body_or_summary=(item.findtext("description") or "").strip(),
            published_at=pub_dt,
            observed_at=pub_dt,
            event_time=pub_dt,
            url=(item.findtext("link") or "").strip(),
        )
        out.append((idx, normalizer.normalize(raw, now=pub_dt)))
    return out


def replay_pipeline(session: Session) -> tuple[dict[int, int], dict[int, int]]:
    """Insert all 83 fixture records through the real linker.

    Returns:
        (item_no -> incident_id, source_record_db_id -> item_no)
    """
    settings = get_settings()
    linker = IncidentLinker(
        window_hours=settings.incident_link_window_hours,
        merge_threshold=settings.incident_merge_threshold,
    )
    candidates = load_fixture_candidates()
    earliest = min(cand.observed_at for _idx, cand in candidates)

    session.add(
        Source(
            id=SOURCE_ID,
            name="연합뉴스 북한",
            url="https://www.yna.co.kr/rss/northkorea.xml",
            source_type=SourceType.OFFICIAL_FEED,
            parser_type=ParserType.RSS_ATOM,
            poll_interval_seconds=300,
            is_enabled=True,
            is_official=False,
            created_at=earliest,
        )
    )
    session.flush()

    item_to_incident: dict[int, int] = {}
    record_to_item: dict[int, int] = {}

    # Chronological replay, which is how the live worker sees the feed.
    for item_no, cand in sorted(candidates, key=lambda pair: (pair[1].observed_at, pair[0])):
        record = SourceRecord(
            source_id=SOURCE_ID,
            external_id=f"yonhap-83-{item_no:03d}",
            url=cand.url or f"https://example.invalid/{item_no}",
            title=cand.title,
            body_or_summary=cand.summary,
            published_at=cand.published_at,
            observed_at=cand.observed_at,
            dedupe_key=f"dedupe-yonhap-83-{item_no:03d}",
            normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED,
        )
        session.add(record)
        session.flush()
        record_to_item[record.id] = item_no

        open_incidents = fetch_open_incidents_in_window(
            session,
            observed_at=cand.observed_at,
            event_time=cand.event_time,
            window_hours=linker.window_hours,
        )
        result = linker.evaluate_linking(cand, open_incidents, now=cand.observed_at)
        if result.decision == LinkDecision.MERGE and result.target_incident_id is not None:
            incident, _link = link_record_to_incident(
                session,
                incident_id=result.target_incident_id,
                candidate=cand,
                link_reason=result.link_reason,
                source_record_id=record.id,
                now=cand.observed_at,
            )
        else:
            incident, _link = create_incident_with_link(
                session,
                candidate=cand,
                link_reason=result.link_reason,
                source_record_id=record.id,
                now=cand.observed_at,
            )
        session.flush()
        item_to_incident[item_no] = incident.id

    session.commit()
    return item_to_incident, record_to_item


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-path", default=None, help="Temporary SQLite path (default: a temp file).")
    parser.add_argument("--keep-db", action="store_true", help="Do not delete the temporary database.")
    args = parser.parse_args()

    tmp_dir = None
    if args.db_path:
        db_path = Path(args.db_path)
    else:
        tmp_dir = tempfile.mkdtemp(prefix="warAlarm-b5-")
        db_path = Path(tmp_dir) / "b_double_prime_5.sqlite3"

    engine = _sqlite_engine(db_path)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    with factory() as session:
        item_to_incident, _record_to_item = replay_pipeline(session)

    with factory() as session:
        incidents = {inc.id: inc for inc in session.query(Incident).all()}
        located, unlocated = query_clustered_map_incidents_and_unlocated(
            session,
            severities=list(SeverityLevel),
            include_resolved=True,
            now=datetime(2026, 11, 8, 0, 0, tzinfo=timezone.utc),
            since_utc=datetime(2026, 10, 20, 0, 0, tzinfo=timezone.utc),
        )

    incident_to_items: dict[int, list[int]] = defaultdict(list)
    for item_no, inc_id in item_to_incident.items():
        incident_to_items[inc_id].append(item_no)
    for items in incident_to_items.values():
        items.sort()

    print("=" * 96)
    print("1. Write-time grouping: IncidentLinker on the 83-article fixture")
    print("=" * 96)
    print(f"  - SQLite DB: {db_path}")
    print(f"  - source_records: 83   incidents: {len(incidents)}")
    multi = {k: v for k, v in incident_to_items.items() if len(v) > 1}
    print(f"  - Incidents holding more than one article: {len(multi)}")
    for inc_id, items in sorted(multi.items()):
        inc = incidents[inc_id]
        print(
            f"    * Incident {inc_id}: items={['#%d' % i for i in items]} | type={inc.incident_type} | "
            f"region={inc.region} | map_eligible={inc.map_eligible} | {inc.representative_title}"
        )

    print()
    print("=" * 96)
    print("2. Read-time grouping: EventClusterer via query_clustered_map_incidents_and_unlocated")
    print("=" * 96)
    print(f"  - located map clusters: {len(located)}   unlocated event clusters: {len(unlocated)}")
    cluster_rows = [("located", rec) for rec in located] + [("unlocated", rec) for rec in unlocated]
    for kind, rec in cluster_rows:
        print(
            f"    * [{kind}] cluster anchored on Incident {rec.incident_id}: region={rec.region} | "
            f"article_count={rec.article_count} | {rec.title}"
        )

    print()
    print("=" * 96)
    print("3. Divergence between the two units")
    print("=" * 96)
    # A map cluster is anchored on one Incident id but may absorb other Incidents; article_count
    # above the anchor Incident's own article count means several Incidents collapsed into it.
    collapsed = []
    for kind, rec in cluster_rows:
        anchor_items = incident_to_items.get(rec.incident_id, [])
        if rec.article_count > len(anchor_items):
            collapsed.append((kind, rec, anchor_items))
    print(f"  (A) Map clusters that merge SEVERAL linker Incidents: {len(collapsed)}")
    for kind, rec, anchor_items in collapsed:
        print(
            f"    * [{kind}] cluster {rec.incident_id}: cluster article_count={rec.article_count} "
            f"but anchor Incident holds only {len(anchor_items)} ({['#%d' % i for i in anchor_items]}) "
            f"| {rec.title}"
        )

    clustered_anchor_ids = {rec.incident_id for _kind, rec in cluster_rows}
    eligible_incidents = [inc for inc in incidents.values() if inc.map_eligible or inc.map_exclusion_reason == "location_unknown"]
    absorbed = [inc for inc in eligible_incidents if inc.id not in clustered_anchor_ids]
    print()
    print(
        f"  (B) Map-relevant Incidents that are NOT a cluster anchor (absorbed into another "
        f"cluster, so they have no marker of their own): {len(absorbed)}"
    )
    for inc in sorted(absorbed, key=lambda i: i.id):
        print(
            f"    * Incident {inc.id}: items={['#%d' % i for i in incident_to_items.get(inc.id, [])]} | "
            f"region={inc.region} | {inc.representative_title}"
        )

    print()
    print(f"  (C) Counting summary: linker Incidents={len(incidents)}, "
          f"map-relevant Incidents={len(eligible_incidents)}, map clusters={len(cluster_rows)}")
    print("      Every read of the map recomputes the clustering; nothing about it is stored, so a")
    print("      cluster has no id, no history, and cannot be referenced by an alert or an operator.")

    if tmp_dir and not args.keep_db:
        import shutil

        shutil.rmtree(tmp_dir, ignore_errors=True)
        print()
        print("  (temporary database removed; pass --keep-db to retain it)")
    return 0


if __name__ == "__main__":
    from typing import Any  # noqa: E402  (used in the load_fixture_candidates annotation)

    raise SystemExit(main())

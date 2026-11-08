"""B-3 재측정: 서로 다른 출처의 같은 사건이 IncidentLinker에서 한 Incident로 묶이는가.

배경 (직전 보고 정정)
--------------------
교차 출처 병합(`EventClusterer`)은 지도 읽기 경로에만 적용되고, 알림 판정은 `IncidentLinker`가
만든 Incident 단위로 `RuleEvaluator`가 수행한다. 따라서 지도 클러스터 병합은 R004(다중 출처
확인) 승격이나 R007(중복 보도 억제)을 일으키지 않는다. 이 스크립트는 그 전제 아래, 알림
경로에서 R004가 실제로 도달 가능한지를 실데이터로 측정한다.

측정 대상
--------
`tests/fixtures/multisource_20261108/` 의 6개 피드 스냅샷(2026-11-08 수집). 기존
`yonhap_northkorea_83.xml` 은 단일 출처이므로 교차 출처 비율을 측정할 수 없다.

    RSS 스냅샷 -> RecordNormalizer -> IncidentLinker (쓰기 시점, 영속)
                                   -> RuleEvaluator  (Incident별 3축 판정)
                                   -> EventClusterer (읽기 시점, 지도 클러스터)

측정만 수행하며 운영 동작을 바꾸지 않는다.

Usage:
    PYTHONPATH=src .venv/bin/python scripts/measure_multisource_corroboration.py
    PYTHONPATH=src .venv/bin/python scripts/measure_multisource_corroboration.py --json
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from typing import Any
import xml.etree.ElementTree as ET

from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.orm import Session, sessionmaker

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from war_alarm.collector.seed import DEFAULT_OSINT_SOURCES  # noqa: E402
from war_alarm.config import get_settings  # noqa: E402
from war_alarm.db.base import Base  # noqa: E402
from war_alarm.db.models import Source, SourceRecord  # noqa: E402
from war_alarm.db.repositories import (  # noqa: E402
    create_incident_with_link,
    fetch_open_incidents_in_window,
    link_record_to_incident,
)
from war_alarm.domain.enums import (  # noqa: E402
    NormalizationStatus,
    ParserType,
    RecordProcessingStatus,
    SourceType,
)
from war_alarm.engine.base import LinkDecision  # noqa: E402
from war_alarm.engine.evaluator import RuleEvaluator  # noqa: E402
from war_alarm.engine.linker import IncidentLinker  # noqa: E402
from war_alarm.pipeline.clustering import EventClusterer, candidate_to_cluster_member  # noqa: E402
from war_alarm.pipeline.normalizer import RecordNormalizer  # noqa: E402

FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "multisource_20261108"
SOURCE_SPECS: dict[str, dict[str, Any]] = {spec["id"]: spec for spec in DEFAULT_OSINT_SOURCES}


def _sqlite_engine(db_path: Path):
    """SQLite engine with BigInteger PKs mapped to Integer so autoincrement works."""
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(col.type, "_variant_mapping", {}):
                col.type = col.type.with_variant(Integer, "sqlite")
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    return engine


def _parse_dt(raw: str | None, fallback: datetime) -> datetime:
    if not raw:
        return fallback
    try:
        return parsedate_to_datetime(raw.strip()).astimezone(timezone.utc)
    except Exception:
        return fallback


def load_snapshot_candidates() -> list[Any]:
    """Normalize every item of every feed snapshot. Returns candidates in feed order."""
    normalizer = RecordNormalizer()
    fallback = datetime(2026, 11, 8, 9, 0, tzinfo=timezone.utc)
    out: list[Any] = []
    record_no = 0

    for path in sorted(FIXTURE_DIR.glob("*.xml")):
        source_id = path.stem
        spec = SOURCE_SPECS.get(source_id, {})
        source_obj = SimpleNamespace(
            id=source_id,
            is_official=bool(spec.get("is_official", False)),
            default_region=spec.get("default_region"),
            config_json={},
        )
        root = ET.fromstring(path.read_text(encoding="utf-8"))
        items = root.findall(".//item") or root.findall(
            ".//{http://www.w3.org/2005/Atom}entry"
        )
        for item in items:
            record_no += 1
            pub_dt = _parse_dt(item.findtext("pubDate"), fallback)
            raw = SimpleNamespace(
                id=record_no,
                source_id=source_id,
                title=(item.findtext("title") or "").strip(),
                body_or_summary=(item.findtext("description") or "").strip(),
                published_at=pub_dt,
                observed_at=pub_dt,
                event_time=pub_dt,
                url=(item.findtext("link") or "").strip(),
                is_official=bool(spec.get("is_official", False)),
            )
            cand = normalizer.normalize(raw, source=source_obj, now=pub_dt)
            out.append(cand)
    return out


def replay(session: Session, candidates: list[Any]) -> dict[int, list[Any]]:
    """Chronological linker replay. Returns incident_id -> linked candidates."""
    settings = get_settings()
    linker = IncidentLinker(
        window_hours=settings.incident_link_window_hours,
        merge_threshold=settings.incident_merge_threshold,
    )
    earliest = min(c.observed_at for c in candidates)

    for source_id in sorted({c.source_id for c in candidates}):
        spec = SOURCE_SPECS.get(source_id, {})
        session.add(
            Source(
                id=source_id,
                name=str(spec.get("name", source_id)),
                url=str(spec.get("url", f"https://example.invalid/{source_id}")),
                source_type=SourceType.RSS,
                parser_type=ParserType.RSS_ATOM,
                poll_interval_seconds=int(spec.get("poll_interval_seconds", 300)),
                is_enabled=True,
                is_official=bool(spec.get("is_official", False)),
                default_region=spec.get("default_region"),
                created_at=earliest,
            )
        )
    session.flush()

    incident_records: dict[int, list[Any]] = defaultdict(list)
    for idx, cand in enumerate(
        sorted(candidates, key=lambda c: (c.observed_at, c.record_id)), start=1
    ):
        record = SourceRecord(
            source_id=cand.source_id,
            external_id=f"{cand.source_id}-{idx:04d}",
            url=cand.url or f"https://example.invalid/{idx}",
            title=cand.title,
            body_or_summary=cand.summary,
            published_at=cand.published_at,
            observed_at=cand.observed_at,
            dedupe_key=f"dedupe-{cand.source_id}-{idx:04d}",
            normalization_status=NormalizationStatus.NORMALIZED,
            processing_status=RecordProcessingStatus.PROCESSED,
        )
        session.add(record)
        session.flush()

        open_incidents = fetch_open_incidents_in_window(
            session,
            observed_at=cand.observed_at,
            event_time=cand.event_time,
            window_hours=linker.window_hours,
        )
        result = linker.evaluate_linking(cand, open_incidents, now=cand.observed_at)
        if result.decision == LinkDecision.MERGE and result.target_incident_id is not None:
            incident, _ = link_record_to_incident(
                session,
                incident_id=result.target_incident_id,
                candidate=cand,
                link_reason=result.link_reason,
                source_record_id=record.id,
                now=cand.observed_at,
            )
        else:
            incident, _ = create_incident_with_link(
                session,
                candidate=cand,
                link_reason=result.link_reason,
                source_record_id=record.id,
                now=cand.observed_at,
            )
        session.flush()
        incident_records[incident.id].append(cand)

    session.commit()
    return dict(incident_records)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-path", type=Path, default=None)
    parser.add_argument("--json", action="store_true", help="Emit machine-readable summary only")
    args = parser.parse_args()

    candidates = load_snapshot_candidates()
    per_source = Counter(c.source_id for c in candidates)

    db_path = args.db_path or Path(tempfile.mkdtemp(prefix="b3-measure-")) / "replay.sqlite3"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = _sqlite_engine(db_path)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    session = factory()
    try:
        incident_records = replay(session, candidates)
    finally:
        session.close()

    evaluator = RuleEvaluator()
    sources = {
        sid: SimpleNamespace(
            is_official=bool(SOURCE_SPECS.get(sid, {}).get("is_official", False)),
            config_json={},
        )
        for sid in per_source
    }

    source_count_hist: Counter[int] = Counter()
    rule_hist: Counter[str] = Counter()
    verification_hist: Counter[str] = Counter()
    action_hist: Counter[str] = Counter()
    multi_source_incidents: list[dict[str, Any]] = []

    for incident_id, recs in sorted(incident_records.items()):
        distinct = sorted({r.source_id for r in recs})
        source_count_hist[len(distinct)] += 1
        decision = evaluator.evaluate(incident_id, recs, sources, now=max(r.observed_at for r in recs))
        rule_hist[decision.rule_id] += 1
        verification_hist[decision.verification_status.value] += 1
        action_hist[decision.action.value] += 1
        if len(distinct) >= 2:
            multi_source_incidents.append(
                {
                    "incident_id": incident_id,
                    "sources": distinct,
                    "articles": len(recs),
                    "rule_id": decision.rule_id,
                    "verification": decision.verification_status.value,
                    "action": decision.action.value,
                    "title": recs[0].title[:80],
                }
            )

    # Read-path cross-source clustering, for contrast with the linker's write-path grouping
    clusterer = EventClusterer()
    members = [candidate_to_cluster_member(c) for c in candidates]
    clusters = clusterer.cluster_members(members)
    cluster_source_hist: Counter[int] = Counter(c.source_count for c in clusters)
    cross_source_clusters = [c for c in clusters if c.source_count >= 2]

    total_incidents = len(incident_records)
    summary = {
        "fixture_dir": str(FIXTURE_DIR.relative_to(REPO_ROOT)),
        "articles_per_source": dict(sorted(per_source.items())),
        "articles_total": len(candidates),
        "linker": {
            "incidents_total": total_incidents,
            "incidents_by_distinct_source_count": dict(sorted(source_count_hist.items())),
            "cross_source_incident_rate": (
                round(sum(v for k, v in source_count_hist.items() if k >= 2) / total_incidents, 4)
                if total_incidents
                else 0.0
            ),
            "rule_id_distribution": dict(sorted(rule_hist.items())),
            "verification_distribution": dict(sorted(verification_hist.items())),
            "action_distribution": dict(sorted(action_hist.items())),
            "r004_reached": rule_hist.get("R004", 0),
            "multi_source_incidents": multi_source_incidents,
        },
        "map_clusterer": {
            "clusters_total": len(clusters),
            "clusters_by_distinct_source_count": dict(sorted(cluster_source_hist.items())),
            "cross_source_clusters": len(cross_source_clusters),
        },
        "db_path": str(db_path),
    }

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    print("=" * 78)
    print("B-3 재측정: 교차 출처 보강(R004) 도달 가능성")
    print("=" * 78)
    print(f"스냅샷: {summary['fixture_dir']}")
    for sid, n in summary["articles_per_source"].items():
        print(f"  {sid:<28} {n:>4} articles")
    print(f"  {'TOTAL':<28} {summary['articles_total']:>4} articles")
    print()
    print("[쓰기 경로] IncidentLinker -> Incident (알림 판정 단위)")
    print(f"  Incident 수                     : {total_incidents}")
    print(f"  출처 수별 Incident 분포          : {summary['linker']['incidents_by_distinct_source_count']}")
    print(f"  2개 이상 출처가 묶인 비율        : {summary['linker']['cross_source_incident_rate']:.2%}")
    print(f"  verification 분포                : {summary['linker']['verification_distribution']}")
    print(f"  rule_id 분포                     : {summary['linker']['rule_id_distribution']}")
    print(f"  action 분포                      : {summary['linker']['action_distribution']}")
    print(f"  R004 도달 Incident 수            : {summary['linker']['r004_reached']}")
    if multi_source_incidents:
        print("  교차 출처 Incident 상세:")
        for row in multi_source_incidents:
            print(
                f"    #{row['incident_id']} {row['sources']} articles={row['articles']} "
                f"{row['rule_id']}/{row['verification']}/{row['action']} :: {row['title']}"
            )
    print()
    print("[읽기 경로] EventClusterer -> 지도 클러스터 (알림 판정과 무관)")
    print(f"  클러스터 수                      : {summary['map_clusterer']['clusters_total']}")
    print(f"  출처 수별 클러스터 분포          : {summary['map_clusterer']['clusters_by_distinct_source_count']}")
    print(f"  교차 출처 클러스터 수            : {summary['map_clusterer']['cross_source_clusters']}")
    print()
    print(f"replay DB: {db_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

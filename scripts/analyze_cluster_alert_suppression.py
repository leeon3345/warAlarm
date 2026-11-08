"""B'''-3 measurement: per-Incident vs per-cluster alert dispatch, and cluster order sensitivity.

Replays ``tests/fixtures/yonhap_northkorea_83.xml`` through the real pipeline
(RecordNormalizer -> IncidentLinker -> RuleEvaluator -> compute_escalation_identifier) in a
throwaway SQLite database and reports:

1. How many Discord dispatches the CURRENT per-Incident gate produces, and how many the
   proposed per-cluster suppression would produce.
2. Whether inserting the articles in published order or in a shuffled order changes the
   cluster assignment - for the batch clusterer used by the map API today, and for the
   incremental write-time assignment the B'''-3 design proposes.

Measurement script only: it implements nothing in the production path.

Usage:
    .venv/bin/python scripts/analyze_cluster_alert_suppression.py
    .venv/bin/python scripts/analyze_cluster_alert_suppression.py --shuffles 8
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
import random
import sys
import tempfile
from types import SimpleNamespace
from typing import Any
import xml.etree.ElementTree as ET

from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.orm import Session, sessionmaker

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from war_alarm.config import get_settings  # noqa: E402
from war_alarm.db.base import Base  # noqa: E402
from war_alarm.db.models import Incident, Source, SourceRecord  # noqa: E402
from war_alarm.db.repositories import (  # noqa: E402
    _incident_to_cluster_member,
    create_incident_with_link,
    fetch_open_incidents_in_window,
    link_record_to_incident,
)
from war_alarm.domain.enums import (  # noqa: E402
    AssessmentAction,
    NormalizationStatus,
    ParserType,
    RecordProcessingStatus,
    SeverityLevel,
    SourceType,
    VerificationStatus,
)
from war_alarm.engine.base import LinkDecision  # noqa: E402
from war_alarm.engine.evaluator import RuleEvaluator, compute_escalation_identifier  # noqa: E402
from war_alarm.engine.linker import IncidentLinker  # noqa: E402
from war_alarm.pipeline.clustering import EventCluster, EventClusterer  # noqa: E402
from war_alarm.pipeline.normalizer import RecordNormalizer, evaluate_map_eligibility  # noqa: E402

FIXTURE = REPO_ROOT / "tests" / "fixtures" / "yonhap_northkorea_83.xml"
SOURCE_ID = "kr-yonhap-nk-rss"

# Dispatch grade: a notification only goes out when this tuple strictly increases.
_ACTION_RANK = {
    AssessmentAction.LOG_ONLY: 0,
    AssessmentAction.OPERATOR_REVIEW: 1,
    AssessmentAction.STANDARD_ALERT: 2,
    AssessmentAction.URGENT_ALERT: 3,
}
_SEVERITY_RANK = {
    SeverityLevel.INFO: 1,
    SeverityLevel.CAUTION: 2,
    SeverityLevel.HIGH: 3,
    SeverityLevel.CRITICAL: 4,
}
_VERIFICATION_RANK = {
    VerificationStatus.UNVERIFIED: 1,
    VerificationStatus.SINGLE_SOURCE: 2,
    VerificationStatus.MULTI_SOURCE_CONFIRMED: 3,
    VerificationStatus.OFFICIAL_CONFIRMED: 4,
}


def dispatch_grade(decision: Any) -> tuple[int, int, int]:
    return (
        _ACTION_RANK[decision.action],
        _SEVERITY_RANK[decision.severity],
        _VERIFICATION_RANK[decision.verification_status],
    )


@dataclass
class Dispatch:
    item_no: int
    incident_id: int
    action: str
    severity: str
    rule_id: str
    token: str
    title: str


def _sqlite_engine(db_path: Path):
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(col.type, "_variant_mapping", {}):
                col.type = col.type.with_variant(Integer, "sqlite")
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    return engine


def load_fixture_candidates(*, official: bool) -> list[tuple[int, Any]]:
    """Normalize every fixture item; returns (1-based item number, candidate) in feed order."""
    root = ET.fromstring(FIXTURE.read_text(encoding="utf-8"))
    normalizer = RecordNormalizer()
    out: list[tuple[int, Any]] = []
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
        candidate = normalizer.normalize(raw, now=pub_dt)
        out.append((idx, candidate.model_copy(update={"is_official": official})))
    return out


def replay(
    session: Session,
    candidates: list[tuple[int, Any]],
    *,
    official: bool,
) -> tuple[list[Dispatch], dict[int, int], dict[int, list[Any]]]:
    """Replay the pipeline in the given arrival order.

    Returns:
        (per-Incident dispatches, item_no -> incident_id, incident_id -> decisions in order)
    """
    settings = get_settings()
    linker = IncidentLinker(
        window_hours=settings.incident_link_window_hours,
        merge_threshold=settings.incident_merge_threshold,
    )
    evaluator = RuleEvaluator()
    source = Source(
        id=SOURCE_ID,
        name="연합뉴스 북한",
        url="https://www.yna.co.kr/rss/northkorea.xml",
        source_type=SourceType.OFFICIAL_FEED,
        parser_type=ParserType.RSS_ATOM,
        poll_interval_seconds=300,
        is_enabled=True,
        is_official=official,
        created_at=min(cand.observed_at for _i, cand in candidates),
    )
    session.add(source)
    session.flush()
    sources_map = {SOURCE_ID: source}

    dispatches: list[Dispatch] = []
    item_to_incident: dict[int, int] = {}
    incident_decisions: dict[int, list[Any]] = defaultdict(list)
    incident_candidates: dict[int, list[Any]] = defaultdict(list)

    for item_no, cand in candidates:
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
        incident_candidates[incident.id].append(cand)

        prior = incident_decisions[incident.id]
        prev = prior[-1] if prior else None
        decision = evaluator.evaluate(
            incident_id=incident.id,
            records=list(incident_candidates[incident.id]),
            sources=sources_map,
            prev_severity=prev.severity if prev else None,
            prev_verification=prev.verification_status if prev else None,
            now=cand.observed_at,
        )
        token = compute_escalation_identifier(
            prev_severity=prev.severity if prev else None,
            prev_verification=prev.verification_status if prev else None,
            prev_action=prev.action if prev else None,
            new_decision=decision,
        )
        incident_decisions[incident.id].append(decision)
        if token is not None:
            dispatches.append(
                Dispatch(
                    item_no=item_no,
                    incident_id=incident.id,
                    action=decision.action.value,
                    severity=decision.severity.value,
                    rule_id=decision.rule_id,
                    token=token,
                    title=cand.title,
                )
            )

    session.commit()
    return dispatches, item_to_incident, incident_decisions


def incremental_cluster_assignment(
    session: Session,
    arrival_order: list[int],
    clusterer: EventClusterer,
) -> tuple[dict[int, int], list[EventCluster]]:
    """Emulate the B'''-3 write-time assignment: assign once, never move.

    `arrival_order` is a list of Incident ids in the order they were stored. Returns
    (incident_id -> surrogate cluster key, open clusters).
    """
    clusters: list[EventCluster] = []
    cluster_keys: list[int] = []
    assignment: dict[int, int] = {}
    next_key = 1

    for incident_id in arrival_order:
        incident = session.get(Incident, incident_id)
        assert incident is not None
        member = _incident_to_cluster_member(incident)
        if member.is_digest or member.report_kind != "event":
            continue

        best_idx: int | None = None
        best_key: tuple[float, float] | None = None
        for idx, cluster in enumerate(clusters):
            score = clusterer._score_cluster_match(member, cluster)
            if score is None:
                continue
            anchor = cluster.anchor_timestamp or cluster.first_observed_at
            cand_key = (score, -abs((member.timestamp - anchor).total_seconds()))
            if best_key is None or cand_key > best_key:
                best_key = cand_key
                best_idx = idx

        if best_idx is None:
            eligible, reason = evaluate_map_eligibility(
                incident_type=member.incident_type,
                primary_region=member.region,
                dateline_location=member.dateline_location,
                report_kind="event",
                is_digest=False,
                eligible_types=clusterer.eligible_types,
            )
            clusters.append(
                EventCluster(
                    cluster_id=member.item_id,
                    incident_type=member.incident_type,
                    representative_title=member.title,
                    summary=member.summary,
                    region=member.region,
                    report_kind="event",
                    map_eligible=eligible,
                    map_exclusion_reason=reason,
                    first_observed_at=member.first_observed_at,
                    last_observed_at=member.last_observed_at,
                    article_count=member.article_count,
                    source_count=max(1, len(member.source_ids)),
                    article_url=member.article_url,
                    severity=member.severity,
                    verification_status=member.verification_status,
                    anchor_timestamp=member.timestamp,
                    weapons=set(member.weapons),
                    members=[member],
                )
            )
            cluster_keys.append(next_key)
            assignment[incident_id] = next_key
            next_key += 1
        else:
            clusterer._merge_member_into_cluster(clusters[best_idx], member, is_supplementary=False)
            assignment[incident_id] = cluster_keys[best_idx]

    return assignment, clusters


def simulate_cluster_suppression(
    dispatches: list[Dispatch],
    item_to_incident: dict[int, int],
    incident_decisions: dict[int, list[Any]],
    assignment: dict[int, int],
) -> tuple[list[Dispatch], list[Dispatch]]:
    """Apply per-cluster grade suppression to the per-Incident dispatch stream.

    Returns (kept, suppressed).
    """
    high_water: dict[int, tuple[int, int, int]] = {}
    kept: list[Dispatch] = []
    suppressed: list[Dispatch] = []

    for d in dispatches:
        cluster_key = assignment.get(d.incident_id)
        if cluster_key is None:
            # Not a map-relevant event Incident: no cluster, so nothing to suppress against.
            kept.append(d)
            continue
        decisions = incident_decisions[d.incident_id]
        decision = next(
            (x for x in decisions if x.action.value == d.action and x.severity.value == d.severity),
            decisions[-1],
        )
        grade = dispatch_grade(decision)
        previous = high_water.get(cluster_key)
        if previous is None or grade > previous:
            high_water[cluster_key] = grade
            kept.append(d)
        else:
            suppressed.append(d)
    return kept, suppressed


def cluster_signature(clusters: list[EventCluster]) -> set[frozenset[int]]:
    return {frozenset(m.item_id for m in c.members) for c in clusters}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shuffles", type=int, default=10, help="How many shuffled orders to test.")
    args = parser.parse_args()

    settings = get_settings()
    clusterer = EventClusterer(
        anchor_window_hours=settings.cluster_anchor_window_hours,
        title_window_hours=settings.cluster_title_window_hours,
        region_window_hours=settings.cluster_region_window_hours,
        title_ngram_threshold=settings.cluster_title_ngram_threshold,
        near_miss_threshold=settings.cluster_near_miss_threshold,
        eligible_types=frozenset(settings.map_eligible_incident_types),
    )

    tmp_dir = Path(tempfile.mkdtemp(prefix="warAlarm-b3-"))
    watch_groups = {
        "11/1 집속탄두 전술탄도 (#79,#77)": [79, 77],
        "11/4 동해 발사 (#39,#35,#34)": [39, 35, 34],
        "11/5 대공/순항 (#27,#24,#23)": [27, 24, 23],
    }

    print("=" * 100)
    print("1. Alert dispatch count: current per-Incident gate vs proposed per-cluster suppression")
    print("=" * 100)
    print("   (the Yonhap feed is seeded is_official=False, so a Yonhap-only replay reaches only")
    print("    SINGLE_SOURCE -> R005/LOG_ONLY and dispatches nothing. The is_official=True run is the")
    print("    counterfactual that makes the per-Incident duplication observable.)")

    summary_rows = []
    for official in (False, True):
        db_path = tmp_dir / f"replay_official_{official}.sqlite3"
        engine = _sqlite_engine(db_path)
        factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
        candidates = load_fixture_candidates(official=official)
        chronological = sorted(candidates, key=lambda pair: (pair[1].observed_at, pair[0]))

        with factory() as session:
            dispatches, item_to_incident, incident_decisions = replay(
                session, chronological, official=official
            )
        with factory() as session:
            arrival_order: list[int] = []
            for item_no, _cand in chronological:
                inc_id = item_to_incident[item_no]
                if inc_id not in arrival_order:
                    arrival_order.append(inc_id)
            assignment, inc_clusters = incremental_cluster_assignment(session, arrival_order, clusterer)

        kept, suppressed = simulate_cluster_suppression(
            dispatches, item_to_incident, incident_decisions, assignment
        )

        print()
        print(f"  --- source is_official={official} ---")
        print(f"  per-Incident dispatches (current): {len(dispatches)}")
        print(f"  per-cluster dispatches (proposed): {len(kept)}   suppressed: {len(suppressed)}")
        if dispatches:
            print("  dispatch stream (current gate):")
            for d in dispatches:
                print(
                    f"    #{d.item_no:02d} | Incident {d.incident_id:3d} | cluster "
                    f"{assignment.get(d.incident_id, '-')!s:>3} | {d.rule_id} {d.action:14s} "
                    f"{d.severity:8s} | token={d.token} | {d.title[:46]}"
                )
            print("  suppressed by per-cluster grade high-water mark:")
            for d in suppressed:
                print(
                    f"    #{d.item_no:02d} | Incident {d.incident_id:3d} | cluster "
                    f"{assignment.get(d.incident_id, '-')!s:>3} | {d.rule_id} {d.action:14s} {d.severity:8s}"
                )

        print("  watch groups (how many dispatches each real-world event produces):")
        for label, items in watch_groups.items():
            cur = [d for d in dispatches if d.item_no in items]
            new = [d for d in kept if d.item_no in items]
            inc_ids = sorted({item_to_incident[i] for i in items if i in item_to_incident})
            cl_keys = sorted({assignment[i] for i in inc_ids if i in assignment})
            print(
                f"    {label:34s} Incidents={inc_ids} clusters={cl_keys} "
                f"-> current {len(cur)} dispatch(es), proposed {len(new)}"
            )
        summary_rows.append((official, len(dispatches), len(kept), len(suppressed)))
        engine.dispose()

    print()
    print("  [summary]")
    print("  | is_official | current per-Incident | proposed per-cluster | suppressed |")
    print("  | --- | --- | --- | --- |")
    for official, cur, new, sup in summary_rows:
        print(f"  | {official} | {cur} | {new} | {sup} |")

    print()
    print("=" * 100)
    print("2. Order sensitivity: published order vs shuffled arrival order")
    print("=" * 100)

    base_candidates = load_fixture_candidates(official=True)
    chronological = sorted(base_candidates, key=lambda pair: (pair[1].observed_at, pair[0]))

    # (a) batch clusterer used by the map API today: operates on normalized candidates directly.
    from war_alarm.pipeline.clustering import candidate_to_cluster_member

    def batch_signature(order: list[tuple[int, Any]]) -> set[frozenset[int]]:
        members = [candidate_to_cluster_member(cand) for _i, cand in order]
        return cluster_signature(clusterer.cluster_members(members))

    base_batch = batch_signature(chronological)
    batch_mismatch = 0
    for seed in range(1, args.shuffles + 1):
        shuffled = list(base_candidates)
        random.Random(seed).shuffle(shuffled)
        if batch_signature(shuffled) != base_batch:
            batch_mismatch += 1
            print(f"  (a) batch clusterer: seed {seed} DIFFERS from published order")
    print(
        f"  (a) batch clusterer (map API today): {args.shuffles} shuffles, "
        f"{batch_mismatch} differ -> {'ORDER DEPENDENT' if batch_mismatch else 'order independent'}"
    )

    # (b) incremental write-time assignment proposed by B'''-3.
    def incremental_signature(order: list[tuple[int, Any]]) -> tuple[set[frozenset[int]], set[frozenset[int]], dict[int, int]]:
        db_path = tmp_dir / f"order_{abs(hash(tuple(i for i, _c in order))) % 10**12}.sqlite3"
        engine = _sqlite_engine(db_path)
        factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
        with factory() as session:
            _d, item_to_incident, _dec = replay(session, order, official=True)
        with factory() as session:
            arrival: list[int] = []
            for item_no, _cand in order:
                inc_id = item_to_incident[item_no]
                if inc_id not in arrival:
                    arrival.append(inc_id)
            assignment, clusters = incremental_cluster_assignment(session, arrival, clusterer)
        engine.dispose()
        groups: dict[int, set[int]] = defaultdict(set)
        inc_groups: dict[int, set[int]] = defaultdict(set)
        for item_no, _cand in order:
            inc_id = item_to_incident[item_no]
            inc_groups[inc_id].add(item_no)
            key = assignment.get(inc_id)
            if key is not None:
                groups[key].add(item_no)
        return (
            {frozenset(v) for v in groups.values()},
            {frozenset(v) for v in inc_groups.values()},
            item_to_incident,
        )

    base_inc, base_linker, _m = incremental_signature(chronological)
    multi_inc = sorted((sorted(s) for s in base_inc if len(s) > 1), key=lambda g: g[0])
    multi_linker = sorted((sorted(s) for s in base_linker if len(s) > 1), key=lambda g: g[0])
    print(f"  (b) incremental write-time assignment, published order -> {len(base_inc)} clusters")
    print(f"      multi-article clusters: {multi_inc}")
    print(f"  (c) linker Incidents, published order -> {len(base_linker)} incidents")
    print(f"      multi-article Incidents: {multi_linker}")

    inc_mismatch = 0
    linker_mismatch = 0
    for seed in range(1, args.shuffles + 1):
        shuffled = list(base_candidates)
        random.Random(seed).shuffle(shuffled)
        sig, linker_sig, _m = incremental_signature(shuffled)
        if sig != base_inc:
            inc_mismatch += 1
            only_base = sorted((sorted(s) for s in base_inc - sig), key=len)
            only_new = sorted((sorted(s) for s in sig - base_inc), key=len)
            print(f"  (b) incremental assignment: seed {seed} DIFFERS")
            print(f"      only in published order: {only_base}")
            print(f"      only in shuffled order : {only_new}")
        if linker_sig != base_linker:
            linker_mismatch += 1
            only_base = sorted((sorted(s) for s in base_linker - linker_sig), key=len)
            only_new = sorted((sorted(s) for s in linker_sig - base_linker), key=len)
            print(f"  (c) linker Incidents: seed {seed} DIFFERS")
            print(f"      only in published order: {only_base}")
            print(f"      only in shuffled order : {only_new}")
    print(
        f"  (b) incremental assignment: {args.shuffles} shuffles, {inc_mismatch} differ -> "
        f"{'ORDER DEPENDENT' if inc_mismatch else 'order independent'}"
    )
    print(
        f"  (c) linker Incident grouping: {args.shuffles} shuffles, {linker_mismatch} differ -> "
        f"{'ORDER DEPENDENT' if linker_mismatch else 'order independent'}"
    )

    import shutil

    shutil.rmtree(tmp_dir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

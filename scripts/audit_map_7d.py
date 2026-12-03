#!/usr/bin/env python3
"""Audit the last 7 days of crisis incidents on the map, Korea and global scope (T27 Step 9).

LOCAL database only, read-only (the session is rolled back; nothing is written). The marker/panel contents are
produced by the SAME code path as ``GET /api/v1/map/incidents?days=7&scope=...`` (``_query_map_incidents_payload``), so
the table reflects what the map would draw, without needing a running server.

Per incident (alert-grade = critical/high/caution, active, event_time in the window): id, scope, severity, title, region,
lat/lon, precision, needs_review, map status. Automatic findings:

  1. Korea-scope marker outside the Korean-peninsula box / global-scope marker inside it
  2. Incidents without coordinates: counts per reason
  3. Markers piled on the same ~1 km cell (country/city centre points overlapping)
  4. Title/summary place vs. marker region mismatch (incl. background-place promotion, ai-log case 11)
  5. DB count vs. API count per scope, with the reason for every incident that is not drawn

Usage:
    python scripts/audit_map_7d.py [--days 7] [--label before] [--out evidence/t27/map_audit_7d_before.txt]
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from sqlalchemy import select  # noqa: E402
from sqlalchemy.orm import Session, joinedload  # noqa: E402

from war_alarm.api.routes import _query_map_incidents_payload  # noqa: E402
from war_alarm.config import get_settings  # noqa: E402
from war_alarm.db.models import Incident, IncidentSource, SourceRecord  # noqa: E402
from war_alarm.db.repositories import (  # noqa: E402
    _extract_incident_ai_fields,
    _matches_scope,
    _resolve_effective_incident_theater,
)
from war_alarm.db.session import create_db_engine  # noqa: E402
from war_alarm.domain.enums import IncidentStatus, SeverityLevel  # noqa: E402
from war_alarm.domain.keys import utc_now  # noqa: E402
from war_alarm.pipeline.normalizer import RecordNormalizer, overseas_hub_standin_conflict  # noqa: E402

ALERT_GRADE = (SeverityLevel.CRITICAL, SeverityLevel.HIGH, SeverityLevel.CAUTION)
SCOPES = ("korea_impact", "global")
# Korean peninsula incl. the DPRK: lat 33.0-43.1, lon 124.0-131.95 (Marado to Tumen mouth, Baengnyeong to Dokdo).
KOREA_BOX = (33.0, 43.1, 124.0, 131.95)
CELL_DEG = 0.01  # ~1 km


def in_korea_box(lat: float, lon: float) -> bool:
    return KOREA_BOX[0] <= lat <= KOREA_BOX[1] and KOREA_BOX[2] <= lon <= KOREA_BOX[3]


@dataclass
class Row:
    incident_id: int
    severity: str
    incident_type: str
    title: str
    summary: str
    region: str | None
    theater: str
    map_eligible: bool
    exclusion: str | None
    location_roles: list[str]
    ai_locations: list[str] = field(default_factory=list)
    scopes: list[str] = field(default_factory=list)
    status: dict[str, str] = field(default_factory=dict)  # scope -> LOCATED / UNLOCATED / MERGED / DROPPED:<why>
    marker: dict[str, dict[str, Any]] = field(default_factory=dict)  # scope -> feature dict


def load_rows(session: Session, since: datetime) -> list[Row]:
    stmt = (
        select(Incident)
        .where(
            Incident.event_time.is_not(None),
            Incident.event_time >= since,
            Incident.severity.in_(ALERT_GRADE),
            Incident.status.notin_([IncidentStatus.RESOLVED, IncidentStatus.SUPERSEDED]),
        )
        .options(joinedload(Incident.source_links).joinedload(IncidentSource.source_record).joinedload(SourceRecord.source))
        .order_by(Incident.id)
    )
    rows: list[Row] = []
    for inc in session.scalars(stmt).unique().all():
        _, stored_theater, _, _ = _extract_incident_ai_fields(inc.source_links)
        source_ids = [
            link.source_record.source_id for link in inc.source_links if link.source_record is not None
        ]
        theater = _resolve_effective_incident_theater(
            stored_theater, inc.region, title=inc.representative_title, summary=inc.summary, source_ids=source_ids
        )
        roles: list[str] = []
        ai_locations: list[str] = []
        for link in inc.source_links:
            payload = link.source_record.normalized_payload if link.source_record is not None else None
            role = (payload or {}).get("location_role")
            if role:
                roles.append(str(role))
            ai_cls = (payload or {}).get("ai_classification")
            loc = ai_cls.get("event_location") if isinstance(ai_cls, dict) else None
            if isinstance(loc, str) and loc.strip():
                ai_locations.append(loc.strip())
        sev = inc.severity.value if hasattr(inc.severity, "value") else str(inc.severity)
        rows.append(
            Row(
                incident_id=int(inc.id),
                severity=sev,
                incident_type=str(inc.incident_type),
                title=inc.representative_title,
                summary=inc.summary or "",
                region=inc.region,
                theater=theater,
                map_eligible=bool(inc.map_eligible),
                exclusion=inc.map_exclusion_reason,
                location_roles=sorted(set(roles)),
                ai_locations=sorted(set(ai_locations)),
            )
        )
    for row in rows:
        row.scopes = [s for s in SCOPES if _matches_scope(row.theater, row.region, s)]
    return rows


def classify_against_api(session: Session, rows: list[Row], days: int) -> dict[str, dict[str, Any]]:
    """Run the production map query per scope and attach the outcome to every DB incident."""
    api: dict[str, dict[str, Any]] = {}
    by_id = {r.incident_id: r for r in rows}
    for scope in SCOPES:
        payload = _query_map_incidents_payload(session, days=days, scope=scope)
        located = {f.incident_id: f for f in payload.incidents}
        unlocated = {u.incident_id: u for u in payload.unlocated_events}
        merged_titles: dict[str, int] = {}
        for feat in payload.incidents:
            for art in feat.articles:
                merged_titles.setdefault(art.title, feat.incident_id)
        for u in payload.unlocated_events:
            merged_titles.setdefault(u.title, u.incident_id)
        api[scope] = {"located": located, "unlocated": unlocated, "count": payload.count, "unlocated_count": len(unlocated)}
        for row in rows:
            if scope not in row.scopes:
                continue
            if row.incident_id in located:
                row.status[scope] = "LOCATED"
                f = located[row.incident_id]
                row.marker[scope] = {
                    "lat": f.latitude, "lon": f.longitude, "precision": f.precision, "review": f.needs_review,
                    "region": f.region, "articles": f.article_count, "source": f.coord_source,
                }
            elif row.incident_id in unlocated:
                row.status[scope] = "UNLOCATED"
            elif row.title in merged_titles and merged_titles[row.title] != row.incident_id and merged_titles[row.title] in by_id | located | unlocated:
                row.status[scope] = f"MERGED->#{merged_titles[row.title]}"
            elif not row.map_eligible:
                row.status[scope] = f"DROPPED:{row.exclusion or 'not_map_eligible'}"
            else:
                row.status[scope] = "DROPPED:UNEXPLAINED"
        api[scope]["payload_incident_ids"] = sorted(located)
    return api


def title_places(title: str, summary: str) -> tuple[str | None, str | None]:
    """Places a reader would infer from the headline (domestic, overseas)."""
    text = f"{title}\n{summary}"
    domestic, _ = RecordNormalizer._extract_regions(title)
    overseas = RecordNormalizer.extract_overseas_region(title)
    if not domestic and not overseas:
        domestic, _ = RecordNormalizer._extract_regions(text)
        overseas = RecordNormalizer.extract_overseas_region(text)
    return domestic, overseas


def build_report(label: str, days: int, rows: list[Row], api: dict[str, dict[str, Any]]) -> str:
    L: list[str] = []
    L.append(f"# 7-day map audit [{label}] (local DB, read-only; window={days}d)")
    L.append(f"# generated {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} · alert-grade active incidents: {len(rows)}")
    L.append("")
    flags: dict[str, list[str]] = defaultdict(list)
    review: list[str] = []

    # ---- table -------------------------------------------------------------------------------------------------
    L.append("## 0. Incident table (K=korea_impact, G=global)")
    L.append("id | scope | sev | type | theater | region | role | lat,lon | precision | review | status(K/G) | title")
    for r in rows:
        scope_tag = "".join({"korea_impact": "K", "global": "G"}[s] for s in r.scopes) or "-"
        marker = next(iter(r.marker.values()), None)
        coord = f"{marker['lat']:.4f},{marker['lon']:.4f}" if marker else "-"
        prec = marker["precision"] if marker else "-"
        rev = ("Y" if marker["review"] else "N") if marker else "-"
        stat = "/".join(f"{s[0].upper()}:{r.status.get(s, '-')}" for s in r.scopes) or "out-of-scope"
        L.append(
            f"#{r.incident_id} | {scope_tag} | {r.severity} | {r.incident_type} | {r.theater} | {r.region or '-'} | "
            f"{','.join(r.location_roles) or '-'} | {coord} | {prec} | {rev} | {stat} | {r.title[:60]}"
        )

    # ---- 1. scope vs coordinates ---------------------------------------------------------------------------------
    L.append("")
    L.append("## 1. Scope vs. coordinates")
    L.append("# korea scope = theater korea_peninsula|both: a marker outside the peninsula box is only suspicious when theater is korea_peninsula;")
    L.append("# global scope: a marker inside the peninsula box is suspicious when theater is global.")
    n1 = 0
    for r in rows:
        for scope, m in r.marker.items():
            inside = in_korea_box(m["lat"], m["lon"])
            if scope == "korea_impact" and not inside and r.theater == "korea_peninsula":
                msg = f"#{r.incident_id} korea-scope/theater=korea_peninsula but marker OUTSIDE peninsula: region={m['region']} ({m['lat']:.3f},{m['lon']:.3f}) {r.title[:50]}"
            elif scope == "global" and inside and r.theater == "global":
                msg = f"#{r.incident_id} global-scope/theater=global but marker INSIDE peninsula: region={m['region']} ({m['lat']:.3f},{m['lon']:.3f}) {r.title[:50]}"
            else:
                continue
            n1 += 1
            L.append(msg)
            flags["1"].append(msg)
    L.append(f"=> {n1} finding(s)")
    both_outside = [r for r in rows if r.theater == "both" and any(not in_korea_box(m["lat"], m["lon"]) for m in r.marker.values())]
    L.append(f"(info) theater=both markers outside the peninsula box (expected: overseas events with Korea impact): {len(both_outside)}")

    # ---- 1b. country-hub stand-ins shown as if verified --------------------------------------------------------------
    L.append("")
    L.append("## 1b. Country-level hub used as the marker although the AI named a more specific, ungrounded place")
    L.append("# silent = marker NOT flagged '좌표 미검증' (the reader cannot tell the position is only a stand-in)")
    silent = 0
    flagged = 0
    for r in rows:
        for scope, m in r.marker.items():
            if r.ai_locations and all(overseas_hub_standin_conflict(m["region"], loc) for loc in r.ai_locations):
                state = "flagged(미검증)" if m["review"] else "SILENT"
                silent += 0 if m["review"] else 1
                flagged += 1 if m["review"] else 0
                msg = f"#{r.incident_id} [{scope}] marker={m['region']} ai-location={r.ai_locations} {state} :: {r.title[:50]}"
                L.append(msg)
                if not m["review"]:
                    flags["1b"].append(msg)
            break
    L.append(f"=> stand-in markers: {silent + flagged} | silent (shown as verified): {silent} | flagged unverified: {flagged}")

    # ---- 2. no coordinates ----------------------------------------------------------------------------------------
    L.append("")
    L.append("## 2. Incidents without a marker, by reason (per scope)")
    for scope in SCOPES:
        reasons = Counter()
        for r in rows:
            if scope not in r.scopes:
                continue
            st = r.status.get(scope, "")
            if st != "LOCATED" and not st.startswith("MERGED"):
                reasons[st] += 1
        L.append(f"[{scope}] total without marker: {sum(reasons.values())}")
        for reason, cnt in reasons.most_common():
            L.append(f"  {cnt:4d}  {reason}")

    # ---- 3. same-cell pile-ups -----------------------------------------------------------------------------------
    L.append("")
    L.append("## 3. Markers piled on the same ~1 km cell (>=3 markers)")
    n3 = 0
    for scope in SCOPES:
        cells: dict[tuple[int, int], list[Row]] = defaultdict(list)
        for r in rows:
            m = r.marker.get(scope)
            if m:
                cells[(round(m["lat"] / CELL_DEG), round(m["lon"] / CELL_DEG))].append(r)
        for (clat, clon), members in sorted(cells.items(), key=lambda kv: -len(kv[1])):
            if len(members) < 3:
                continue
            regions = Counter(r.marker[scope]["region"] for r in members)
            msg = (
                f"[{scope}] cell ({clat * CELL_DEG:.2f},{clon * CELL_DEG:.2f}) x{len(members)} regions={dict(regions)} "
                f"ids={[r.incident_id for r in members][:10]} precision={sorted({r.marker[scope]['precision'] for r in members})}"
            )
            L.append(msg)
            if len(regions) > 1 or any(r.marker[scope]["precision"] != "exact" for r in members):
                n3 += 1
                flags["3"].append(msg)
    L.append(f"=> {n3} pile-up cell(s) with several distinct places or non-exact precision (centre-point overlap)")

    # ---- 4. place mismatch -----------------------------------------------------------------------------------------
    L.append("")
    L.append("## 4. Headline place vs. marker region")
    n4 = 0
    for r in rows:
        for scope, m in r.marker.items():
            region = m["region"]
            text = f"{r.title}\n{r.summary}"
            dom, ovs = title_places(r.title, r.summary)
            inferred = dom or ovs
            kind = None
            if inferred == region:
                pass  # the headline's own place resolves to the marker region
            elif region not in text and inferred:
                kind = "headline names another place"
            elif region not in text:
                kind = "marker place not named in headline/summary (background or inferred)"
            elif any(role in ("mentioned", "none") for role in r.location_roles) and "occurred_at" not in r.location_roles:
                kind = f"marker from a '{','.join(r.location_roles)}' mention only"
            if kind:
                n4 += 1
                msg = f"#{r.incident_id} [{scope}] {kind}: marker={region} headline-place={inferred or '-'} :: {r.title[:60]}"
                L.append(msg)
                flags["4"].append(msg)
            break  # one scope is enough per incident
    L.append(f"=> {n4} finding(s)")

    # ---- 5. DB vs API ----------------------------------------------------------------------------------------------
    L.append("")
    L.append("## 5. DB count vs. /api/v1/map/incidents?days=7&scope=... (default severities critical,high,caution)")
    for scope in SCOPES:
        in_scope = [r for r in rows if scope in r.scopes]
        a = api[scope]
        located = sum(1 for r in in_scope if r.status.get(scope) == "LOCATED")
        unloc = sum(1 for r in in_scope if r.status.get(scope) == "UNLOCATED")
        merged = sum(1 for r in in_scope if r.status.get(scope, "").startswith("MERGED"))
        dropped = Counter(r.status.get(scope, "") for r in in_scope if r.status.get(scope, "").startswith("DROPPED"))
        api_only = [i for i in a["payload_incident_ids"] if i not in {r.incident_id for r in rows}]
        L.append(f"[{scope}] DB alert-grade in scope: {len(in_scope)} | API markers: {a['count']} | API unlocated panel: {a['unlocated_count']}")
        L.append(f"   accounted: located={located} unlocated={unloc} merged-into-cluster={merged} dropped={sum(dropped.values())}")
        for reason, cnt in dropped.most_common():
            L.append(f"      dropped {cnt:4d}  {reason}")
        L.append(f"   API markers not in the DB alert-grade baseline (e.g. info recovered by the out-of-theater rule): {len(api_only)} ids={api_only[:10]}")
        unexplained = [r.incident_id for r in in_scope if r.status.get(scope) == "DROPPED:UNEXPLAINED"]
        L.append(f"   UNEXPLAINED (map_eligible but not drawn): {len(unexplained)} ids={unexplained[:15]}")
        if unexplained:
            flags["5"].append(f"[{scope}] unexplained drops: {unexplained[:15]}")

    # ---- human review list ------------------------------------------------------------------------------------------
    L.append("")
    L.append("## 6. 사람 확인 필요 (자동 판정이 애매한 건)")
    for key, title in (("1", "scope/좌표 불일치"), ("1b", "국가 허브 대체 마커(미표시)"), ("3", "같은 좌표 중첩"), ("4", "지명 불일치"), ("5", "미설명 누락")):
        L.append(f"[{key}] {title}: {len(flags[key])}건")
        for msg in flags[key][:40]:
            L.append(f"   - {msg}")
    if review:
        L.extend(review)
    L.append("")
    L.append("## summary (type: count)")
    L.append(f"1 scope/coord: {len(flags['1'])} | 1b silent hub stand-ins: {len(flags['1b'])} | 3 pile-ups: {len(flags['3'])} | 4 place mismatch: {len(flags['4'])} | 5 unexplained: {len(flags['5'])}")
    return "\n".join(L) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--label", default="run")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()

    engine = create_db_engine(get_settings())
    since = utc_now() - timedelta(days=args.days)
    with Session(engine) as session:
        try:
            rows = load_rows(session, since)
            api = classify_against_api(session, rows, args.days)
            report = build_report(args.label, args.days, rows, api)
        finally:
            session.rollback()
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(report, encoding="utf-8")
        print(f"wrote {args.out} ({len(rows)} incidents)")
        print(report.split("## summary")[-1].strip())
    else:
        print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

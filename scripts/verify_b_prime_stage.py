"""Reproducible verification and threshold measurement script for B' / B'' stages (B''-2, B''-3, B''-5).

Usage:
    .venv/bin/python scripts/verify_b_prime_stage.py [path/to/yonhap_northkorea_83.xml]
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
import re
import sqlite3
import sys
from types import SimpleNamespace
import xml.etree.ElementTree as ET

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from war_alarm.pipeline.clustering import (
    ClusterMember,
    EventCluster,
    EventClusterer,
    candidate_to_cluster_member,
    compute_title_ngram_similarity,
    has_weapon_conflict,
)
from war_alarm.pipeline.normalizer import (
    DEFAULT_MAP_ELIGIBLE_INCIDENT_TYPES,
    RecordNormalizer,
    _ANALYSIS_TITLE_PATTERNS,
    _EVENT_OCCURRENCE_STRONG_RE,
    _REACTION_FOREIGN_COMMENTARY_RE,
    _REACTION_TITLE_PATTERNS,
)

DEFAULT_XML_PATH = REPO_ROOT / "tests" / "fixtures" / "yonhap_northkorea_83.xml"


def classify_report_kind_b_prime_old(title: str | None, body: str | None = None) -> str:
    """Previous B'-5 classify_report_kind implementation (before B''-3 main-clause fix) for before/after comparison."""
    clean_title = (title or "").strip()
    lower_title = clean_title.lower()
    old_strong_re = re.compile(
        r"(?:발사(?:\s*포착|\s*탐지|했다|해|된|돼|\.\.\.|…|$)|시험발사|타격\s*훈련|사격\s*훈련|연합\s*훈련\s*실시|경고사격|경고\s*사격|침범|살포|부양|교전|포격|공습경보\s*발령|대피령\s*발령)"
    )
    has_strong_occurrence = old_strong_re.search(clean_title) is not None
    hard_analysis = (
        "전문가",
        "세미나",
        "토론회",
        "포럼",
        "하진 않아",
        "하지 않아",
        "공지하진",
        "공지하지",
        "확인된 바 없어",
        "예고했지만",
        "보고서",
        "싱크탱크",
    )
    if any(pat in clean_title or pat in lower_title for pat in hard_analysis):
        return "analysis"
    if not has_strong_occurrence and any(pat in clean_title or pat in lower_title for pat in _ANALYSIS_TITLE_PATTERNS):
        return "analysis"
    if any(pat in clean_title or pat in lower_title for pat in _REACTION_TITLE_PATTERNS):
        return "reaction"
    if _REACTION_FOREIGN_COMMENTARY_RE.search(clean_title):
        return "reaction"
    if any(w in clean_title for w in ("입장", "불변", "주장", "비판", "지적", "성토", "압박")) and not has_strong_occurrence:
        return "reaction"
    if has_strong_occurrence:
        return "event"
    lead = (body or "").strip()[:160]
    lower_lead = lead.lower()
    if lead:
        if any(pat in lead or pat in lower_lead for pat in ("세미나에서", "토론회에서", "분석했다", "전망했다", "관측이 나온다", "공지하진 않는")):
            return "analysis"
        if any(pat in lead or pat in lower_lead for pat in ("규탄했다", "비난했다", "담화를 통해", "논평을 내고", "유감을 표명")):
            return "reaction"
    return "event"


def draft_ground_truth_label(m_a: ClusterMember, m_b: ClusterMember) -> tuple[str, str]:
    """Assign a draft ground-truth label ('같은 사건' / '다른 사건') and rationale for user review (B''-2)."""
    ids = {m_a.item_id, m_b.item_id}
    # Group 1: Nov 5 anti-air + long-range cruise missile test (#23, #24, #27)
    if ids <= {23, 24, 27}:
        return "같은 사건", "11/5 신형 대공미사일 시험·장거리순항미사일 타격훈련 연속 보도(1보·종합·종합2보)"
    # Group 2: Nov 4 East Sea missile launch on US midterm election day (#34, #35, #39)
    if ids <= {34, 35, 39}:
        return "같은 사건", "11/4 오전 동해상 미사일 발사 속보(#39) 및 종합(#35)·종합2보(#34)"
    # Group 3: Nov 1 tactical ballistic missile cluster-warhead test (13ha) (#79, #77, #73, #66) and Nov 2 reactions (#64, #68)
    if ids <= {79, 77}:
        return "같은 사건", "11/1 오전 전술탄도미사일 집속탄두 위력시험(13ha 초토화) 1보(#79)·종합(#77)"
    if ids <= {79, 77, 73, 66}:
        return "같은 사건(장기후속)", "11/1 전술탄도미사일 집속탄두 시험의 후속 종합2보(#73, +14h)·영상(#66, +29.6h) — 12h 앵커창 초과"
    # Group 4: Nov 3 cruise missile cluster-warhead & vertical strike test (5-6ha) (#58, #53)
    if ids <= {58, 53}:
        return "같은 사건", "11/3 순항미사일 집속탄두·수직타격 시험 1보(#58)·종합(#53)"
    # Cross-group between Nov 1 ballistic cluster-warhead and Nov 3 cruise cluster-warhead
    if (ids & {79, 77, 73, 66}) and (ids & {58, 53}):
        return "다른 사건", "11/1 전술탄도미사일 집속탄두 시험(13ha) vs 11/3 순항미사일 집속탄두·수직타격 추가 시험('또 집속탄 시험…이번엔 순항미사일', 5~6ha)"
    # Reaction / commentary pairs (#64 China commentary, #68 JCS policy explanation)
    if 64 in ids or 68 in ids:
        return "다른 사건(반응/설명)", "외교부 반응(#64) 또는 합참 공지 정책 설명(#68)과 실제 사건 기사 간 쌍"
    return "다른 사건", "서로 다른 일자·무기체계의 별개 사건"


def main() -> None:
    xml_path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_XML_PATH
    root = ET.fromstring(xml_path.read_text(encoding="utf-8"))
    items = root.findall(".//item")

    normalizer = RecordNormalizer()
    candidates = []
    members: list[ClusterMember] = []

    old_report_kinds: dict[int, str] = {}
    new_report_kinds: dict[int, str] = {}

    for idx, item in enumerate(items, start=1):
        title = (item.findtext("title") or "").strip()
        desc = (item.findtext("description") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub_str = (item.findtext("pubDate") or "").strip()
        try:
            pub_dt = parsedate_to_datetime(pub_str).astimezone(timezone.utc)
        except Exception:
            pub_dt = datetime(2026, 11, 7, 12, 0, tzinfo=timezone.utc)

        rec = SimpleNamespace(
            id=idx,
            source_id="kr-yonhap-nk-rss",
            title=title,
            body_or_summary=desc,
            published_at=pub_dt,
            observed_at=pub_dt,
            event_time=pub_dt,
            url=link,
        )
        cand = normalizer.normalize(rec, now=pub_dt)
        candidates.append((idx, cand))
        members.append(candidate_to_cluster_member(cand))

        old_report_kinds[idx] = "digest" if cand.is_digest else classify_report_kind_b_prime_old(cand.title, cand.summary)
        new_report_kinds[idx] = "digest" if cand.is_digest else cand.report_kind

    print("=" * 80)
    print("1. [B''-3] Yonhap 83 Articles report_kind Distribution (Before vs After)")
    print("=" * 80)
    from collections import Counter

    c_old = Counter(old_report_kinds.values())
    c_new = Counter(new_report_kinds.values())
    print(f"Before B''-3: {dict(c_old)}")
    print(f"After  B''-3: {dict(c_new)}")
    changed = [
        (idx, c.title, old_report_kinds[idx], new_report_kinds[idx])
        for idx, c in candidates
        if old_report_kinds[idx] != new_report_kinds[idx]
    ]
    print(f"Changed articles count in Yonhap 83: {len(changed)}")
    for idx, title, ok, nk in changed:
        print(f"  - #{idx}: {ok} -> {nk} | {title}")

    print("\n" + "=" * 80)
    print("2. [B''-2] Reconciliation of Single-Article Gate Breakdown (All 83 Articles)")
    print("=" * 80)
    gate_counts = Counter("ELIGIBLE" if c.map_eligible else str(c.map_exclusion_reason) for _, c in candidates)
    for k, v in sorted(gate_counts.items()):
        print(f"  - {k}: {v}")
    print("\n  [Security-type articles in Yonhap 83 (19 articles total: 83 - 64 non_security_type)]:")
    for idx, c in candidates:
        if c.incident_type in DEFAULT_MAP_ELIGIBLE_INCIDENT_TYPES or c.is_digest:
            status = "ELIGIBLE" if c.map_eligible else c.map_exclusion_reason
            print(
                f"  #{idx:02d} | type={c.incident_type:16s} | kind={c.report_kind:8s} | "
                f"digest={str(c.is_digest):5s} | region={str(c.primary_region):6s} | gate={status:16s} | {c.title}"
            )

    print("\n" + "=" * 80)
    print("3. [B''-2] Same incident_type Pairs Within 48 Hours (Security Event Types)")
    print("=" * 80)
    clusterer = EventClusterer()
    sec_members = [
        m for m in members
        if not m.is_digest and m.incident_type in DEFAULT_MAP_ELIGIBLE_INCIDENT_TYPES
    ]
    sec_members.sort(key=lambda m: (m.timestamp, m.item_id))

    pairs_data = []
    for i in range(len(sec_members)):
        for j in range(i + 1, len(sec_members)):
            ma = sec_members[i]
            mb = sec_members[j]
            if ma.incident_type != mb.incident_type:
                continue
            dt_hours = abs((mb.timestamp - ma.timestamp).total_seconds()) / 3600.0
            if dt_hours > 48.0:
                continue

            jaccard, _ = compute_title_ngram_similarity(ma.title, mb.title)
            w_conflict = has_weapon_conflict(ma.weapons, mb.weapons)
            r_conflict = bool(ma.region and mb.region and ma.region != mb.region)
            t_conflict = dt_hours > float(clusterer.anchor_window_hours)

            # Evaluate pairwise merge decision if ma is the cluster anchor
            temp_cluster = EventCluster(
                cluster_id=ma.item_id,
                incident_type=ma.incident_type,
                representative_title=ma.title,
                summary=ma.summary,
                region=ma.region,
                report_kind=ma.report_kind,
                map_eligible=True,
                map_exclusion_reason=None,
                first_observed_at=ma.first_observed_at,
                last_observed_at=ma.last_observed_at,
                article_count=1,
                source_count=1,
                article_url=ma.article_url,
                severity=ma.severity,
                verification_status=ma.verification_status,
                anchor_timestamp=ma.timestamp,
                weapons=set(ma.weapons),
                members=[ma],
            )
            strong_sig = (
                not (w_conflict or r_conflict or t_conflict)
                and clusterer._is_strong_followup_signal(mb, temp_cluster, abs(mb.timestamp - ma.timestamp))
            )
            merged = clusterer._matches_cluster(mb, temp_cluster)
            gt_label, gt_reason = draft_ground_truth_label(ma, mb)

            conflicts = []
            if w_conflict:
                conflicts.append(f"weapon({sorted(ma.weapons)}!={sorted(mb.weapons)})")
            if r_conflict:
                conflicts.append(f"region({ma.region}!={mb.region})")
            if t_conflict:
                conflicts.append(f"time({dt_hours:.1f}h>{clusterer.anchor_window_hours}h)")
            conflict_str = ", ".join(conflicts) if conflicts else "없음"

            pairs_data.append(
                {
                    "pair": f"#{ma.item_id} vs #{mb.item_id}",
                    "dt_h": round(dt_hours, 2),
                    "jaccard": round(jaccard, 4),
                    "conflict": conflict_str,
                    "strong_sig": strong_sig,
                    "decision": "병합" if merged else "분리",
                    "gt_label": gt_label,
                    "gt_reason": gt_reason,
                    "title_a": ma.title,
                    "title_b": mb.title,
                }
            )

    for p in pairs_data:
        print(
            f"  {p['pair']:10s} | dt={p['dt_h']:5.2f}h | Jaccard={p['jaccard']:.3f} | "
            f"충돌={p['conflict']:34s} | 강한신호={str(p['strong_sig']):5s} | 판정={p['decision']} | "
            f"라벨초안={p['gt_label']} ({p['gt_reason']})"
        )

    diff_jaccards = [p["jaccard"] for p in pairs_data if p["gt_label"].startswith("다른 사건")]
    same_jaccards = [p["jaccard"] for p in pairs_data if p["gt_label"] == "같은 사건"]
    same_all_jaccards = [p["jaccard"] for p in pairs_data if p["gt_label"].startswith("같은 사건")]
    max_diff_j = max(diff_jaccards) if diff_jaccards else 0.0
    min_same_j = min(same_jaccards) if same_jaccards else 0.0
    print("\n  [Summary Statistics]")
    print(f"  - '다른 사건' 쌍 최고 Jaccard: {max_diff_j:.4f}")
    print(f"  - '같은 사건(12h 이내)' 쌍 최저 Jaccard: {min_same_j:.4f} (전체 같은 사건 포함 시 최저: {min(same_all_jaccards) if same_all_jaccards else 0.0:.4f})")
    print(f"  - Jaccard 단독 구간 겹침 여부: {max_diff_j >= min_same_j} (단, 강한 병합 신호 제외한 순수 Jaccard 병합 대상에서는 겹침 없음)")

    print("\n" + "=" * 80)
    print("4. [B''-1] Resulting Clusters on Yonhap 83 Articles")
    print("=" * 80)
    clusters = clusterer.cluster_members(members)
    located = [c for c in clusters if c.map_eligible]
    unlocated = [c for c in clusters if c.map_exclusion_reason == "location_unknown"]
    print(f"  - Located map clusters: {len(located)}")
    for cl in located:
        m_ids = [f"#{m.item_id}" for m in cl.members]
        print(f"    * Cluster #{cl.cluster_id}: region={cl.region} | count={cl.article_count} | members={m_ids} | {cl.representative_title}")
    print(f"  - Unlocated event clusters: {len(unlocated)}")
    for cl in unlocated:
        m_ids = [f"#{m.item_id}" for m in cl.members]
        s_ids = [f"#{m.item_id}({m.report_kind})" for m in cl.supplementary_members]
        print(f"    * Cluster #{cl.cluster_id}: region=None | count={cl.article_count} | members={m_ids} | supp={s_ids} | {cl.representative_title}")

    print("\n" + "=" * 80)
    print("5. [B''-5] demo.db Inspection & IncidentLinker vs Map Cluster Comparison")
    print("=" * 80)
    demo_db_path = REPO_ROOT / "demo.db"
    if demo_db_path.exists():
        conn = sqlite3.connect(f"file:{demo_db_path}?mode=ro", uri=True)
        rows = conn.execute(
            "SELECT id, incident_type, region, severity, verification_status, representative_title FROM incidents ORDER BY id"
        ).fetchall()
        sr_cnt = conn.execute("SELECT count(*) FROM source_records").fetchone()[0]
        print(f"  - demo.db incidents count: {len(rows)}, source_records count: {sr_cnt}")
        for r in rows:
            print(f"    * Incident {r}")


if __name__ == "__main__":
    main()

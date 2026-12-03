#!/usr/bin/env python3
"""Re-compute the 한반도 긴장도 지수 every hour over the last 7 days from the LOCAL database (T28 Step 5). Read-only.

Writes the stage distribution, every rise (with reasons) and, for the five strongest rises, the alert-grade incidents
that were real news around the same time - raw material for the hit / over-sensitive / under-sensitive judgement.
Market history comes from Yahoo Finance (an existing source) when the machine is online; otherwise the market
indicator is reported as 축적 중 and the run says so.

Usage:  python scripts/replay_tension_7d.py [--hours 168] [--scope korea_impact] [--no-market] [--out evidence/t28/tension_7d_local.txt]
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

import war_alarm.api  # noqa: E402,F401  (resolves the web/api import cycle before the analysis modules)
from war_alarm.analysis.tension_index import LEVEL_LABELS, METHOD_VERSION, TENSION_CONSTANTS  # noqa: E402
from war_alarm.analysis.tension_inputs import iter_tension_history  # noqa: E402
from war_alarm.config import get_settings  # noqa: E402

KST = timezone(timedelta(hours=9))
ABBR = {"news": "보도", "military": "군용", "gps": "GPS", "maritime": "해상", "market": "시장", "seismic": "지진"}
STATE_MARK = {"normal": ".", "elevated": "e", "spike": "S", "insufficient": "-"}


def kst(dt: datetime) -> str:
    return dt.astimezone(KST).strftime("%m-%d %H:%M")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--hours", type=int, default=168)
    ap.add_argument("--scope", default="korea_impact")
    ap.add_argument("--no-market", action="store_true")
    ap.add_argument("--out", type=Path, default=REPO_ROOT / "evidence/t28/tension_7d_local.txt")
    args = ap.parse_args()

    settings = get_settings()
    engine = create_engine(settings.database_url, pool_pre_ping=True)
    market: dict = {}
    market_note = "Yahoo Finance 30일 일봉 사용"
    if not args.no_market:
        try:
            from war_alarm.monitoring.telemetry_signals import fetch_market_history_30d

            market = fetch_market_history_30d(settings=settings, window="30d", use_cache=False)
        except Exception as exc:  # offline: keep going, say so
            market_note = f"시장 이력 수신 실패({type(exc).__name__}) — 시장 지표는 축적 중으로 처리"
    if not market:
        market_note = "시장 이력 없음(오프라인 또는 --no-market) — 시장 지표는 축적 중으로 처리"

    with Session(engine) as session:
        series = iter_tension_history(session, scope=args.scope, hours=args.hours, market_history=market)
        snap = session.execute(
            text("select count(*), min(recorded_at), max(recorded_at) from telemetry_snapshots where scope = :s and recorded_at > now() - make_interval(hours => :h)"),
            {"s": args.scope, "h": args.hours + 168},
        ).one()
        inc_counts = session.execute(
            text(
                "select severity, count(*) from incidents where status in ('active','updated') "
                "and coalesce(event_time, last_observed_at) > now() - make_interval(hours => :h) group by 1 order by 1"
            ),
            {"h": args.hours},
        ).all()

        def real_incidents(t: datetime) -> list[tuple]:
            return session.execute(
                text(
                    "select id, severity, incident_type, coalesce(event_time, last_observed_at), representative_title "
                    "from incidents where status in ('active','updated') and severity in ('critical','high') "
                    "and coalesce(event_time, last_observed_at) between :a and :b order by 4"
                ),
                {"a": t - timedelta(hours=6), "b": t + timedelta(hours=3)},
            ).all()

        lines: list[str] = []
        w = lines.append
        w(f"# 한반도 긴장도 지수 — 로컬 7일 재생 ({METHOD_VERSION}, scope={args.scope})")
        w(f"# 생성 {datetime.now(KST).strftime('%Y-%m-%d %H:%M KST')} · 로컬 DB 읽기 전용 · 시간 단위 재계산 {len(series)}점 ({kst(series[0][0])} ~ {kst(series[-1][0])} KST)")
        w(f"# 센서 스냅샷(기준선 포함 최근 {args.hours + 168}h): {snap[0]}개, {kst(snap[1]) if snap[1] else '-'} ~ {kst(snap[2]) if snap[2] else '-'} KST")
        w("# 재생 구간 사건(active/updated): " + ", ".join(f"{k} {v}" for k, v in inc_counts))
        w(f"# 시장: {market_note}")
        w("# 한계: 지진 플래그는 USGS 24h 피드만 있어 재생 불가(항상 축적 중), 보도는 event_time 없는 사건에 현재 last_observed_at을 써 근사")
        w("# 기호: . 정상  e 상승  S 급등  - 축적 중   (순서: 보도 군용 GPS 해상 시장 지진)")
        w("")
        dist = Counter(r.level for _, r in series)
        w("## 1. 단계 분포 (시간 비율)")
        for lv in range(5):
            n = dist.get(lv, 0)
            w(f"단계 {lv} {LEVEL_LABELS[lv]:<3} {n:>4}시간  {n / len(series) * 100:5.1f}%  " + "#" * round(n / len(series) * 40))
        gap_hours = Counter()
        for _, r in series:
            for g in r.data_gaps:
                gap_hours[g["label"]] += 1
        w("")
        w("## 2. 지표별 '축적 중'(단계 계산 제외) 시간 수")
        for k in ABBR.values():
            label = {"보도": "보도", "군용": "군용 항공", "GPS": "GPS 교란", "해상": "해상", "시장": "시장", "지진": "지진 플래그"}[k]
            w(f"{label:<8} {gap_hours.get(label, 0):>4}/{len(series)}h")
        w("")
        w("## 3. 시간별 (KST)")
        w("시각          단계  보도 군용 GPS 해상 시장 지진  대표 근거")
        for t, r in series:
            marks = " ".join(f"{STATE_MARK[s.state]:^3}" for s in r.subindicators)
            top = r.reasons[0]["text"] if r.reasons else ""
            w(f"{kst(t)}  {r.level} {r.label:<2} {marks}  {top[:70]}")
        w("")
        rises: list[tuple[int, int, datetime, object]] = []
        prev = None
        for t, r in series:
            if prev is not None and r.level > prev.level:
                rises.append((r.level - prev.level, r.level, t, r))
            prev = r
        w(f"## 4. 상승 시점 {len(rises)}건 (직전 시간 대비 단계가 올라간 순간)")
        for jump, lv, t, r in rises:
            w(f"{kst(t)}  → {lv}단계 {r.label} (+{jump})  규칙: {r.rule}")
            for rs in r.reasons:
                w(f"    · {rs['text']}")
        w("")
        w("## 5. 상승 상위 5개와 같은 시점의 실제 사건 (심각·경계, 직전 6h~직후 3h)")
        top5 = sorted(rises, key=lambda x: (-x[1], -x[0], x[2]))[:5]
        for _jump, lv, t, r in top5:
            w(f"### {kst(t)} → {lv}단계 {r.label}")
            for rs in r.reasons:
                w(f"  지수 근거: {rs['text']}")
            inc = real_incidents(t)
            w(f"  같은 시간대 실제 심각·경계 사건 {len(inc)}건")
            for i in inc[:8]:
                w(f"    #{i[0]} [{i[1]}] {kst(i[3])} {i[2]} — {str(i[4])[:80]}")
            if not inc:
                w("    (같은 시간대 심각·경계 사건 없음 — 센서 단독 신호)")
        w("")
        w("## 6. 적용된 상수")
        for k, v in TENSION_CONSTANTS.items():
            w(f"{k} = {v}")
        out = "\n".join(lines) + "\n"
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(out, encoding="utf-8")
    print(f"wrote {args.out} ({len(series)} hourly points, {len(rises)} rises)")
    print(out[: out.index("## 3.")])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

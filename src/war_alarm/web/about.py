"""Numbers for the public `/about` page (T20 Step 6). Nothing here is hard-coded: every figure is read at request time.

If a source of evidence is missing (e.g. the benchmark file is not shipped in the container) the card is *omitted*, so
the page can never show a number without evidence behind it.
"""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from war_alarm.db.models import Source, SourceRecord

REPO_ROOT = Path(__file__).resolve().parents[3]
BENCHMARK_PATH = REPO_ROOT / "evidence" / "t14_benchmark_after_t19.txt"

_FP_RE = re.compile(
    r"^(?P<name>pre_t14_baseline|t14_deterministic|t14_hybrid_gemini):\s*FP_map=(?P<hit>\d+)/(?P<total>\d+)\s*\((?P<pct>[0-9.]+)%\)",
    re.MULTILINE,
)


def load_map_fp_benchmark(path: Path | None = None) -> dict[str, Any] | None:
    """Map false-positive rate before T14 vs the final hybrid (rules + AI), parsed from the measured evidence file."""
    target = path or BENCHMARK_PATH
    try:
        text = target.read_text(encoding="utf-8")
    except OSError:
        return None
    found = {m.group("name"): m for m in _FP_RE.finditer(text)}
    before, after = found.get("pre_t14_baseline"), found.get("t14_hybrid_gemini")
    if before is None or after is None:
        return None
    return {
        "before_pct": float(before.group("pct")),
        "after_pct": float(after.group("pct")),
        "cases": int(after.group("total")),
        "source_file": target.name,
    }


def _fmt_pct(value: float) -> str:
    return f"{value:.0f}%" if value == int(value) else f"{value:.1f}%"


def build_about_cards(
    session: Session,
    *,
    snapshot_interval_sec: int,
    benchmark_path: Path | None = None,
) -> list[dict[str, str]]:
    enabled_sources = int(session.scalar(select(func.count()).select_from(Source).where(Source.is_enabled.is_(True))) or 0)
    records = int(session.scalar(select(func.count()).select_from(SourceRecord)) or 0)
    minutes = snapshot_interval_sec / 60
    interval_text = f"{minutes:.0f}분" if minutes >= 1 and minutes == int(minutes) else f"{snapshot_interval_sec}초"
    cards = [
        {"key": "sources", "value": f"{enabled_sources:,}", "label": "활성 수집 출처", "note": "뉴스·공공 API·센서"},
        {"key": "records", "value": f"{records:,}", "label": "누적 분석 기사", "note": "수집 후 정규화된 원문 기록"},
        {"key": "interval", "value": interval_text, "label": "센서 스냅샷 주기", "note": "군용기·선박·시장 신호"},
    ]
    bench = load_map_fp_benchmark(benchmark_path)
    if bench is not None:
        cards.append(
            {
                "key": "benchmark",
                "value": f"{_fmt_pct(bench['before_pct'])} → {_fmt_pct(bench['after_pct'])}",
                "label": "지도 오탐 벤치마크",
                "note": f"사례 {bench['cases']}건 · 규칙+AI 이중 검증 · 측정 증거 파일 기반",
            }
        )
    return cards

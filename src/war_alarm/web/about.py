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


def build_tension_doc() -> dict[str, Any]:
    """Rows for the `/about#tension` methodology section, generated from the live constants so page and rules cannot drift."""
    from war_alarm.analysis.tension_index import (
        DISCLAIMER,
        METHOD_VERSION,
        PUNGGYE_RI_LAT,
        PUNGGYE_RI_LON,
        PUNGGYE_RI_SOURCE,
        TENSION_CONSTANTS as K,
    )

    return {
        "disclaimer": DISCLAIMER,
        "method_version": METHOD_VERSION,
        "indicators": [
            {
                "name": "보도",
                "source": "WAR ALARM이 수집한 사건(RSS·공공 API) 중 군사·안보 영역(사이버·재난·보건 제외)",
                "rule": (
                    f"최근 {K['news_window_hours']}시간 군사·안보 경보급 점수(심각×{K['news_points_critical']:.0f} + 경계×{K['news_points_high']:.0f})가 "
                    f"{K['news_baseline_days']}일 하루 평균의 {K['news_elevated_ratio']:.0f}배 이상이고 {K['news_elevated_min_points']:.0f}점 이상이면 상승, "
                    f"{K['news_spike_ratio']:.0f}배·{K['news_spike_min_points']:.0f}점 이상이면 급등. 수집 {K['news_min_coverage_days']:.0f}일 미만이면 제외"
                ),
            },
            {
                "name": "군용 항공",
                "source": "adsb.fi / adsb.lol 공개 군용기 ADS-B 스냅샷",
                "rule": (
                    f"최근 {K['mil_recent_hours']}시간 평균 대수 ÷ {K['mil_baseline_days']}일 중앙값이 {K['mil_elevated_ratio']:.0f}배 이상(최소 {K['mil_elevated_min_count']:.0f}대)이면 상승, "
                    f"{K['mil_spike_ratio']:.0f}배(최소 {K['mil_spike_min_count']:.0f}대) 이상이면 급등. 기준선 스냅샷 {K['mil_min_baseline_snapshots']}개 미만이면 제외"
                ),
            },
            {
                "name": "GPS 교란",
                "source": "ADS-B 위치 정확도(NACp) — 상황판의 GPS 교란 지수",
                "rule": f"교란 의심(평시 2배 이상, 표본 20대 이상)이면 상승, 평시 {K['gps_spike_ratio']:.0f}배 이상이면 급등. 표본·기준선 부족이면 제외",
            },
            {
                "name": "해상",
                "source": "AISStream · Global Fishing Watch · GICOMS KODIS 스냅샷(군함·SAR 미송출·연안 선박)",
                "rule": f"시간 단위 평균에 7일 기준선 z-score/증감률 규칙을 적용(표본 {K['maritime_min_samples']}개 미만 제외, 현재값 {K['maritime_min_current']:.0f} 미만은 정상 처리). 해상 지표는 단독으로 '상승'까지만 반영하고 급등으로 올리지 않습니다",
            },
            {
                "name": "시장",
                "source": "Yahoo Finance 30일 일봉(원/달러 KRW=X, 코스피 ^KS11)",
                "rule": (
                    f"일간 변동률 ÷ 직전 30일 일간 변동률 표준편차(z). 원화 약세·코스피 하락 방향만 보며 |z| ≥ {K['market_elevated_z']:.0f} 상승, ≥ {K['market_spike_z']:.0f} 급등. "
                    f"단독 판정은 '상승'까지만 반영해 시장 하나만으로는 '주의'가 되지 않습니다. 변동률 표본 {K['market_min_returns']}개 미만이면 제외"
                ),
            },
            {
                "name": "지진 플래그",
                "source": "USGS 24시간 지진 피드(M2.5+)",
                "rule": (
                    f"풍계리 핵실험장({PUNGGYE_RI_LAT}°N {PUNGGYE_RI_LON}°E) 반경 {K['seismic_radius_km']:.0f}km 안, 깊이 ≤ {K['seismic_max_depth_km']:.0f}km, 규모 ≥ {K['seismic_min_mag']} 이면 급등 + "
                    "\"핵실험 의심(미확인)\". 같은 시간대 '인공지진·핵실험' 보도가 있으면 \"보도 확인\" 표시"
                ),
                "note": f"좌표 근거: {PUNGGYE_RI_SOURCE}",
            },
        ],
        "levels": [
            {"level": "심각 (4)", "rule": "지진 플래그 + 보도 확인, 또는 보도 급등을 포함한 급등 3개 이상"},
            {"level": "경계 (3)", "rule": "지진 플래그, 또는 보도 급등 + 센서(군용 항공·GPS·해상) 급등 1개 이상"},
            {"level": "주의 (2)", "rule": "보도·군용 항공·GPS·지진 중 하나 이상이 상승 이상이면서, 상승 이상이 2개 이상이거나 급등이 1개. 시장·해상만 오른 경우는 관심까지"},
            {"level": "관심 (1)", "rule": "상승 1개"},
            {"level": "정상 (0)", "rule": "그 외"},
        ],
    }

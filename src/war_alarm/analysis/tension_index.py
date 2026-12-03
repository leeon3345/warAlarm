"""한반도 긴장도 지수 v1 (T28) — pure rule-based cross-check of already-collected signals.

This module does **no** I/O: ``compute_tension(inputs, now=...)`` maps pre-assembled inputs
(see :mod:`war_alarm.analysis.tension_inputs`) to a level 0-4, up to three human-readable reasons, six sub-indicator
states and the list of indicators that had to be left out for lack of a baseline.

It is NOT a probability and NOT a prediction: nothing here is calibrated against ground truth, so every rule is an
"is this unusual compared with the last days?" check. The level is a cross-check count, never a percentage.

All thresholds live in :data:`TENSION_CONSTANTS` / the ``*_`` constants below, in one place, so they can be tuned
without touching the rules.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
import math
from typing import Any

from war_alarm.analysis.evidence import build_evidence as _evidence
from war_alarm.analysis.evidence import iso_utc as _iso
from war_alarm.domain.keys import ensure_utc

METHOD_VERSION = "tension-v1.0"
DISCLAIMER = "평소 대비 이상 신호의 교차 확인이며 예측·확률이 아닙니다"

# --- sub-indicator states -------------------------------------------------------------------------------------
NORMAL = "normal"
ELEVATED = "elevated"
SPIKE = "spike"
INSUFFICIENT = "insufficient"
_STATE_RANK = {INSUFFICIENT: -1, NORMAL: 0, ELEVATED: 1, SPIKE: 2}
STATE_LABELS = {NORMAL: "정상", ELEVATED: "상승", SPIKE: "급등", INSUFFICIENT: "축적 중"}

# --- overall levels -------------------------------------------------------------------------------------------
LEVEL_LABELS = {0: "정상", 1: "관심", 2: "주의", 3: "경계", 4: "심각"}

SUB_KEYS = ("news", "military", "gps", "maritime", "market", "seismic")
SUB_LABELS = {
    "news": "보도",
    "military": "군용 항공",
    "gps": "GPS 교란",
    "maritime": "해상",
    "market": "시장",
    "seismic": "지진 플래그",
}
# Physical sensors. A lone spike here can never push the overall level above 주의(2).
SENSOR_KEYS = ("military", "gps", "maritime")
CORE_KEYS = ("news", "military", "gps", "seismic")  # 주의 이상을 만들 수 있는 지표(시장·해상 제외)
# Order in which reasons are listed when several indicators are at the same state.
_REASON_PRIORITY = ("seismic", "news", "gps", "military", "maritime", "market")

# --- tunable constants (one place) ----------------------------------------------------------------------------
TENSION_CONSTANTS: dict[str, Any] = {
    # 보도: 24h 경보급(critical×25 + high×8) 점수 vs 7일 하루 평균 점수. 절대 하한이 있어 기준선이 0이어도 사건 1건에 올라가지 않는다.
    "news_window_hours": 24,
    "news_baseline_days": 7,
    "news_min_coverage_days": 3.0,
    "news_elevated_ratio": 2.0,
    "news_spike_ratio": 3.0,
    "news_elevated_min_points": 16.0,  # critical 1건(25) 또는 high 2건(16) 이상
    "news_spike_min_points": 50.0,  # critical 2건 또는 critical 1 + high 4
    "news_points_critical": 25.0,
    "news_points_high": 8.0,
    # 보도 범위: 기존 위험 영역 분류(classify_risk_domain)의 '군사·안보' 사건만 센다. 사이버 침해·재난·보건 사건은 안전 점수에는 들어가지만
    # 한반도 긴장도에는 넣지 않는다(로컬 7일 재생에서 우체국 해킹·방콕 정유공장 화재가 보도 급등을 만들었음).
    "news_domain_key": "war_military",
    # 군용 항공: 최근 6h `military_count` 평균 vs 7일 중앙값.
    "mil_recent_hours": 6,
    "mil_baseline_days": 7,
    "mil_min_baseline_snapshots": 24,
    "mil_min_recent_snapshots": 3,
    "mil_baseline_floor": 1.0,
    "mil_elevated_ratio": 2.0,
    "mil_spike_ratio": 3.0,
    "mil_elevated_min_count": 3.0,
    "mil_spike_min_count": 5.0,
    # GPS 교란: sensor_insight.summarize_gps 결과를 그대로 매핑(suspect=평시 ×2 이상) + 4배 이상이면 급등.
    "gps_spike_ratio": 4.0,
    # 해상: 시간 단위 평균 시계열에 `_compute_metric_summary` 규칙을 적용. 표본 24개 미만이면 해당 지표 제외.
    "maritime_min_samples": 24,
    "maritime_min_current": 2.0,
    # 소표본 정수 지표(군함 1→3척 등)가 z≈1.3에서도 급등으로 찍히던 것을 막는 2차 확인: z와 증감률을 모두 만족해야 한다.
    "maritime_elevated_z": 1.8,
    "maritime_spike_z": 2.5,
    "maritime_min_delta_pct": 50.0,
    # T28B Step 8: 해상 지표는 단독으로 급등까지 올리지 않는다(어선·군함 소표본 변동이 로컬 7일 재생에서 급등 → 주의를 만들었음).
    "maritime_max_state": "elevated",
    # 시장: 일간 변동률 / 직전 30일 일간 변동률 표준편차. 원화 약세(원/달러↑)·코스피 하락 방향만 본다.
    "market_min_returns": 15,
    "market_elevated_z": 2.0,
    "market_spike_z": 3.0,
    # T28B Step 8: 시장은 비안보 요인으로도 움직이므로 단독으로 '주의'를 만들 수 없게 상승까지만 반영한다.
    "market_max_state": "elevated",
    # 지진 플래그: 풍계리 핵실험장 인근 얕은 지진.
    "seismic_max_depth_km": 10.0,
    "seismic_min_mag": 2.5,
    "seismic_radius_km": 50.0,
    "seismic_news_confirm_before_hours": 6,
    "seismic_news_confirm_after_hours": 24,
    # 종합 단계
    "level_critical_min_spikes": 3,
}

# 풍계리(Punggye-ri) 핵실험장 — 길주군 만탑산 일대. 공개 자료(USGS 2017-09-03 M6.3 진앙 ≈ 41.30°N 129.07°E,
# 위키피디아/CTBTO 보고 갱도 위치 ≈ 41.28°N 129.08°E)를 종합해 41.28°N 129.08°E를 중심으로 쓰고, USGS 진앙 오차(수 km~20 km)와
# 소규모 사건의 위치 불확실성을 감안해 반경 50 km를 둔다. 좌표/반경은 위 TENSION_CONSTANTS와 함께 조정 가능.
PUNGGYE_RI_LAT = 41.28
PUNGGYE_RI_LON = 129.08
PUNGGYE_RI_SOURCE = "USGS 2017-09-03 북한 핵실험 진앙·CTBTO 공개 보고(풍계리 만탑산 일대), 오차 감안 반경 50km"

MIL_ADSB_LIMIT = "ADS-B에는 북·중·러 군용기가 거의 보이지 않아 미·한 군용기 중심의 가시 범위입니다"

# Evidence sources (all https; shown as "근거 보기" links).
SRC_YAHOO = "https://finance.yahoo.com/quote/{symbol}"
SRC_USGS = "https://earthquake.usgs.gov/earthquakes/map/"
SRC_ADSB_FI = "https://adsb.fi/"
SRC_ADSB_LOL = "https://adsb.lol/"


def c(key: str) -> Any:
    return TENSION_CONSTANTS[key]


# =====================================================================================================================
# Inputs
# =====================================================================================================================
@dataclass(frozen=True)
class NewsInput:
    """Alert-grade incident score in the last window vs the 7-day daily average (reuses the safety-score weights)."""

    window_points: float
    baseline_daily_points: float
    window_counts: Mapping[str, int]
    baseline_counts: Mapping[str, int]
    coverage_days: float
    top_incidents: Sequence[Mapping[str, Any]] = ()


@dataclass(frozen=True)
class MilitaryInput:
    recent_avg: float | None
    recent_snapshots: int
    baseline_median: float | None
    baseline_snapshots: int
    aircraft: Sequence[Mapping[str, Any]] = ()
    observed_at: datetime | None = None
    source_name: str = "adsb.fi / adsb.lol"


@dataclass(frozen=True)
class GpsInput:
    """The dict returned by ``sensor_insight.summarize_gps`` (state / current / ratio / sample / baseline ...)."""

    summary: Mapping[str, Any]
    observed_at: datetime | None = None


@dataclass(frozen=True)
class MaritimeInput:
    """``metric key -> _compute_metric_summary(...)`` dicts (+ an optional label/unit table)."""

    metrics: Mapping[str, Mapping[str, Any]]
    observed_at: datetime | None = None


@dataclass(frozen=True)
class MarketInput:
    """Daily closes, oldest first: ``key -> [(date, close), ...]`` for ``usd_krw`` and ``kospi``."""

    series: Mapping[str, Sequence[tuple[str, float]]]
    observed_at: datetime | None = None


@dataclass(frozen=True)
class SeismicEvent:
    event_id: str
    lat: float
    lon: float
    mag: float
    depth_km: float | None
    time: datetime | None
    place: str = ""
    url: str | None = None


@dataclass(frozen=True)
class SeismicInput:
    events: Sequence[SeismicEvent]
    news_confirmations: Sequence[Mapping[str, Any]] = ()
    feed_ok: bool = True
    observed_at: datetime | None = None


@dataclass(frozen=True)
class TensionInputs:
    scope: str = "korea_impact"
    news: NewsInput | None = None
    military: MilitaryInput | None = None
    gps: GpsInput | None = None
    maritime: MaritimeInput | None = None
    market: MarketInput | None = None
    seismic: SeismicInput | None = None


# =====================================================================================================================
# Outputs
# =====================================================================================================================
@dataclass(frozen=True)
class Subindicator:
    key: str
    label: str
    state: str
    headline: str  # short sentence used in `reasons`
    reason: str  # one-line rationale shown under the chip
    evidence: dict[str, Any] = field(default_factory=dict)
    metrics: dict[str, Any] = field(default_factory=dict)

    @property
    def state_label(self) -> str:
        return STATE_LABELS[self.state]

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "state": self.state,
            "state_label": self.state_label,
            "headline": self.headline,
            "reason": self.reason,
            "evidence": self.evidence,
            "metrics": self.metrics,
        }


@dataclass(frozen=True)
class TensionResult:
    level: int
    label: str
    reasons: list[dict[str, str]]
    subindicators: list[Subindicator]
    data_gaps: list[dict[str, str]]
    computed_at: datetime
    method_version: str = METHOD_VERSION
    scope: str = "korea_impact"
    rule: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "label": self.label,
            "reasons": self.reasons,
            "subindicators": [s.to_dict() for s in self.subindicators],
            "data_gaps": self.data_gaps,
            "computed_at": self.computed_at.isoformat().replace("+00:00", "Z"),
            "method_version": self.method_version,
            "scope": self.scope,
            "rule": self.rule,
            "disclaimer": DISCLAIMER,
        }


# =====================================================================================================================
# helpers
# =====================================================================================================================
def _insufficient(key: str, why: str, evidence: dict[str, Any] | None = None) -> Subindicator:
    return Subindicator(
        key=key,
        label=SUB_LABELS[key],
        state=INSUFFICIENT,
        headline=f"{SUB_LABELS[key]}: 기준선 축적 중",
        reason=why,
        evidence=evidence or {},
    )


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


# =====================================================================================================================
# 1. 보도
# =====================================================================================================================
def _eval_news(inp: NewsInput | None, now: datetime) -> Subindicator:
    key = "news"
    if inp is None:
        return _insufficient(key, "보도 입력 없음")
    base = max(0.0, inp.baseline_daily_points)
    if inp.coverage_days < c("news_min_coverage_days"):
        return _insufficient(
            key,
            f"수집 {inp.coverage_days:.1f}일째 — 7일 기준선은 {c('news_min_coverage_days'):.0f}일 이상 수집 뒤 사용합니다",
            _evidence(
                source_name="WAR ALARM 수집 사건(경보급)",
                source_url=None,
                observed_at=now,
                facts=[("수집 기간", f"{inp.coverage_days:.1f}일")],
            ),
        )
    pts = inp.window_points
    ratio = pts / base if base > 0 else None
    state = NORMAL
    if pts >= c("news_spike_min_points") and (base <= 0 or pts >= c("news_spike_ratio") * base):
        state = SPIKE
    elif pts >= c("news_elevated_min_points") and (base <= 0 or pts >= c("news_elevated_ratio") * base):
        state = ELEVATED
    wc = inp.window_counts
    count_txt = f"심각 {wc.get('critical', 0)}·경계 {wc.get('high', 0)}"
    base_txt = f"7일 하루 평균 {base:.1f}점"
    ratio_txt = f"{ratio:.1f}배" if ratio is not None else "기준선 0"
    headline = f"보도: 최근 24h 군사·안보 경보급 점수 {pts:.0f}점 (평소 하루 {base:.1f}점의 {ratio_txt})" if ratio is not None else f"보도: 최근 24h 군사·안보 경보급 점수 {pts:.0f}점 (7일 평균 0점)"
    reason = f"최근 24시간 군사·안보 경보급 사건 {count_txt} → {pts:.0f}점 · {base_txt} ({ratio_txt})"
    evidence = _evidence(
        source_name="WAR ALARM 수집 사건(RSS·공공 API)",
        source_url=None,
        observed_at=now,
        facts=[
            ("24h 점수", f"{pts:.1f}점 (심각×{c('news_points_critical'):.0f} + 경계×{c('news_points_high'):.0f})"),
            ("7일 하루 평균", f"{base:.2f}점"),
            ("24h 사건 수", count_txt),
            ("범위", "군사·안보 영역 경보급 사건(사이버·재난·보건 제외)"),
            ("수집 기간", f"{inp.coverage_days:.1f}일"),
        ],
        records=[
            {"title": str(i.get("title") or ""), "detail": str(i.get("detail") or ""), "url": i.get("url")}
            for i in list(inp.top_incidents)[:5]
        ],
    )
    return Subindicator(
        key=key,
        label=SUB_LABELS[key],
        state=state,
        headline=headline,
        reason=reason,
        evidence=evidence,
        metrics={"window_points": round(pts, 1), "baseline_daily_points": round(base, 2), "ratio": round(ratio, 2) if ratio is not None else None},
    )


# =====================================================================================================================
# 2. 군용 항공
# =====================================================================================================================
def _eval_military(inp: MilitaryInput | None, now: datetime) -> Subindicator:
    key = "military"
    if inp is None:
        return _insufficient(key, f"군용기 스냅샷 없음 · {MIL_ADSB_LIMIT}")
    ev = _evidence(
        source_name=inp.source_name,
        source_url=SRC_ADSB_FI,
        observed_at=inp.observed_at or now,
        facts=[
            ("최근 6시간 평균", f"{inp.recent_avg:.1f}대 (스냅샷 {inp.recent_snapshots}개)" if inp.recent_avg is not None else "없음"),
            ("7일 중앙값", f"{inp.baseline_median:.1f}대 (스냅샷 {inp.baseline_snapshots}개)" if inp.baseline_median is not None else "기준선 수집 중"),
            ("한계", MIL_ADSB_LIMIT),
        ],
        records=[
            {
                "title": f"{a.get('callsign') or a.get('hex') or '?'} ({a.get('aircraft_type') or 'MIL'})",
                "detail": f"{a.get('description') or ''} · {a.get('lat')}, {a.get('lon')}",
                "url": None,
            }
            for a in list(inp.aircraft)[:8]
        ],
    )
    if inp.baseline_snapshots < c("mil_min_baseline_snapshots"):
        return _insufficient(
            key,
            f"기준선 수집 중 {inp.baseline_snapshots}/{c('mil_min_baseline_snapshots')}개 · {MIL_ADSB_LIMIT}",
            ev,
        )
    if inp.recent_avg is None or inp.recent_snapshots < c("mil_min_recent_snapshots"):
        return _insufficient(key, f"최근 6시간 스냅샷 {inp.recent_snapshots}개(최소 {c('mil_min_recent_snapshots')}개 필요) · {MIL_ADSB_LIMIT}", ev)
    base = max(float(inp.baseline_median or 0.0), c("mil_baseline_floor"))
    ratio = inp.recent_avg / base
    state = NORMAL
    if ratio >= c("mil_spike_ratio") and inp.recent_avg >= c("mil_spike_min_count"):
        state = SPIKE
    elif ratio >= c("mil_elevated_ratio") and inp.recent_avg >= c("mil_elevated_min_count"):
        state = ELEVATED
    return Subindicator(
        key=key,
        label=SUB_LABELS[key],
        state=state,
        headline=f"군용기 평소의 {ratio:.1f}배 (최근 6시간 평균 {inp.recent_avg:.1f}대)",
        reason=f"최근 6시간 평균 {inp.recent_avg:.1f}대 · 7일 중앙값 {base:.1f}대 (평소의 {ratio:.1f}배) · {MIL_ADSB_LIMIT}",
        evidence=ev,
        metrics={"recent_avg": round(inp.recent_avg, 2), "baseline_median": round(base, 2), "ratio": round(ratio, 2)},
    )


# =====================================================================================================================
# 3. GPS 교란
# =====================================================================================================================
def _eval_gps(inp: GpsInput | None, now: datetime) -> Subindicator:
    key = "gps"
    if inp is None:
        return _insufficient(key, "GPS 교란 입력 없음")
    s = inp.summary
    state_raw = str(s.get("state") or "insufficient")
    sample = int(s.get("sample") or 0)
    ratio = s.get("ratio")
    baseline_snaps = int(s.get("baseline_snapshots") or 0)
    needed = int(s.get("baseline_needed") or 0)
    ev = _evidence(
        source_name="ADS-B NACp(adsb.fi / adsb.lol)",
        source_url=SRC_ADSB_FI,
        observed_at=inp.observed_at or now,
        facts=[
            ("현재 지수", str(s.get("current_text") or "표본 부족")),
            ("기준선(7일 중앙값)", str(s.get("baseline_text") or "기준선 수집 중")),
            ("표본 수", f"{sample}대"),
            ("기준선 스냅샷", f"{baseline_snaps}/{needed}"),
        ],
    )
    if state_raw == "insufficient":
        return _insufficient(key, f"표본 부족 (확인 항공기 {sample}대)", ev)
    if ratio is None:
        return _insufficient(key, f"기준선 수집 중 {baseline_snaps}/{needed} · 표본 {sample}", ev)
    state = NORMAL
    if state_raw == "suspect":
        state = SPIKE if float(ratio) >= c("gps_spike_ratio") else ELEVATED
    return Subindicator(
        key=key,
        label=SUB_LABELS[key],
        state=state,
        headline=f"GPS 교란 지수 평소의 {float(ratio):.1f}배 (표본 {sample}대)",
        reason=f"저정밀(NACp) 항공기 비율 {s.get('current_text')} · 7일 중앙값 {s.get('baseline_text')} (×{float(ratio):.1f}) · 표본 {sample}대",
        evidence=ev,
        metrics={"ratio": round(float(ratio), 2), "sample": sample},
    )


# =====================================================================================================================
# 4. 해상
# =====================================================================================================================
_MARITIME_LABELS = {
    "warship_count": ("군함", "척"),
    "gfw_sar_dark_detections": ("SAR 미송출 선박", "건"),
    "coastal_ais_count": ("연안 AIS 선박", "척"),
}


def _cap_state(level: str, cap: str) -> str:
    """Clamp a sub-indicator state to its configured maximum (normal < elevated < spike)."""
    return cap if _STATE_RANK.get(level, 0) > _STATE_RANK.get(cap, 0) else level


def _eval_maritime(inp: MaritimeInput | None, now: datetime) -> Subindicator:
    key = "maritime"
    if inp is None:
        return _insufficient(key, "해상 입력 없음")
    facts: list[tuple[str, str]] = []
    worst_state = NORMAL
    worst: tuple[str, Mapping[str, Any]] | None = None
    usable = 0
    for mkey, (label, unit) in _MARITIME_LABELS.items():
        summ = inp.metrics.get(mkey)
        if not summ:
            facts.append((label, "수집 없음"))
            continue
        n = int(summ.get("sample_count") or 0)
        cur = summ.get("current")
        base = summ.get("baseline_avg")
        if n < c("maritime_min_samples"):
            facts.append((label, f"기준선 수집 중 {n}/{c('maritime_min_samples')}"))
            continue
        usable += 1
        level = str(summ.get("anomaly_level") or "normal")
        z_val = summ.get("z_score")
        d_pct = summ.get("delta_pct")
        if cur is None or float(cur) < c("maritime_min_current") or z_val is None or d_pct is None:
            level = "normal"
        elif float(d_pct) < c("maritime_min_delta_pct"):
            level = "normal"
        elif level == "spike" and float(z_val) < c("maritime_spike_z"):
            level = "elevated" if float(z_val) >= c("maritime_elevated_z") else "normal"
        elif level == "elevated" and float(z_val) < c("maritime_elevated_z"):
            level = "normal"
        level = _cap_state(level, str(c("maritime_max_state")))
        facts.append((label, f"현재 {cur}{unit} · 7일 평균 {base}{unit} · z={summ.get('z_score')} · 증감 {summ.get('delta_pct')}%"))
        if _STATE_RANK.get(level, 0) > _STATE_RANK[worst_state]:
            worst_state, worst = level, (mkey, summ)
    ev = _evidence(
        source_name="AISStream · GFW · GICOMS KODIS",
        source_url="https://globalfishingwatch.org/",
        observed_at=inp.observed_at or now,
        facts=facts,
    )
    if usable == 0:
        return _insufficient(key, "선박 지표 모두 기준선 수집 중(시간 단위 표본 24개 미만)", ev)
    if worst is None:
        return Subindicator(
            key=key,
            label=SUB_LABELS[key],
            state=NORMAL,
            headline="해상: 평소 범위",
            reason=f"군함·SAR 미송출·연안 선박 {usable}개 지표가 7일 기준선 범위 안",
            evidence=ev,
        )
    mkey, summ = worst
    label, unit = _MARITIME_LABELS[mkey]
    txt = f"{label} {summ.get('current')}{unit} (7일 평균 {summ.get('baseline_avg')}{unit}, z={summ.get('z_score')})"
    return Subindicator(
        key=key,
        label=SUB_LABELS[key],
        state=worst_state,
        headline=f"해상: {txt}",
        reason=txt,
        evidence=ev,
        metrics={"metric": mkey, "current": summ.get("current"), "baseline_avg": summ.get("baseline_avg"), "z_score": summ.get("z_score")},
    )


# =====================================================================================================================
# 5. 시장
# =====================================================================================================================
_MARKET_SPECS = {
    # key: (label, symbol, sign) — sign=+1: a rise is "stress" (원화 약세), sign=-1: a fall is "stress" (코스피 하락)
    "usd_krw": ("원/달러", "KRW=X", +1.0),
    "kospi": ("코스피", "^KS11", -1.0),
}


def daily_returns_pct(series: Sequence[tuple[str, float]]) -> list[tuple[str, float]]:
    """Day-over-day % changes; exact zeros (forward-filled rows) are dropped so they cannot shrink the std."""
    out: list[tuple[str, float]] = []
    for (_, prev), (d, cur) in zip(series, series[1:], strict=False):
        if prev and prev > 0 and cur != prev:
            out.append((d, (cur - prev) / prev * 100.0))
    return out


def market_z_score(series: Sequence[tuple[str, float]]) -> dict[str, Any] | None:
    """z of the latest daily % change against the std of the preceding returns (mean taken as 0). None if too short."""
    rets = daily_returns_pct(series)
    if len(rets) < c("market_min_returns") + 1:
        return None
    hist = [r for _, r in rets[:-1]]
    std = math.sqrt(sum(r * r for r in hist) / len(hist))
    if std < 1e-9:
        return None
    date, latest = rets[-1]
    prev_close = series[-2][1]
    return {"date": date, "pct": latest, "z": latest / std, "std": std, "latest": series[-1][1], "prev": prev_close, "n": len(hist)}


def _eval_market(inp: MarketInput | None, now: datetime) -> Subindicator:
    key = "market"
    if inp is None:
        return _insufficient(key, "시장 이력 없음(Yahoo Finance 응답 대기)")
    facts: list[tuple[str, str]] = []
    records: list[dict[str, Any]] = []
    worst_state = NORMAL
    worst_txt: str | None = None
    worst_z = -1e9
    usable = 0
    for mkey, (label, symbol, sign) in _MARKET_SPECS.items():
        series = inp.series.get(mkey) or []
        z = market_z_score(series)
        if z is None:
            facts.append((f"{label} ({symbol})", "30일 기준선 수집 중"))
            continue
        usable += 1
        stress_z = sign * z["z"]
        direction = "원화 약세" if mkey == "usd_krw" else "하락"
        facts.append(
            (
                f"{label} ({symbol})",
                f"최신 {z['latest']:,.2f} · 전일 {z['prev']:,.2f} · 변동 {z['pct']:+.2f}% · z={stress_z:+.2f} (30일 σ {z['std']:.2f}%)",
            )
        )
        records.append({"title": f"{label} {symbol}", "detail": f"{z['date']} 기준 {z['pct']:+.2f}% (z={stress_z:+.2f})", "url": SRC_YAHOO.format(symbol=symbol)})
        level = NORMAL
        if stress_z >= c("market_spike_z"):
            level = SPIKE
        elif stress_z >= c("market_elevated_z"):
            level = ELEVATED
        level = _cap_state(level, str(c("market_max_state")))
        if level != NORMAL and (_STATE_RANK[level], stress_z) > (_STATE_RANK[worst_state], worst_z):
            worst_state, worst_z = level, stress_z
            worst_txt = f"{label} {z['pct']:+.1f}%({direction}, z={stress_z:.1f})"
    ev = _evidence(
        source_name="Yahoo Finance (비공식 차트 API)",
        source_url=SRC_YAHOO.format(symbol="KRW=X"),
        observed_at=inp.observed_at or now,
        facts=facts,
        records=records,
    )
    if usable == 0:
        return _insufficient(key, "원/달러·코스피 모두 30일 변동률 표본 부족", ev)
    if worst_txt is None:
        return Subindicator(
            key=key,
            label=SUB_LABELS[key],
            state=NORMAL,
            headline="시장: 평소 변동 범위",
            reason="원/달러(원화 약세)·코스피(하락) 일간 변동이 30일 변동폭 범위 안 — 시장은 비안보 요인으로도 움직입니다",
            evidence=ev,
        )
    return Subindicator(
        key=key,
        label=SUB_LABELS[key],
        state=worst_state,
        headline=f"시장: {worst_txt}",
        reason=f"{worst_txt} — 시장은 비안보 요인으로도 움직이므로 단독 근거로 쓰지 않습니다",
        evidence=ev,
        metrics={"z": round(worst_z, 2)},
    )


# =====================================================================================================================
# 6. 지진 플래그
# =====================================================================================================================
def seismic_flags(events: Sequence[SeismicEvent]) -> list[tuple[SeismicEvent, float]]:
    """Events inside the Punggye-ri radius that are shallow and large enough: ``[(event, distance_km)]``."""
    out: list[tuple[SeismicEvent, float]] = []
    for ev in events:
        if ev.mag < c("seismic_min_mag"):
            continue
        if ev.depth_km is None or ev.depth_km > c("seismic_max_depth_km"):
            continue
        dist = haversine_km(PUNGGYE_RI_LAT, PUNGGYE_RI_LON, ev.lat, ev.lon)
        if dist <= c("seismic_radius_km"):
            out.append((ev, dist))
    out.sort(key=lambda t: -t[0].mag)
    return out


def _eval_seismic(inp: SeismicInput | None, now: datetime) -> Subindicator:
    key = "seismic"
    if inp is None or not inp.feed_ok:
        return _insufficient(key, "USGS 지진 피드 응답 없음")
    flags = seismic_flags(inp.events)
    ev_records = [
        {
            "title": f"M{e.mag:.1f} · 깊이 {e.depth_km if e.depth_km is not None else '?'}km · 풍계리에서 {d:.0f}km",
            "detail": f"{e.place} · {_iso(e.time) or '시각 미상'}",
            "url": e.url,
        }
        for e, d in flags
    ]
    facts = [
        ("판정 구역", f"풍계리 ({PUNGGYE_RI_LAT}°N {PUNGGYE_RI_LON}°E) 반경 {c('seismic_radius_km'):.0f}km"),
        ("판정 조건", f"규모 ≥ {c('seismic_min_mag')} · 깊이 ≤ {c('seismic_max_depth_km'):.0f}km"),
        ("좌표 근거", PUNGGYE_RI_SOURCE),
        ("24h 검사 지진", f"{len(inp.events)}건"),
    ]
    if not flags:
        return Subindicator(
            key=key,
            label=SUB_LABELS[key],
            state=NORMAL,
            headline="지진 플래그 없음",
            reason="풍계리 인근 얕은 지진(M2.5 이상) 없음",
            evidence=_evidence(source_name="USGS GeoJSON (2.5_day)", source_url=SRC_USGS, observed_at=inp.observed_at or now, facts=facts, records=[]),
        )
    top, dist = flags[0]
    confirmed = bool(inp.news_confirmations)
    tail = " · 같은 시간대 '인공지진/핵실험' 보도 확인" if confirmed else " · 보도 미확인"
    text = f"풍계리 인근 얕은 지진 M{top.mag:.1f}(깊이 {top.depth_km}km, {dist:.0f}km) — 핵실험 의심(미확인){tail}"
    if confirmed:
        facts.append(("보도 확인", "; ".join(str(n.get("title") or "") for n in list(inp.news_confirmations)[:3])))
    records = list(ev_records) + [
        {"title": str(n.get("title") or ""), "detail": "보도 확인 사건", "url": n.get("url")} for n in list(inp.news_confirmations)[:3]
    ]
    return Subindicator(
        key=key,
        label=SUB_LABELS[key],
        state=SPIKE,
        headline=text,
        reason=text,
        evidence=_evidence(source_name="USGS GeoJSON (2.5_day)", source_url=SRC_USGS, observed_at=inp.observed_at or now, facts=facts, records=records),
        metrics={"mag": top.mag, "depth_km": top.depth_km, "distance_km": round(dist, 1), "news_confirmed": confirmed},
    )


# =====================================================================================================================
# overall level
# =====================================================================================================================
def _decide_level(subs: Mapping[str, Subindicator]) -> tuple[int, str]:
    """First matching rule, top-down. Insufficient indicators are ignored."""
    usable = {k: s for k, s in subs.items() if s.state != INSUFFICIENT}
    spikes = [k for k, s in usable.items() if s.state == SPIKE]
    elevated = [k for k, s in usable.items() if s.state == ELEVATED]
    news_spike = "news" in spikes
    quake = "seismic" in spikes
    quake_confirmed = quake and bool(subs["seismic"].metrics.get("news_confirmed"))
    sensor_spike = any(k in spikes for k in SENSOR_KEYS)

    if quake_confirmed:
        return 4, "지진 플래그 + 보도 확인"
    if news_spike and len(spikes) >= c("level_critical_min_spikes"):
        return 4, f"보도 급등 포함 급등 {len(spikes)}개"
    if quake:
        return 3, "지진 플래그(보도 미확인)"
    if news_spike and sensor_spike:
        return 3, "보도 급등 + 센서 급등"
    # T28B: '주의'는 보도·군용·GPS·지진 중 하나 이상이 상승 이상일 때만. 시장·해상만 오른 경우는 '관심'까지.
    core_hit = any(k in CORE_KEYS for k in (*spikes, *elevated))
    if core_hit and (len(spikes) >= 1 or len(spikes) + len(elevated) >= 2):
        return 2, f"급등 {len(spikes)}개 · 상승 {len(elevated)}개"
    if spikes or elevated:
        return 1, f"상승 {len(spikes) + len(elevated)}개" + ("" if core_hit else " (시장·해상만: 관심까지)")
    return 0, "평소 범위"


def compute_tension(inputs: TensionInputs, *, now: datetime) -> TensionResult:
    """Pure: ``inputs`` → level / reasons / sub-indicators / data gaps. No DB, no network."""
    ref = ensure_utc(now)
    assert ref is not None
    subs: dict[str, Subindicator] = {
        "news": _eval_news(inputs.news, ref),
        "military": _eval_military(inputs.military, ref),
        "gps": _eval_gps(inputs.gps, ref),
        "maritime": _eval_maritime(inputs.maritime, ref),
        "market": _eval_market(inputs.market, ref),
        "seismic": _eval_seismic(inputs.seismic, ref),
    }
    level, rule = _decide_level(subs)
    ranked = sorted(
        (s for s in subs.values() if s.state in (ELEVATED, SPIKE)),
        key=lambda s: (-_STATE_RANK[s.state], _REASON_PRIORITY.index(s.key)),
    )
    reasons = [
        {"key": s.key, "state": s.state, "state_label": s.state_label, "text": s.headline} for s in ranked[:3]
    ]
    gaps = [
        {"key": s.key, "label": s.label, "why": s.reason}
        for s in (subs[k] for k in SUB_KEYS)
        if s.state == INSUFFICIENT
    ]
    return TensionResult(
        level=level,
        label=LEVEL_LABELS[level],
        reasons=reasons,
        subindicators=[subs[k] for k in SUB_KEYS],
        data_gaps=gaps,
        computed_at=ref,
        scope=inputs.scope,
        rule=rule,
    )


__all__ = [
    "DISCLAIMER",
    "LEVEL_LABELS",
    "METHOD_VERSION",
    "MarketInput",
    "MaritimeInput",
    "MilitaryInput",
    "GpsInput",
    "NewsInput",
    "SeismicEvent",
    "SeismicInput",
    "TENSION_CONSTANTS",
    "TensionInputs",
    "TensionResult",
    "Subindicator",
    "compute_tension",
    "daily_returns_pct",
    "haversine_km",
    "market_z_score",
    "seismic_flags",
]

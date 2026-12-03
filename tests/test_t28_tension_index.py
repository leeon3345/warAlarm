"""T28: 한반도 긴장도 지수 v1 - pure rule tests (no DB, no network)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from war_alarm.analysis.tension_index import (
    DISCLAIMER,
    ELEVATED,
    INSUFFICIENT,
    NORMAL,
    SPIKE,
    GpsInput,
    MaritimeInput,
    MarketInput,
    MilitaryInput,
    NewsInput,
    SeismicEvent,
    SeismicInput,
    TensionInputs,
    compute_tension,
    haversine_km,
    market_z_score,
    seismic_flags,
)

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)


# --------------------------------------------------------------------------------------------------- builders
def news(state: str) -> NewsInput:
    pts = {NORMAL: 8.0, ELEVATED: 33.0, SPIKE: 58.0}[state]
    return NewsInput(
        window_points=pts,
        baseline_daily_points=8.0,
        window_counts={"critical": 2 if state == SPIKE else (1 if state == ELEVATED else 0), "high": 1},
        baseline_counts={"critical": 1, "high": 4},
        coverage_days=7.0,
        top_incidents=[{"title": "서해 포격", "detail": "심각 · artillery", "url": "/incidents/7"}],
    )


def military(state: str) -> MilitaryInput:
    avg = {NORMAL: 2.0, ELEVATED: 6.5, SPIKE: 9.3}[state]  # baseline median 3.0
    return MilitaryInput(recent_avg=avg, recent_snapshots=36, baseline_median=3.0, baseline_snapshots=900,
                         aircraft=[{"callsign": "RCH123", "aircraft_type": "C17", "description": "Boeing C-17", "lat": 37.1, "lon": 127.0}])


def gps(state: str) -> GpsInput:
    raw = {NORMAL: "normal", ELEVATED: "suspect", SPIKE: "suspect"}[state]
    ratio = {NORMAL: 1.0, ELEVATED: 2.5, SPIKE: 4.5}[state]
    return GpsInput(summary={"state": raw, "current_text": "30.0%", "baseline_text": "6.0%", "ratio": ratio, "sample": 40,
                             "baseline_snapshots": 100, "baseline_needed": 24})


def maritime(state: str) -> MaritimeInput:
    lvl = {NORMAL: "normal", ELEVATED: "elevated", SPIKE: "spike"}[state]
    return MaritimeInput(metrics={"warship_count": {"sample_count": 120, "current": 5.0, "baseline_avg": 1.5, "z_score": 3.1, "delta_pct": 233.3, "anomaly_level": lvl}})


def _series(daily_pct: list[float], start: float = 1300.0) -> list[tuple[str, float]]:
    out, v = [("2026-11-01", start)], start
    for i, p in enumerate(daily_pct, start=1):
        v = v * (1 + p / 100.0)
        out.append((f"2026-11-{i + 1:02d}", round(v, 4)))
    return out


# alternating +-0.5% history (std ~0.5)
_HIST = [0.5, -0.5] * 10


def market(state: str) -> MarketInput:
    last = {NORMAL: 0.4, ELEVATED: 1.2, SPIKE: 1.8}[state]  # z ~ 0.8 / 2.4 / 3.6
    return MarketInput(series={"usd_krw": _series(_HIST + [last]), "kospi": _series(_HIST + [0.1], 2500.0)})


QUAKE = SeismicEvent("us1", 41.30, 129.07, 4.1, 3.0, NOW - timedelta(hours=2), "Punggye-ri", "https://earthquake.usgs.gov/earthquakes/eventpage/us1")


def seismic(state: str, confirmed: bool = False) -> SeismicInput:
    events = [QUAKE] if state == SPIKE else [SeismicEvent("x", 37.5, 127.0, 3.0, 8.0, NOW, "Seoul")]
    return SeismicInput(events=events, news_confirmations=[{"title": "북한 인공지진 감지", "url": "/incidents/9"}] if confirmed else [])


def build(**states: str | tuple[str, bool] | None) -> TensionInputs:
    """Defaults: everything normal. ``key=None`` -> insufficient (no input / thin baseline)."""
    kw: dict[str, object] = {
        "news": news(NORMAL), "military": military(NORMAL), "gps": gps(NORMAL),
        "maritime": maritime(NORMAL), "market": market(NORMAL), "seismic": seismic(NORMAL),
    }
    fn = {"news": news, "military": military, "gps": gps, "maritime": maritime, "market": market}
    for k, v in states.items():
        if v is None:
            kw[k] = None
        elif k == "seismic":
            kw[k] = seismic(*(v if isinstance(v, tuple) else (v,)))  # type: ignore[arg-type]
        else:
            kw[k] = fn[k](v)  # type: ignore[arg-type]
    return TensionInputs(scope="korea_impact", **kw)  # type: ignore[arg-type]


def level(**states: str | tuple[str, bool] | None) -> int:
    return compute_tension(build(**states), now=NOW).level


# --------------------------------------------------------------------------------------------------- level table
def test_each_state_helper_produces_the_intended_state() -> None:
    res = compute_tension(build(news=SPIKE, military=ELEVATED, gps=SPIKE, maritime=ELEVATED, market=SPIKE, seismic=SPIKE), now=NOW)
    got = {s.key: s.state for s in res.subindicators}
    assert got == {"news": SPIKE, "military": ELEVATED, "gps": SPIKE, "maritime": ELEVATED, "market": ELEVATED, "seismic": SPIKE}


def test_level_normal_when_nothing_unusual() -> None:
    res = compute_tension(build(), now=NOW)
    assert (res.level, res.label) == (0, "정상")
    assert res.reasons == []
    assert res.data_gaps == []


def test_level_1_single_elevated() -> None:
    assert level(military=ELEVATED) == 1
    assert level(market=ELEVATED) == 1


def test_level_2_two_elevated_or_one_spike() -> None:
    assert level(military=ELEVATED, gps=ELEVATED) == 2
    assert level(gps=SPIKE) == 2
    assert level(news=SPIKE) == 2  # a lone news spike (no sensor) stays 주의


def test_level_3_quake_flag_without_news_confirmation() -> None:
    assert level(seismic=SPIKE) == 3


def test_level_3_news_spike_plus_sensor_spike() -> None:
    assert level(news=SPIKE, military=SPIKE) == 3
    assert level(news=SPIKE, gps=SPIKE) == 3


def test_market_spike_is_not_a_sensor_for_the_news_plus_sensor_rule() -> None:
    # 보도 급등 + 시장 급등 = spike 2개 -> 주의(2); markets move for non-security reasons so they do not unlock 경계.
    assert level(news=SPIKE, market=SPIKE) == 2


def test_level_4_quake_with_news_confirmation() -> None:
    assert level(seismic=(SPIKE, True)) == 4


def test_level_4_three_spikes_including_news() -> None:
    assert level(news=SPIKE, military=SPIKE, gps=SPIKE) == 4
    # T28B: market can never count as a spike, so it cannot supply the third spike
    assert level(news=SPIKE, military=SPIKE, market=SPIKE) == 3


def test_three_spikes_without_news_do_not_reach_4() -> None:
    assert level(military=SPIKE, gps=SPIKE, maritime=SPIKE) == 2


@pytest.mark.parametrize("sensor", ["military", "gps", "maritime"])
def test_single_sensor_spike_never_reaches_level_3(sensor: str) -> None:
    assert level(**{sensor: SPIKE}) < 3


def test_all_sensors_spike_without_news_or_quake_stays_below_3() -> None:
    assert level(military=SPIKE, gps=SPIKE, maritime=SPIKE, market=SPIKE) < 3


# --------------------------------------------------------------------------------------------------- insufficient / gaps
def test_insufficient_indicators_are_excluded_and_listed_as_data_gaps() -> None:
    res = compute_tension(build(military=None, gps=None, market=None), now=NOW)
    assert {g["key"] for g in res.data_gaps} == {"military", "gps", "market"}
    assert all(s.state == INSUFFICIENT for s in res.subindicators if s.key in {"military", "gps", "market"})
    assert res.level == 0


def test_insufficient_never_counts_toward_elevated_or_spike() -> None:
    # two elevated would be 주의, but one of them has no baseline -> only 관심
    thin_mil = MilitaryInput(recent_avg=9.0, recent_snapshots=36, baseline_median=3.0, baseline_snapshots=10)
    inp = build(gps=ELEVATED)
    res = compute_tension(TensionInputs(scope="korea_impact", news=inp.news, military=thin_mil, gps=inp.gps,
                                        maritime=inp.maritime, market=inp.market, seismic=inp.seismic), now=NOW)
    mil = next(s for s in res.subindicators if s.key == "military")
    assert mil.state == INSUFFICIENT
    assert res.level == 1
    assert any(g["key"] == "military" for g in res.data_gaps)


def test_news_baseline_needs_three_days_of_coverage() -> None:
    thin = NewsInput(window_points=100.0, baseline_daily_points=0.0, window_counts={"critical": 4, "high": 0},
                     baseline_counts={"critical": 4, "high": 0}, coverage_days=1.2)
    res = compute_tension(TensionInputs(scope="korea_impact", news=thin), now=NOW)
    assert next(s for s in res.subindicators if s.key == "news").state == INSUFFICIENT


def test_gps_without_baseline_is_accumulating_not_normal() -> None:
    g = GpsInput(summary={"state": "normal", "ratio": None, "sample": 40, "baseline_snapshots": 5, "baseline_needed": 24})
    res = compute_tension(TensionInputs(scope="korea_impact", gps=g), now=NOW)
    assert next(s for s in res.subindicators if s.key == "gps").state == INSUFFICIENT


def test_all_missing_gives_level_0_and_six_gaps() -> None:
    res = compute_tension(TensionInputs(scope="korea_impact"), now=NOW)
    assert res.level == 0 and len(res.data_gaps) == 6


# --------------------------------------------------------------------------------------------------- military
def test_military_ratio_and_floor() -> None:
    res = compute_tension(build(military=SPIKE), now=NOW)
    mil = next(s for s in res.subindicators if s.key == "military")
    assert mil.metrics["ratio"] == pytest.approx(3.1, abs=0.01)
    assert "평소의 3.1배" in mil.headline


def test_military_small_absolute_counts_do_not_trigger() -> None:
    # baseline 0.0 (floored to 1.0): 2 aircraft is 2x but below the 3-aircraft floor
    tiny = MilitaryInput(recent_avg=2.0, recent_snapshots=20, baseline_median=0.0, baseline_snapshots=500)
    res = compute_tension(TensionInputs(scope="korea_impact", military=tiny), now=NOW)
    assert next(s for s in res.subindicators if s.key == "military").state == NORMAL


def test_military_reason_states_the_adsb_visibility_limit() -> None:
    for st in (NORMAL, SPIKE):
        mil = next(s for s in compute_tension(build(military=st), now=NOW).subindicators if s.key == "military")
        assert "북·중·러" in mil.reason


# --------------------------------------------------------------------------------------------------- market z-score
def test_market_z_direction_krw_weakness_is_stress_but_krw_strength_is_not() -> None:
    weak = MarketInput(series={"usd_krw": _series(_HIST + [1.8]), "kospi": _series(_HIST + [0.1], 2500.0)})
    strong = MarketInput(series={"usd_krw": _series(_HIST + [-1.8]), "kospi": _series(_HIST + [0.1], 2500.0)})
    assert next(s for s in compute_tension(TensionInputs(scope="korea_impact", market=weak), now=NOW).subindicators if s.key == "market").state == ELEVATED  # T28B: capped at 상승
    assert next(s for s in compute_tension(TensionInputs(scope="korea_impact", market=strong), now=NOW).subindicators if s.key == "market").state == NORMAL


def test_market_z_direction_kospi_fall_is_stress_but_rise_is_not() -> None:
    fall = MarketInput(series={"usd_krw": _series(_HIST + [0.1]), "kospi": _series(_HIST + [-1.8], 2500.0)})
    rise = MarketInput(series={"usd_krw": _series(_HIST + [0.1]), "kospi": _series(_HIST + [1.8], 2500.0)})
    assert next(s for s in compute_tension(TensionInputs(scope="korea_impact", market=fall), now=NOW).subindicators if s.key == "market").state == ELEVATED  # T28B: capped at 상승
    assert next(s for s in compute_tension(TensionInputs(scope="korea_impact", market=rise), now=NOW).subindicators if s.key == "market").state == NORMAL


def test_market_thresholds_2_and_3() -> None:
    assert next(s for s in compute_tension(TensionInputs(scope="korea_impact", market=market(ELEVATED)), now=NOW).subindicators if s.key == "market").state == ELEVATED
    assert next(s for s in compute_tension(TensionInputs(scope="korea_impact", market=market(SPIKE)), now=NOW).subindicators if s.key == "market").state == ELEVATED  # T28B: capped at 상승


def test_market_zero_returns_from_forward_fill_do_not_shrink_the_std() -> None:
    padded = _series(_HIST + [0.0, 0.0, 0.0, 0.0] + [1.2])
    plain = _series(_HIST + [1.2])
    assert market_z_score(padded)["z"] == pytest.approx(market_z_score(plain)["z"], rel=1e-6)  # type: ignore[index]


def test_market_needs_enough_history() -> None:
    assert market_z_score(_series([0.5, -0.5, 1.0])) is None
    thin = MarketInput(series={"usd_krw": _series([0.5, -0.5, 1.0]), "kospi": _series([0.5, -0.5], 2500.0)})
    assert next(s for s in compute_tension(TensionInputs(scope="korea_impact", market=thin), now=NOW).subindicators if s.key == "market").state == INSUFFICIENT


def test_market_reason_has_pct_and_z() -> None:
    mk = next(s for s in compute_tension(build(market=ELEVATED), now=NOW).subindicators if s.key == "market")
    assert "원/달러" in mk.headline and "z=" in mk.headline and "%" in mk.headline


# --------------------------------------------------------------------------------------------------- seismic flag
def _ev(lat: float, lon: float, mag: float, depth: float | None) -> SeismicEvent:
    return SeismicEvent("e", lat, lon, mag, depth, NOW, "t")


def test_seismic_flag_inside_radius_shallow_and_large_enough() -> None:
    assert len(seismic_flags([_ev(41.30, 129.07, 4.0, 3.0)])) == 1


def test_seismic_flag_outside_radius_is_ignored() -> None:
    assert seismic_flags([_ev(37.5665, 126.978, 4.0, 3.0)]) == []  # Seoul
    assert seismic_flags([_ev(41.28, 130.2, 4.0, 3.0)]) == []  # ~95 km east


def test_seismic_flag_depth_and_magnitude_limits() -> None:
    assert seismic_flags([_ev(41.3, 129.1, 4.0, 10.0)])  # depth == 10 km still counts
    assert seismic_flags([_ev(41.3, 129.1, 4.0, 10.1)]) == []
    assert seismic_flags([_ev(41.3, 129.1, 2.5, 5.0)])  # mag == 2.5 counts
    assert seismic_flags([_ev(41.3, 129.1, 2.4, 5.0)]) == []
    assert seismic_flags([_ev(41.3, 129.1, 4.0, None)]) == []  # unknown depth is not assumed shallow


def test_seismic_radius_boundary() -> None:
    d = haversine_km(41.28, 129.08, 41.28, 129.08 + 0.6)
    assert 45 < d < 55  # sanity: 0.6 deg lon at 41N ~ 50 km


def test_seismic_flag_text_is_unconfirmed_and_marks_news_confirmation() -> None:
    plain = next(s for s in compute_tension(build(seismic=SPIKE), now=NOW).subindicators if s.key == "seismic")
    assert "핵실험 의심(미확인)" in plain.headline and "보도 미확인" in plain.headline
    conf = next(s for s in compute_tension(build(seismic=(SPIKE, True)), now=NOW).subindicators if s.key == "seismic")
    assert "보도 확인" in conf.headline and conf.metrics["news_confirmed"] is True
    assert any(r["url"] == "https://earthquake.usgs.gov/earthquakes/eventpage/us1" for r in plain.evidence["records"])


def test_seismic_feed_down_is_insufficient() -> None:
    res = compute_tension(TensionInputs(scope="korea_impact", seismic=SeismicInput(events=[], feed_ok=False)), now=NOW)
    assert next(s for s in res.subindicators if s.key == "seismic").state == INSUFFICIENT


# --------------------------------------------------------------------------------------------------- reasons / result
def test_reasons_are_top_three_strongest_first() -> None:
    res = compute_tension(build(news=SPIKE, military=SPIKE, gps=ELEVATED, maritime=ELEVATED, market=ELEVATED), now=NOW)
    assert len(res.reasons) == 3
    assert [r["state"] for r in res.reasons] == [SPIKE, SPIKE, ELEVATED]
    assert res.reasons[0]["key"] == "news"  # priority order inside the same state


def test_result_dict_shape_and_disclaimer() -> None:
    d = compute_tension(build(military=ELEVATED), now=NOW).to_dict()
    assert set(d) >= {"level", "label", "reasons", "subindicators", "data_gaps", "computed_at", "method_version", "scope", "disclaimer"}
    assert d["disclaimer"] == DISCLAIMER and "확률이 아닙니다" in d["disclaimer"]
    assert [s["key"] for s in d["subindicators"]] == ["news", "military", "gps", "maritime", "market", "seismic"]
    assert d["computed_at"].endswith("Z")


def test_compute_is_pure_and_deterministic() -> None:
    a = compute_tension(build(news=SPIKE, gps=ELEVATED), now=NOW).to_dict()
    b = compute_tension(build(news=SPIKE, gps=ELEVATED), now=NOW).to_dict()
    assert a == b


def test_evidence_links_are_https_or_site_paths_only() -> None:
    inp = build(news=SPIKE)
    bad = NewsInput(window_points=60.0, baseline_daily_points=8.0, window_counts={"critical": 2, "high": 0},
                    baseline_counts={}, coverage_days=7.0,
                    top_incidents=[{"title": "x", "detail": "d", "url": "javascript:alert(1)"}, {"title": "y", "detail": "d", "url": "http://insecure.example"}])
    res = compute_tension(TensionInputs(scope="korea_impact", news=bad), now=NOW)
    recs = next(s for s in res.subindicators if s.key == "news").evidence["records"]
    assert [r["url"] for r in recs] == [None, None]
    assert inp.news is not None


def test_t28b_maritime_and_market_alone_never_exceed_elevated_and_cannot_make_caution() -> None:
    """T28B Step 8: 해상은 급등 없이 최대 상승, 시장 단독은 최대 상승 -> '관심'(1)까지만."""
    maritime = next(s for s in compute_tension(build(maritime=SPIKE), now=NOW).subindicators if s.key == "maritime")
    assert maritime.state == ELEVATED
    assert level(maritime=SPIKE) == 1 and level(market=SPIKE) == 1 and level(market=ELEVATED) == 1
    # a market stress plus a lone ordinary sensor still needs the usual two-indicator rule
    assert level(market=SPIKE, military=ELEVATED) == 2
    # market + maritime together can only reach 관심: 주의 needs news/military/gps/seismic at 상승 or above
    assert level(market=SPIKE, maritime=SPIKE) == 1
    assert level(military=SPIKE, gps=SPIKE, maritime=SPIKE) == 2


def test_t28b_caution_requires_a_core_indicator() -> None:
    """주의(2)는 보도·군용·GPS·지진 중 하나 이상이 상승 이상일 때만."""
    assert level(market=ELEVATED, maritime=ELEVATED) == 1
    assert level(market=SPIKE, maritime=SPIKE) == 1
    for core in ("news", "military", "gps"):
        assert level(**{core: ELEVATED, "market": ELEVATED}) == 2, core
        assert level(**{core: ELEVATED, "maritime": ELEVATED}) == 2, core
    assert level(military=ELEVATED, gps=ELEVATED) == 2
    assert level(news=SPIKE) == 2 and level(gps=SPIKE) == 2
    assert level(military=ELEVATED) == 1 and level(market=ELEVATED) == 1
    assert level(seismic=SPIKE) == 3  # 지진 플래그는 그대로 경계
    res = compute_tension(build(market=ELEVATED, maritime=ELEVATED), now=NOW)
    assert res.level == 1 and "관심까지" in res.rule

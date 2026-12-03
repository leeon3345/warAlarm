"""T28: FAA routine-closure fix, evidence drill-down, tension API/HTML, inputs assembly, alert debounce/outbox."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import shutil
import subprocess

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import BigInteger, Integer, create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm.analysis import tension_alert as ta
from war_alarm.analysis.tension_index import SeismicEvent, TensionInputs, compute_tension
from war_alarm.analysis.tension_inputs import build_tension_inputs
from war_alarm.api.app import create_app
from war_alarm.api.schemas.analysis import TensionResponse
from war_alarm.api.schemas.status import LiveTelemetrySignalsResponse
from war_alarm.config import Settings
from war_alarm.db.base import Base
from war_alarm.db.models import AlertOutbox, Incident, TelemetrySnapshot
from war_alarm.domain.enums import IncidentStatus, SeverityLevel
import war_alarm.monitoring.telemetry_signals as ts_mod

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
TEMPLATE = Path("src/war_alarm/web/templates/dashboard.html")

# --- the three real FAA NAS Status closures captured 2026-12-03 (https://nasstatus.faa.gov/api/airport-events) -------
LGA = {
    "airportId": "LGA", "groundStop": None, "groundDelay": None,
    "airportClosure": {
        "id": "4ee5573f-3882-4a7e-aba8-151d80b7e3dd", "airportId": "LGA",
        "startTime": "2026-12-03T07:05:00Z", "endTime": "2026-12-03T11:00:00Z",
        "simpleText": "!LGA 12/026 LGA AD AP CLSD EXC HEL 30MIN \rPPR 718-533-3700 2612030705-2612031100",
        "text": "except HEL 30MIN \rPPR 718-533-3700", "notamNumber": 26,
    },
    "airportLongName": "La Guardia", "latitude": "40.7769", "longitude": "-73.8740",
}
PNS = {
    "airportId": "PNS", "groundStop": None, "groundDelay": None,
    "airportClosure": {
        "id": "c35de287-0959-4964-9164-c6f6f9ec23f5", "airportId": "PNS",
        "startTime": "2026-12-03T06:00:00Z", "endTime": "2026-12-03T11:00:00Z",
        "simpleText": "!PNS 11/096 PNS AD AP CLSD EXC HEL OPS 2612030600-2612031100",
        "text": "except HEL OPS", "notamNumber": 96,
    },
    "airportLongName": "Pensacola Regional", "latitude": "30.4738", "longitude": "-87.1866",
}
SNA = {
    "airportId": "SNA", "groundStop": None, "groundDelay": None,
    "airportClosure": {
        "id": "92d51453-5f2a-4b80-bfcb-4e50f62accab", "airportId": "SNA",
        "startTime": "2026-12-03T07:30:00Z", "endTime": "2026-12-05T14:15:00Z",
        "simpleText": "!SNA 12/004 SNA AD AP CLSD DLY 0730-1415 2612030730-2612051415",
        "text": "DLY 0730-1415", "notamNumber": 4,
    },
    "airportLongName": "John Wayne Airport-Orange County", "latitude": "33.6763", "longitude": "-117.8674",
}


def _faa_client(items: list[dict]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "nasstatus.faa.gov/api/airport-events" in str(request.url)
        return httpx.Response(200, json=items)

    return httpx.Client(transport=httpx.MockTransport(handler))


# ================================================================================ FAA routine closure (Step 2-B)
@pytest.mark.parametrize("item,reason", [(LGA, "except"), (PNS, "except"), (SNA, "daily")])
def test_real_notams_are_classified_as_routine(item: dict, reason: str) -> None:
    info = ts_mod.classify_faa_closure(item["airportClosure"], longitude=float(item["longitude"]))
    assert info["routine"] is True
    assert info["routine_reason"] == reason
    assert "정기 폐쇄" in info["kind_label"]


def test_faa_fetch_counts_the_three_real_closures_as_routine_not_warnings() -> None:
    with _faa_client([LGA, PNS, SNA]) as client:
        out = ts_mod._fetch_faa_nas_events(client)
    assert out["ok"] is True
    assert out["closures"] == 0 and out["routine_closures"] == 3 and out["ground_stops"] == 0
    assert out["events_summary"] == []  # nothing warning-worthy to summarise
    lga = next(e for e in out["events"] if e["airport_id"] == "LGA")
    assert lga["airport_name"] == "La Guardia"
    assert lga["start_kst"] == "12-03 16:05 KST" and lga["end_kst"] == "12-03 20:00 KST"  # UTC+9
    assert "AD AP CLSD EXC HEL" in lga["notam_text"]
    assert all(e["routine"] for e in out["events"])


def test_unscheduled_daytime_closure_and_ground_stop_still_warn() -> None:
    daytime = {
        "airportId": "JFK", "airportLongName": "John F Kennedy Intl", "longitude": "-73.7781",
        "airportClosure": {
            "startTime": "2026-12-03T15:00:00Z", "endTime": "2026-12-03T21:00:00Z",  # 10:00-16:00 local, 6 h
            "simpleText": "!JFK 12/100 JFK AD AP CLSD 2612031500-2612032100",
        },
    }
    stop = {"airportId": "ORD", "airportLongName": "Chicago O'Hare", "longitude": "-87.9", "groundStop": {"reason": "WX", "startTime": "2026-12-03T15:00:00Z"}}
    with _faa_client([LGA, daytime, stop]) as client:
        out = ts_mod._fetch_faa_nas_events(client)
    assert out["closures"] == 1 and out["routine_closures"] == 1 and out["ground_stops"] == 1
    assert any("JFK" in s for s in out["events_summary"]) and any("ORD" in s for s in out["events_summary"])
    jfk = next(e for e in out["events"] if e["airport_id"] == "JFK")
    assert jfk["routine"] is False and jfk["kind_label"] == "비정기 폐쇄"


def test_local_night_closure_under_12h_is_routine_without_clsd_exc_or_dly() -> None:
    night = {"startTime": "2026-12-03T06:00:00Z", "endTime": "2026-12-03T10:00:00Z", "simpleText": "!XYZ 12/001 XYZ AD AP CLSD 2612030600-2612031000"}
    info = ts_mod.classify_faa_closure(night, longitude=-87.0)  # local 00:00-04:00
    assert info["routine"] and info["routine_reason"] == "night"
    long_night = {**night, "endTime": "2026-12-03T20:00:00Z"}  # 14 h: not a night curfew
    assert ts_mod.classify_faa_closure(long_night, longitude=-87.0)["routine"] is False
    assert ts_mod.classify_faa_closure(night, longitude=None)["routine"] is False  # unknown zone -> never assume routine


def test_closure_without_notam_text_is_not_greyed_out() -> None:
    assert ts_mod.classify_faa_closure({"reason": "ATC"}, longitude=-87.0)["routine"] is False


def test_global_airspace_signal_stays_normal_with_only_routine_closures_and_labels_the_scope() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "nasstatus.faa.gov" in url:
            return httpx.Response(200, json=[LGA, PNS, SNA])
        return httpx.Response(500)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        sig, _count, _top, faa = ts_mod._fetch_opensky_airspace_signal(client, scope="global", use_cache=False)
    assert sig["status"] == "normal"
    assert "정기 폐쇄 3" in sig["delta_text"] and "미국 공항만" in sig["delta_text"]
    assert "미국 공항만" in sig["source_name"]
    ev = sig["evidence"]
    assert ev["source_url"] == "https://nasstatus.faa.gov"
    titles = " ".join(r["title"] for r in ev["records"])
    assert "La Guardia" in titles and "Pensacola Regional" in titles and "John Wayne" in titles
    assert all(r["url"] == "https://nasstatus.faa.gov" for r in ev["records"])
    assert any("AD AP CLSD DLY 0730-1415" in r["detail"] for r in ev["records"])
    assert faa["routine_closures"] == 3


# ================================================================================ evidence on every sensor / market card
def _all_signals_transport() -> httpx.MockTransport:
    def chart(symbol_closes: list[float]) -> dict:
        base = 1_760_000_000
        return {"chart": {"result": [{
            "meta": {"regularMarketPrice": symbol_closes[-1], "previousClose": symbol_closes[-2]},
            "timestamp": [base + i * 86400 for i in range(len(symbol_closes))],
            "indicators": {"quote": [{"close": symbol_closes}]},
        }]}}

    closes = [1300.0 * (1 + (0.005 if i % 2 else -0.005)) for i in range(21)] + [1330.0]

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "nasstatus.faa.gov/api/airport-events" in url:
            return httpx.Response(200, json=[LGA, PNS, SNA])
        if "query1.finance.yahoo.com" in url:
            return httpx.Response(200, json=chart(closes))
        if "opensky-network.org" in url:
            return httpx.Response(200, json={"states": [["a", "X", "United States"]] * 3})
        if "adsb.fi/api/v2/mil" in url:
            return httpx.Response(200, json={"ac": [{"hex": "ae0001", "flight": "RCH01", "t": "C17", "lat": 37.1, "lon": 127.0, "nac_p": 10}]})
        if "earthquake.usgs.gov" in url:
            return httpx.Response(200, json={"features": [{
                "id": "us7000test", "properties": {"mag": 3.2, "place": "Sea of Japan", "time": 1_760_000_000_000, "url": "https://earthquake.usgs.gov/earthquakes/eventpage/us7000test"},
                "geometry": {"coordinates": [129.1, 41.3, 4.0]},
            }]})
        if "services.swpc.noaa.gov" in url:
            return httpx.Response(200, json=[])
        return httpx.Response(200, json={})

    return httpx.MockTransport(handler)


@pytest.mark.parametrize("scope", ["korea_impact", "global"])
def test_every_signal_carries_evidence_with_source_and_https_links_only(scope: str) -> None:
    ts_mod.clear_telemetry_signal_cache()
    res = ts_mod.collect_live_telemetry_signals(
        settings=Settings(environment="development"), transport=_all_signals_transport(), force_refresh=True, scope=scope
    )
    validated = LiveTelemetrySignalsResponse(**res)
    assert len(validated.signals) == 8
    for sig in validated.signals:
        if sig.status == "unavailable":
            continue
        assert sig.evidence, f"{sig.key} has no 근거 보기 payload"
        assert sig.evidence["source_name"]
        assert sig.evidence["facts"] or sig.evidence["records"]
        links = [sig.evidence.get("source_url"), *[r.get("url") for r in sig.evidence["records"]]]
        assert all(u is None or u.startswith("https://") for u in links)
    by_key = {s.key: s for s in validated.signals}
    # market: symbol, latest/prev, pct change and z-score
    for key, symbol in (("brent_crude", "BZ=F"), ("usd_krw", "KRW=X"), ("kospi", "^KS11")):
        facts = {f["label"]: f["value"] for f in by_key[key].evidence["facts"]}
        assert symbol in facts["심볼"] and "전일 종가" in facts and "전일 대비" in facts and facts["z-score"]
        assert by_key[key].evidence["source_url"] == f"https://finance.yahoo.com/quote/{symbol}"
    # seismic: per-event magnitude/depth/time with the USGS event page
    quake_rec = by_key["usgs_seismic"].evidence["records"][0]
    assert "M3.2" in quake_rec["title"] and "4.0km" in quake_rec["title"] and quake_rec["url"].endswith("us7000test")
    assert "UTC" in quake_rec["detail"]
    # military: callsign / type / position
    mil = by_key["korea_military_adsb"].evidence["records"]
    assert mil and "RCH01" in mil[0]["title"] and "C17" in mil[0]["title"] and "127.0" in mil[0]["detail"]
    assert by_key["korea_military_adsb"].evidence["source_url"] == "https://adsb.fi/"
    # vessels / GPS
    assert by_key["kodis_ocean"].evidence["source_name"]
    assert any("NACp" in f["label"] or "저정밀" in f["label"] for f in by_key["noaa_space_weather"].evidence["facts"])
    if scope == "global":
        assert by_key["korea_airspace_adsb"].evidence["source_url"] == "https://nasstatus.faa.gov"
        assert validated.korea_telemetry.faa_routine_closures == 3 and validated.korea_telemetry.faa_closures == 0
        assert {e.airport_id for e in validated.korea_telemetry.faa_events} == {"LGA", "PNS", "SNA"}


def test_faa_and_space_weather_are_not_tension_inputs() -> None:
    """FAA closures / space weather are display-only: no TensionInputs field can carry them."""
    fields = set(TensionInputs.__dataclass_fields__)
    assert fields == {"scope", "news", "military", "gps", "maritime", "market", "seismic"}
    src = Path("src/war_alarm/analysis/tension_inputs.py").read_text(encoding="utf-8")
    assert "faa" not in src.lower() and "space_weather" not in src


# ================================================================================ HTML / JS
def test_dashboard_template_has_tension_card_disclaimer_and_evidence_toggle() -> None:
    tpl = TEMPLATE.read_text(encoding="utf-8")
    assert 'id="tension-card"' in tpl
    assert "평소 대비 이상 신호의 교차 확인이며 예측·확률이 아닙니다" in tpl
    assert 'href="/about#tension"' in tpl
    assert "/api/v1/analysis/tension" in tpl
    assert "근거 보기" in tpl and "evidenceDetailsHtml(" in tpl
    assert 'rel="noopener noreferrer"' in tpl
    assert "미국 FAA(미국 공항만)" in tpl and "faa_routine_closures" in tpl and "faa-routine" in tpl
    assert "전쟁 가능성" not in tpl


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required to execute the dashboard script")
def test_evidence_renderer_escapes_raw_strings_and_drops_unsafe_links(tmp_path: Path) -> None:
    html = TEMPLATE.read_text(encoding="utf-8")
    esc = re.search(r"function escapeHtml\(raw\) \{.*?\n    \}\n", html, re.S)
    block = re.search(r'// ---- T28: "근거 보기".*?// ---- T28: 한반도 긴장도 지수 card ----', html, re.S)
    assert esc and block
    harness = (
        "global.document={addEventListener(){}};global.HTMLElement=class{};global.Element=class{};global.window={};\n"
        + esc.group(0)
        + block.group(0)
        + """
const ev = {source_name: '<img src=x onerror=alert(1)>', source_url: 'javascript:alert(1)', observed_at: '2026-12-03T07:05:00Z',
  facts: [{label: '<b>x</b>', value: '"quoted" & <script>'}],
  records: [{title: '<script>alert(1)</script>', detail: 'd', url: 'http://insecure.example/x'},
            {title: 'ok', detail: '', url: 'https://nasstatus.faa.gov/a?b=1&c=2'},
            {title: 'site', detail: '', url: '/incidents/7'},
            {title: 'proto-relative', detail: '', url: '//evil.example/x'}]};
console.log(JSON.stringify({body: evidenceBodyHtml(ev), details: evidenceDetailsHtml('sig:x', ev)}));
"""
    )
    script = tmp_path / "ev.js"
    script.write_text(harness, encoding="utf-8")
    out = json.loads(subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=30, check=True).stdout.strip().splitlines()[-1])
    body = out["body"]
    assert "<img" not in body and "<script" not in body and "<b>x" not in body
    assert "&lt;script&gt;" in body and "&quot;quoted&quot;" in body
    assert "javascript:" not in body.replace("javascript:alert(1)</", "")  # never an href
    assert 'href="javascript' not in body and 'href="http://insecure' not in body and 'href="//evil' not in body
    assert 'href="https://nasstatus.faa.gov/a?b=1&amp;c=2" target="_blank" rel="noopener noreferrer"' in body
    assert 'href="/incidents/7"' in body
    # T28B: the card holds only an opener button; the evidence opens in the shared dialog.
    assert out["details"].startswith('<button type="button" class="ev-open-btn" data-ev-open="sig:x"')
    assert 'aria-haspopup="dialog"' in out["details"] and "근거 보기" in out["details"] and "<details" not in out["details"]


# ================================================================================ SQLite-backed API + about + inputs
@pytest.fixture
def sqlite_factory():
    modified = []
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(col.type, "_variant_mapping", {}):
                modified.append((col, col.type))
                col.type = col.type.with_variant(Integer, "sqlite")
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    try:
        yield engine, factory
    finally:
        engine.dispose()
        for col, original in modified:
            col.type = original


def _app(sqlite_factory):
    engine, factory = sqlite_factory
    app = create_app(Settings(environment="testing"))
    app.state.engine = engine
    app.state.session_factory = factory
    return app


def _client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


@pytest.mark.anyio
@pytest.mark.parametrize("scope", ["korea_impact", "global"])
async def test_tension_api_schema_public_and_diagnostics_free(sqlite_factory, scope: str) -> None:
    async with _client(_app(sqlite_factory)) as c:
        resp = await c.get(f"/api/v1/analysis/tension?scope={scope}")
    assert resp.status_code == 200
    data = resp.json()
    TensionResponse.model_validate(data)
    assert data["scope"] == scope and 0 <= data["level"] <= 4
    assert [s["key"] for s in data["subindicators"]] == ["news", "military", "gps", "maritime", "market", "seismic"]
    assert {s["state"] for s in data["subindicators"]} <= {"normal", "elevated", "spike", "insufficient"}
    assert data["data_gaps"], "an empty database must report the missing baselines instead of a made-up level"
    assert "확률이 아닙니다" in data["disclaimer"] and data["method_version"].startswith("tension-")
    blob = json.dumps(data, ensure_ascii=False).lower()
    for forbidden in ("traceback", "exception", "http 5", "request_id", "webhook", "api_key", "password"):
        assert forbidden not in blob


@pytest.mark.anyio
async def test_tension_api_rejects_unknown_scope(sqlite_factory) -> None:
    async with _client(_app(sqlite_factory)) as c:
        assert (await c.get("/api/v1/analysis/tension?scope=mars")).status_code == 422


@pytest.mark.anyio
async def test_public_dashboard_and_about_html(sqlite_factory) -> None:
    async with _client(_app(sqlite_factory)) as c:
        dash = (await c.get("/")).text
        about = (await c.get("/about")).text
    assert "확률이 아닙니다" in dash and 'id="tension-card"' in dash and "/about#tension" in dash
    assert 'id="tension"' in about and "긴장도 지수 방법론" in about
    assert "예측이 아닙니다" in about and "ADS-B" in about and "기준선 축적" in about
    assert "z-score" in about or "표준편차" in about
    for needle in ("풍계리", "41.28", "50km", "심각 (4)", "경계 (3)", "주의 (2)", "관심 (1)"):
        assert needle in about, needle
    assert "전쟁 가능성" not in about and "전쟁 가능성" not in dash


def test_inputs_assembly_from_snapshots_incidents_and_history(sqlite_factory) -> None:
    _, factory = sqlite_factory
    with factory() as s:
        # 8 days of 10-minute snapshots: steady baseline of 3 military aircraft, 2 low-NACp of 20 checked.
        t0 = NOW - timedelta(days=8)
        for i in range(8 * 24 * 6):
            at = t0 + timedelta(minutes=10 * i)
            recent = at >= NOW - timedelta(hours=6)
            s.add(TelemetrySnapshot(scope="korea_impact", recorded_at=at, military_count=10 if recent else 3,
                                    gps_low_nacp_count=2, gps_checked_count=20, warship_count=1, coastal_ais_count=40))
        # 3 critical incidents in the last 24h, 1 older high; coverage > 3 days
        for k in range(3):
            s.add(Incident(representative_title=f"서해 포격 {k}", incident_type="artillery", region="서해", report_kind="event",
                           first_observed_at=NOW - timedelta(hours=2 + k), last_observed_at=NOW - timedelta(hours=1),
                           event_time=NOW - timedelta(hours=2 + k), severity=SeverityLevel.CRITICAL, status=IncidentStatus.ACTIVE))
        s.add(Incident(representative_title="옛 사건", incident_type="artillery", region="서해", report_kind="event",
                       first_observed_at=NOW - timedelta(days=6), last_observed_at=NOW - timedelta(days=6),
                       event_time=NOW - timedelta(days=6), severity=SeverityLevel.HIGH, status=IncidentStatus.ACTIVE))
        s.commit()
        history = {f"2026-11-{d:02d}": {"usd_krw": 1300.0 * (1 + (0.005 if d % 2 else -0.005) * 1.0), "kospi": 2500.0 + d} for d in range(1, 30)}
        history["2026-12-03"] = {"usd_krw": 1400.0, "kospi": 2400.0}
        quake = {"event_id": "us1", "lat": 41.3, "lon": 129.1, "mag": 4.2, "depth_km": 3.0, "time_iso": (NOW - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
                 "place": "North Korea", "url": "https://earthquake.usgs.gov/earthquakes/eventpage/us1"}
        s.add(Incident(representative_title="북한 인공지진 규모 4.2 감지", incident_type="nuclear_cbrn", region="북한", report_kind="event",
                       first_observed_at=NOW - timedelta(minutes=30), last_observed_at=NOW - timedelta(minutes=30),
                       event_time=NOW - timedelta(minutes=30), severity=SeverityLevel.HIGH, status=IncidentStatus.ACTIVE))
        s.commit()
        inputs = build_tension_inputs(s, scope="korea_impact", now=NOW, market_history=history, seismic_events=[quake], bounded=True)
    res = compute_tension(inputs, now=NOW)
    by = {x.key: x for x in res.subindicators}
    assert by["news"].state == "spike"  # 3 critical (+ later one high) = 83+ points vs ~12/day baseline
    assert by["military"].state == "spike" and by["military"].metrics["ratio"] == pytest.approx(3.33, abs=0.05)
    assert by["gps"].state == "normal"  # steady 10% -> ratio 1
    assert by["maritime"].state in ("normal", "insufficient")
    assert by["market"].state in ("elevated", "spike")  # 1300 -> 1400 won weakness on a quiet history
    assert by["seismic"].state == "spike" and by["seismic"].metrics["news_confirmed"] is True
    assert res.level == 4 and "보도 확인" in res.rule
    assert len(res.reasons) == 3 and res.reasons[0]["key"] == "seismic"
    assert any(r["url"] == "/incidents/" + str(r["url"]).rsplit("/", 1)[-1] for r in by["seismic"].evidence["records"] if r["url"] and r["url"].startswith("/"))


# ================================================================================ alert: debounce + cooldown (pure)
def _t(minutes: int) -> datetime:
    return NOW + timedelta(minutes=minutes)


def test_alert_only_on_rise_to_2_or_higher() -> None:
    st = ta.AlertState()
    alert, st = ta.decide_alert(st, 1, _t(0))
    assert alert is False and st.announced_level == 1  # 관심 never alerts
    alert, st = ta.decide_alert(st, 2, _t(10))
    assert alert is True and st.announced_level == 2
    alert, st = ta.decide_alert(st, 3, _t(20))
    assert alert is True and st.announced_level == 3  # a higher level alerts again
    alert, st = ta.decide_alert(st, 4, _t(30))
    assert alert is True


def test_same_level_does_not_realert_and_resets_pending_drop() -> None:
    st = ta.AlertState()
    _, st = ta.decide_alert(st, 3, _t(0))
    alert, st = ta.decide_alert(st, 3, _t(10))
    assert alert is False
    _, st = ta.decide_alert(st, 2, _t(20))
    assert st.announced_level == 3 and st.pending_down == 1  # one low reading is not enough
    _, st = ta.decide_alert(st, 3, _t(30))
    assert st.pending_down == 0  # back to equal -> counter cleared


def test_drop_needs_two_consecutive_lower_readings_and_never_alerts() -> None:
    st = ta.AlertState()
    _, st = ta.decide_alert(st, 3, _t(0))
    alert, st = ta.decide_alert(st, 1, _t(10))
    assert (alert, st.announced_level, st.pending_down) == (False, 3, 1)
    alert, st = ta.decide_alert(st, 1, _t(20))
    assert (alert, st.announced_level, st.pending_down) == (False, 1, 0)


def test_flapping_between_adjacent_levels_does_not_spam() -> None:
    st = ta.AlertState()
    sent = 0
    for i, lvl in enumerate([2, 1, 2, 1, 2, 1, 2]):
        alert, st = ta.decide_alert(st, lvl, _t(10 * i))
        sent += alert
    assert sent == 1  # the single low readings never confirm a drop, so level 2 stays announced


def test_same_level_realert_blocked_inside_60_min_cooldown_then_allowed() -> None:
    st = ta.AlertState()
    alert, st = ta.decide_alert(st, 3, _t(0))
    assert alert
    for m in (10, 20):  # confirmed drop to 1 (two readings) ...
        _, st = ta.decide_alert(st, 1, _t(m))
    assert st.announced_level == 1
    alert, st = ta.decide_alert(st, 3, _t(30))  # ... and back to 3 only 30 min after the first alert
    assert alert is False and st.announced_level == 3
    for m in (40, 50):
        _, st = ta.decide_alert(st, 1, _t(m))
    alert, st = ta.decide_alert(st, 3, _t(65))  # 65 min after the first alert
    assert alert is True


def test_state_store_falls_back_to_memory_when_redis_is_down() -> None:
    class DeadRedis:
        def get(self, *_a: object, **_k: object) -> str:
            raise ConnectionError("down")

        def set(self, *_a: object, **_k: object) -> None:
            raise ConnectionError("down")

    ta.clear_memory_state()
    cfg = Settings(environment="testing")
    st = ta.AlertState(announced_level=3, last_alert_at={"3": NOW.isoformat()})
    ta.save_state(cfg, "korea_impact", st, redis_client=DeadRedis())  # must not raise (fail-open)
    assert ta.load_state(cfg, "korea_impact", redis_client=DeadRedis()).announced_level == 3
    ta.clear_memory_state()


def test_state_store_uses_redis_when_available() -> None:
    class FakeRedis:
        def __init__(self) -> None:
            self.kv: dict[str, str] = {}

        def get(self, k: str) -> str | None:
            return self.kv.get(k)

        def set(self, k: str, v: str, ex: int | None = None) -> None:
            self.kv[k] = v

    ta.clear_memory_state()
    r = FakeRedis()
    cfg = Settings(environment="testing")
    ta.save_state(cfg, "korea_impact", ta.AlertState(announced_level=2), redis_client=r)
    assert "war_alarm:tension:alert_state:korea_impact" in r.kv
    ta.clear_memory_state()
    assert ta.load_state(cfg, "korea_impact", redis_client=r).announced_level == 2  # not from memory
    ta.clear_memory_state()


# ================================================================================ alert message + outbox (PostgreSQL)
def _result(level: int, scope: str = "korea_impact"):
    from tests.test_t28_tension_index import build  # noqa: PLC0415

    states = {1: {"military": "elevated"}, 2: {"military": "spike"}, 3: {"seismic": "spike"}, 4: {"seismic": ("spike", True)}}[level]
    res = compute_tension(build(**states), now=NOW)  # type: ignore[arg-type]
    assert res.level == level, (res.level, level)
    return res


def test_alert_message_has_level_reasons_gaps_link_and_no_secrets() -> None:
    res = compute_tension(
        __import__("tests.test_t28_tension_index", fromlist=["build"]).build(news="spike", military="spike", gps=None),  # type: ignore[arg-type]
        now=NOW,
    )
    assert res.level == 3
    payload = ta.build_alert_payload(res, dashboard_url="https://war-alarm.example/")
    text = json.dumps(payload, ensure_ascii=False)
    assert "경계 (3단계)" in payload["title"] and payload["severity"] == "high" and payload["action"] == "tension_index"
    assert payload["summary"].count("\n") >= 3 and "1) " in payload["summary"] and "빠진 지표" in payload["summary"] and "GPS 교란" in payload["summary"]
    assert "https://war-alarm.example/" in payload["summary"] and payload["url"] == "https://war-alarm.example/"
    assert "예측·확률이 아닙니다" in payload["summary"] and "사건 알림과 별개" in payload["summary"]
    for secret in ("discord.com/api/webhooks", "hooks.slack.com", "api_key", "token", "password", "secret"):
        assert secret not in text.lower()


def test_resolve_channels_prefers_korea_security_and_requires_discord_in_alert_channels() -> None:
    both = Settings(environment="testing", alert_channels=["discord"], discord_webhook_url="https://discord.example/default",
                    discord_korea_security_webhook_url="https://discord.example/ks")
    assert ta.resolve_tension_channels(both) == ["discord:korea_security"]
    only_default = Settings(environment="testing", alert_channels=["discord"], discord_webhook_url="https://discord.example/default")
    assert ta.resolve_tension_channels(only_default) == ["discord"]
    assert ta.resolve_tension_channels(Settings(environment="testing", alert_channels=["telegram"])) == []
    assert ta.resolve_tension_channels(Settings(environment="testing", alert_channels=[])) == []


def test_enqueue_creates_outbox_on_anchor_incident_and_is_idempotent(pg_session_factory) -> None:
    cfg = Settings(environment="testing", alert_channels=["discord"], discord_korea_security_webhook_url="https://discord.example/ks",
                   public_base_url="https://war-alarm.example")
    res = _result(3)
    with pg_session_factory() as s:
        assert ta.enqueue_tension_alert(s, cfg, res, now=NOW) == 1
        assert ta.enqueue_tension_alert(s, cfg, res, now=NOW) == 0  # same minute/level/channel -> idempotency key
        s.commit()
    with pg_session_factory() as s:
        rows = s.scalars(select(AlertOutbox)).all()
        assert len(rows) == 1 and rows[0].channel == "discord:korea_security" and rows[0].status.value == "pending"
        p = rows[0].payload
        assert p["action"] == "tension_index" and p["theater"] == "korea_peninsula" and p["url"] == "https://war-alarm.example/"
        anchor = s.get(Incident, rows[0].incident_id)
        assert anchor is not None and anchor.report_kind == "system" and anchor.status == IncidentStatus.RESOLVED
        assert anchor.map_eligible is False and anchor.incident_type == "tension_index"
        # the anchor is reused, never duplicated
        ta.enqueue_tension_alert(s, cfg, _result(4), now=NOW + timedelta(minutes=5))
        s.commit()
        assert len(s.scalars(select(Incident).where(Incident.incident_type == "tension_index")).all()) == 1


def test_evaluate_and_alert_end_to_end_debounce(pg_session_factory) -> None:
    ta.clear_memory_state()
    cfg = Settings(environment="testing", alert_channels=["discord"], discord_korea_security_webhook_url="https://discord.example/ks")

    class Mem:
        def __init__(self) -> None:
            self.kv: dict[str, str] = {}

        def get(self, k: str) -> str | None:
            return self.kv.get(k)

        def set(self, k: str, v: str, ex: int | None = None) -> None:
            self.kv[k] = v

    r = Mem()
    seq = [(1, 0), (3, 10), (3, 20), (1, 30), (3, 40)]  # rise, hold, one low reading, rise-back inside the cooldown
    sent: list[bool] = []
    for lvl, minute in seq:
        with pg_session_factory() as s:
            sent.append(ta.evaluate_and_alert(s, cfg, _result(lvl) if lvl != 0 else _result(1), now=_t(minute), redis_client=r))
            s.commit()
    assert sent == [False, True, False, False, False]
    with pg_session_factory() as s:
        assert len(s.scalars(select(AlertOutbox)).all()) == 1
    ta.clear_memory_state()


def test_global_scope_never_alerts(pg_session_factory) -> None:
    ta.clear_memory_state()
    cfg = Settings(environment="testing", alert_channels=["discord"], discord_korea_security_webhook_url="https://discord.example/ks")
    res = compute_tension(
        __import__("tests.test_t28_tension_index", fromlist=["build"]).build(seismic="spike"), now=NOW  # type: ignore[arg-type]
    )
    from dataclasses import replace

    glob = replace(res, scope="global")
    with pg_session_factory() as s:
        assert ta.evaluate_and_alert(s, cfg, glob, now=NOW, redis_client=None) is False
    ta.clear_memory_state()


def test_plain_text_and_discord_payload_for_tension_alert_have_no_incident_id() -> None:
    from war_alarm.notifier.base import AlertMessage
    from war_alarm.notifier.webhook_adapter import DiscordWebhookAdapter

    payload = ta.build_alert_payload(_result(3), dashboard_url=None)
    msg = AlertMessage(outbox_id=1, incident_id=99, channel="discord:korea_security", idempotency_key="k", title=payload["title"],
                       severity=payload["severity"], verification=payload["verification"], action=payload["action"], region=payload["region"],
                       change_identifier=payload["change_identifier"], decision_reason=payload["decision_reason"], summary=payload["summary"])
    plain = msg.format_plain_text()
    assert "사건 ID" not in plain and "긴장도 지수" in plain
    adapter = DiscordWebhookAdapter(webhook_url="https://discord.example/hook", channel_name="discord:korea_security")
    body = adapter._build_payload(msg)
    assert "한반도 긴장도 지수 알림" in body["embeds"][0]["footer"]["text"] and "Incident #" not in body["embeds"][0]["footer"]["text"]
    assert body["embeds"][0]["description"] == payload["summary"]


def test_seismic_event_dataclass_roundtrip_used_by_inputs() -> None:
    from war_alarm.analysis.tension_inputs import to_seismic_events

    evs = to_seismic_events([{"event_id": "a", "lat": 41.3, "lon": 129.1, "mag": 3.0, "depth_km": 2.0, "time_utc": "2026-12-03 10:00 UTC"},
                             {"event_id": "bad", "lat": "x"}])
    assert len(evs) == 1 and isinstance(evs[0], SeismicEvent) and evs[0].time == datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)


# ================================================================================ Step 4: 7-day trend (computed, not stored)
def _seed_military_ramp(s) -> None:
    t0 = NOW - timedelta(days=9)
    for i in range(9 * 24 * 6):
        at = t0 + timedelta(minutes=10 * i)
        s.add(TelemetrySnapshot(scope="korea_impact", recorded_at=at, military_count=10 if at >= NOW - timedelta(hours=6) else 3,
                                gps_low_nacp_count=2, gps_checked_count=20, warship_count=1, coastal_ais_count=40))
    s.add(Incident(representative_title="옛 사건", incident_type="artillery", region="서해", report_kind="event",
                   first_observed_at=NOW - timedelta(days=6), last_observed_at=NOW - timedelta(days=6),
                   event_time=NOW - timedelta(days=6), severity=SeverityLevel.HIGH, status=IncidentStatus.ACTIVE))
    s.commit()


def test_history_recomputes_hourly_levels_from_stored_data(sqlite_factory) -> None:
    from war_alarm.analysis.tension_inputs import iter_tension_history

    _, factory = sqlite_factory
    with factory() as s:
        _seed_military_ramp(s)
        series = iter_tension_history(s, scope="korea_impact", now=NOW, hours=24)
    assert len(series) == 25 and series[0][0] == NOW - timedelta(hours=24) and series[-1][0] == NOW
    levels = {t: r.level for t, r in series}
    assert levels[NOW - timedelta(hours=24)] == 0 and levels[NOW - timedelta(hours=12)] == 0
    assert levels[NOW] == 2  # the military spike alone is 주의, never more
    assert max(levels.values()) == 2
    # no future leakage: at the first point the ramp (which starts 6 h before NOW) is invisible
    assert next(x for x in series[0][1].subindicators if x.key == "military").state == "normal"
    assert all(r.scope == "korea_impact" for _, r in series)


@pytest.mark.anyio
async def test_tension_history_api_fixed_scale_sparkline_and_no_storage(sqlite_factory) -> None:
    _, factory = sqlite_factory
    with factory() as s:
        before = s.query(TelemetrySnapshot).count()
    async with _client(_app(sqlite_factory)) as c:
        resp = await c.get("/api/v1/analysis/tension/history?scope=korea_impact&hours=48")
        bad = await c.get("/api/v1/analysis/tension/history?hours=5")
    assert resp.status_code == 200 and bad.status_code == 422
    data = resp.json()
    from war_alarm.api.schemas.analysis import TensionHistoryResponse

    TensionHistoryResponse.model_validate(data)
    assert len(data["points"]) == 49 and data["max_level"] == 0
    assert len(data["spark"].split()) == 49
    ys = {float(p.split(",")[1]) for p in data["spark"].split()}
    assert ys == {45.0}  # calm week sits on the baseline of the fixed 0-4 scale (not stretched to the top)
    assert "예측이 아닙니다" in data["note"]
    with factory() as s:
        assert s.query(TelemetrySnapshot).count() == before  # nothing persisted


def test_news_input_counts_only_military_security_domain_incidents() -> None:
    import war_alarm.api  # noqa: F401  (import order: avoids the web<->api circular import)
    from war_alarm.analysis.tension_inputs import security_items_only

    items = [
        {"incident_type": "missile", "title": "북한 탄도미사일 발사", "summary": None},
        {"incident_type": "cyber_attack", "title": "인터넷우체국 해킹 73만건 유출", "summary": None},
        {"incident_type": "major_fire", "title": "방콕 정유공장 폭발", "summary": None},
        {"incident_type": "disease_outbreak", "title": "에볼라 확진 증가", "summary": None},
        {"incident_type": "border_clash", "title": "호르무즈 선박 공격", "summary": None},
    ]
    kept = [it["incident_type"] for it in security_items_only(items)]
    assert kept == ["missile", "border_clash"]

"""T30 Step 4 in a real browser: stale-while-revalidate scope switch, request sharing/cancelling, neutral failure text.

Two layers, both Chromium (Playwright is a dev dependency; the module is skipped when it or the browser is missing):

* ``scope_cache.js`` on a stub page (dedupe, abort of a superseded URL, cached paint then fresh paint, sessionStorage);
* the real server-rendered dashboard (``/``) served by uvicorn from a seeded SQLite file, with every ``/api/v1`` call
  answered by Playwright so response times and failures are exactly what each test says.
"""

from __future__ import annotations

from datetime import timedelta
import json
from pathlib import Path
import threading
import time

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src" / "war_alarm" / "web" / "static"
FAILED = "일시적으로 불러오지 못했습니다. 잠시 후 다시 시도합니다"


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as exc:  # browser binary not installed
            pytest.skip(f"chromium is not installed: {exc}")
        try:
            yield b
        finally:
            b.close()


@pytest.fixture
def page(browser):
    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    pg = ctx.new_page()
    try:
        yield pg
    finally:
        ctx.close()


# ---------------------------------------------------------------------------------------------------------------------
# scope_cache.js on a stub page
# ---------------------------------------------------------------------------------------------------------------------
STUB_HTML = (
    "<!doctype html><html><body><span id='scope-refreshing-badge' hidden>갱신 중…</span>"
    "<div id='out'></div><script>" + (STATIC / "js" / "scope_cache.js").read_text(encoding="utf-8") + "</script></body></html>"
)


@pytest.fixture
def stub(page):
    calls: list[str] = []
    delays: dict[str, float] = {}
    bodies: dict[str, tuple[int, object]] = {}

    def handler(route):
        url = route.request.url
        if url == "http://stub.test/":
            return route.fulfill(status=200, content_type="text/html; charset=utf-8", body=STUB_HTML)
        calls.append(url)
        path = url.removeprefix("http://stub.test")
        time.sleep(delays.get(path, 0))
        status, body = bodies.get(path, (200, {"path": path}))
        route.fulfill(status=status, content_type="application/json", body=json.dumps(body))

    page.route("http://stub.test/**", handler)
    page.goto("http://stub.test/")
    return SimpleStub(page, calls, delays, bodies)


class SimpleStub:
    def __init__(self, page, calls, delays, bodies):
        self.page, self.calls, self.delays, self.bodies = page, calls, delays, bodies


def test_identical_requests_share_one_fetch(stub) -> None:
    stub.delays["/a"] = 0.3
    res = stub.page.evaluate(
        """async () => {
            const SC = window.WarAlarmScopeCache;
            const [x, y] = await Promise.all([SC.load("k", "a", "/a"), SC.load("k", "a", "/a")]);
            return [x.ok, y.ok, x === y];
        }"""
    )
    assert res == [True, True, True]
    assert len([c for c in stub.calls if c.endswith("/a")]) == 1


def test_newer_url_of_the_same_kind_cancels_the_older_request(stub) -> None:
    stub.delays["/old"] = 0.6
    res = stub.page.evaluate(
        """async () => {
            const SC = window.WarAlarmScopeCache;
            const old = SC.load("tension", "old", "/old");
            const fresh = SC.load("tension", "new", "/new");
            const [o, n] = await Promise.all([old, fresh]);
            return {oldAborted: !!o.aborted, oldOk: o.ok, newOk: n.ok};
        }"""
    )
    assert res == {"oldAborted": True, "oldOk": False, "newOk": True}


def test_cached_value_is_painted_before_the_network_answers_and_survives_navigation(stub) -> None:
    stub.bodies["/v"] = (200, {"n": 1})
    stub.page.evaluate(
        """async () => {
            const SC = window.WarAlarmScopeCache;
            await SC.swr({kind: "card", key: "k", url: "/v", render: (d) => { document.getElementById("out").textContent = "v" + d.n; }});
        }"""
    )
    assert stub.page.inner_text("#out") == "v1"
    stub.page.goto("http://stub.test/")  # a scope switch is a navigation: sessionStorage must carry the value over
    stub.bodies["/v"] = (200, {"n": 2})
    stub.delays["/v"] = 0.8
    seen = stub.page.evaluate(
        """async () => {
            const SC = window.WarAlarmScopeCache;
            const log = [];
            const done = SC.swr({kind: "card", key: "k", url: "/v", render: (d, m) => {
                log.push([d.n, m.stale, !document.getElementById("scope-refreshing-badge").hidden]);
            }});
            log.push(["sync", log.length]);
            await done;
            log.push(["badge-hidden", document.getElementById("scope-refreshing-badge").hidden]);
            return log;
        }"""
    )
    # stale copy (1) drawn synchronously with the badge up, then the fresh copy (2), then the badge goes away
    assert seen[0] == [1, True, True]
    assert seen[1] == ["sync", 1]
    assert seen[2] == [2, False, True]
    assert seen[3] == ["badge-hidden", True]


def test_failure_shows_one_neutral_sentence_and_keeps_a_painted_value(stub) -> None:
    stub.bodies["/bad"] = (404, {"detail": "nope"})
    out = stub.page.evaluate(
        """async (failed) => {
            const SC = window.WarAlarmScopeCache;
            const el = document.getElementById("out");
            el.textContent = "계산 중…";
            await SC.swr({kind: "card", key: "x", url: "/bad", render: () => {}, onFail: (i) => SC.showFailure(el, i)});
            const afterFirst = el.textContent;
            el.textContent = "단계 2 / 4";
            await SC.swr({kind: "card", key: "y", url: "/bad", render: () => {}, onFail: () => SC.showFailure(el, {painted: true})});
            return [afterFirst, el.textContent, el.getAttribute("data-refresh-failed")];
        }""",
        FAILED,
    )
    assert out[0] == FAILED
    assert "404" not in out[0] and "계산 중" not in out[0]
    assert out[1] == "단계 2 / 4" and out[2] == "true"


def test_oversized_or_unwritable_storage_never_breaks_the_page(stub) -> None:
    res = stub.page.evaluate(
        """async () => {
            const SC = window.WarAlarmScopeCache;
            Storage.prototype.setItem = () => { throw new Error("quota"); };
            const r = await SC.load("card", "q", "/q");
            return [r.ok, SC.get("card", "q") !== null];
        }"""
    )
    assert res == [True, True]  # still served from the in-page Map


# ---------------------------------------------------------------------------------------------------------------------
# the real dashboard
# ---------------------------------------------------------------------------------------------------------------------
@pytest.fixture(scope="module")
def dashboard_url(tmp_path_factory):
    uvicorn = pytest.importorskip("uvicorn")
    from sqlalchemy import BigInteger, Integer, create_engine
    from sqlalchemy.orm import sessionmaker

    from war_alarm.api.app import create_app
    from war_alarm.config import Settings
    from war_alarm.db.base import Base
    from war_alarm.db.models import Incident
    from war_alarm.domain.enums import IncidentStatus, SeverityLevel, VerificationStatus
    from war_alarm.domain.keys import utc_now

    swapped = []
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(col.type, "_variant_mapping", {}):
                swapped.append((col, col.type))
                col.type = col.type.with_variant(Integer, "sqlite")
    db = tmp_path_factory.mktemp("t30") / "dash_test.db"
    engine = create_engine(f"sqlite:///{db}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    now = utc_now()
    with factory() as s:
        s.add(
            Incident(
                representative_title="DPRK missile launch", summary="s", incident_type="missile", region="경기",
                severity=SeverityLevel.HIGH, verification_status=VerificationStatus.OFFICIAL_CONFIRMED,
                status=IncidentStatus.ACTIVE, first_observed_at=now - timedelta(hours=1),
                last_observed_at=now - timedelta(hours=1), event_time=now - timedelta(hours=1),
                created_at=now, updated_at=now,
            )
        )
        s.commit()
    settings = Settings(
        environment="testing", database_url=f"sqlite:///{db}", test_database_url=f"sqlite:///{db.parent}/other_test.db",
        redis_cache_enabled=False,
    )
    app = create_app(settings)
    app.state.engine = engine
    app.state.session_factory = factory
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.1)
    assert server.started, "uvicorn did not start"
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        engine.dispose()
        for col, original in swapped:
            col.type = original


TENSION = {
    "scope": "korea_impact", "level": 2, "label": "주의", "reasons": [], "subindicators": [], "data_gaps": [],
    "evidence": {}, "method_version": "v1",
}
COUNTRY = {
    "method_note": "m", "score_note": "s", "limit_note": "l", "window_hours": 24, "rows": [], "total_countries": 0,
    "unattributed": {"unknown_count": 0, "chokepoint_count": 0, "unknown_incident_ids": [], "chokepoint_incident_ids": []},
    "baseline_ready": False, "baseline_note": "b",
}
MAP = {"status": "success", "count": 0, "retention_days": 7, "incidents": [], "unlocated_events": []}
SIGNALS = {"overall_level": "normal", "elevated_count": 0, "signals": [], "korea_telemetry": None}
HISTORY = {"scope": "korea_impact", "hours": 168, "step_hours": 1, "points": [], "spark": "0,10 20,10", "max_level": 2, "note": "n"}


def _stub_api(page, *, delay=0.0, fail: dict[str, int] | None = None, log: list | None = None):
    fail = fail or {}

    def handler(route):
        url = route.request.url
        if log is not None:
            log.append(url)
        if delay:
            time.sleep(delay)
        for needle, status in fail.items():
            if needle in url:
                return route.fulfill(status=status, content_type="application/json", body='{"detail":"x"}')
        if "/analysis/tension/history" in url:
            body = HISTORY
        elif "/analysis/tension" in url:
            body = {**TENSION, "scope": "global" if "scope=global" in url else "korea_impact"}
        elif "/analysis/country-risk" in url:
            body = COUNTRY
        elif "/map/incidents" in url:
            body = MAP
        elif "/status/signals/history" in url:
            body = {"scope": "korea_impact", "window": "24h", "series": [], "summary": {}}
        elif "/status/signals" in url:
            body = SIGNALS
        else:
            return route.continue_()
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    page.route("**/api/v1/**", handler)
    page.route("**/*tile.openstreetmap.org/**", lambda r: r.abort())


def _wait_text(page, selector: str, predicate_js: str, timeout=15000):
    page.wait_for_function(
        "([s, p]) => { const el = document.querySelector(s); return !!el && (new Function('t', 'return ' + p))(el.textContent); }",
        arg=[selector, predicate_js],
        timeout=timeout,
    )


def test_second_scope_switch_paints_cached_cards_before_the_network_answers(page, dashboard_url) -> None:
    _stub_api(page, delay=1.2)  # every fresh answer takes 1.2 s: anything shown earlier must come from the cache
    page.goto(f"{dashboard_url}/?window=24h&scope=korea_impact", wait_until="domcontentloaded")
    _wait_text(page, "#tension-badge", "t.trim() === '주의'")  # first visit: network only
    page.goto(f"{dashboard_url}/?window=24h&scope=global", wait_until="domcontentloaded")
    page.wait_for_selector("#country-risk-body", timeout=15000)
    page.wait_for_function("document.querySelector('#country-risk-body').textContent.indexOf('계산 중') === -1", timeout=15000)
    page.wait_for_timeout(2500)  # let the idle prefetch of the other scope (korea) finish and be stored

    # --- second switch back to 한반도: tension must be drawn from the cache, long before the 1.2 s network answer ---
    page.goto(f"{dashboard_url}/?window=24h&scope=korea_impact", wait_until="domcontentloaded")
    page.wait_for_function("window.WarAlarmScopeCache && window.WarAlarmScopeCache.marks.tension", timeout=15000)
    page.wait_for_function("!!window.WarAlarmScopeCache.marks.tension.fresh", timeout=15000)
    mark = page.evaluate("window.WarAlarmScopeCache.marks.tension")
    assert mark["source"] == "cache", mark
    assert mark["renderMs"] <= 100, mark  # target: cached values drawn within 100 ms
    assert mark["badgeUp"] is True, mark  # "갱신 중" was already showing while the stale value was on screen
    # the cached paint happened >= 1 s before the (1.2 s delayed) fresh answer arrived
    assert mark["fresh"]["at"] - mark["at"] >= 1000, mark
    assert page.inner_text("#tension-badge").strip() == "주의"
    page.wait_for_function("document.querySelector('#scope-refreshing-badge').hidden", timeout=15000)


def test_failures_show_the_neutral_sentence_instead_of_calculating_forever(page, dashboard_url) -> None:
    log: list[str] = []
    _stub_api(page, fail={"/analysis/tension": 404, "/analysis/country-risk": 503, "/map/incidents": 503}, log=log)
    page.goto(f"{dashboard_url}/?window=24h&scope=korea_impact", wait_until="domcontentloaded")
    _wait_text(page, "#tension-badge", f"t.trim() === {json.dumps(FAILED)}")
    card_text = page.inner_text("#tension-card")
    assert "계산 중" not in card_text and "404" not in card_text
    _wait_text(page, "#map-incident-counter", f"t.indexOf({json.dumps(FAILED)}) !== -1")

    page.goto(f"{dashboard_url}/?window=24h&scope=global", wait_until="domcontentloaded")
    _wait_text(page, "#country-risk-body", f"t.trim() === {json.dumps(FAILED)}")
    text = page.inner_text("#country-risk-card")
    assert "계산 중" not in text and "503" not in text and "404" not in text


def test_a_failed_refresh_keeps_the_last_drawn_tension(page, dashboard_url) -> None:
    _stub_api(page)
    page.goto(f"{dashboard_url}/?window=24h&scope=korea_impact", wait_until="domcontentloaded")
    _wait_text(page, "#tension-badge", "t.trim() === '주의'")
    page.unroute("**/api/v1/**")
    _stub_api(page, fail={"/analysis/tension": 503})
    page.reload(wait_until="domcontentloaded")  # cached copy drawn first, the revalidation then fails
    page.wait_for_function("window.WarAlarmScopeCache.marks.tension", timeout=15000)
    page.wait_for_timeout(1500)
    assert page.inner_text("#tension-badge").strip() == "주의"  # not replaced by the failure sentence


def test_idle_prefetch_never_calls_status_signals_for_the_other_scope(page, dashboard_url) -> None:
    # /status/signals writes a telemetry snapshot row on every call, so the idle prefetch must leave it out.
    log: list[str] = []
    _stub_api(page, log=log)
    page.goto(f"{dashboard_url}/?window=24h&scope=korea_impact", wait_until="domcontentloaded")
    _wait_text(page, "#tension-badge", "t.trim() === '주의'")
    page.wait_for_timeout(4500)  # past the idle prefetch delay (1.5 s + idle callback)
    assert any("/map/incidents" in u and "scope=global" in u for u in log), log  # the prefetch did run
    signal_urls = [u for u in log if "/status/signals" in u and "/status/signals/history" not in u]
    assert signal_urls, "the visible scope's own signals request is still made"
    assert all("scope=korea_impact" in u for u in signal_urls), signal_urls

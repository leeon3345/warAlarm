"""T27 Step 5: neutral public wording for empty / failed map loads; diagnostics only in the admin console."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm.api import deps as api_deps
from war_alarm.api import routes as map_routes
from war_alarm.api.app import create_app
from war_alarm.api.diagnostics import MapApiFailureLog, resolve_request_id
from war_alarm.api.errors import APIError
from war_alarm.config import Settings
from war_alarm.db.base import Base
from war_alarm.domain.keys import utc_now
from war_alarm.web.data_status import build_source_collection_rows, humanize_minutes_ago

PW = "t27-correct-horse"
NEUTRAL_EMPTY = "선택한 기간(24시간)에 표시할 사건이 없습니다"
NEUTRAL_FAILED = "일시적으로 불러오지 못했습니다. 잠시 후 다시 시도합니다"


def _client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


@pytest.fixture
def sqlite_factory():
    modified = []
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(col.type, "_variant_mapping", {}):
                modified.append((col, col.type))
                col.type = col.type.with_variant(Integer, "sqlite")
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    try:
        yield engine, factory
    finally:
        engine.dispose()
        for col, original in modified:
            col.type = original


@pytest.fixture(autouse=True)
def _reset_open_warning():
    api_deps._open_admin_warned = False
    yield
    api_deps._open_admin_warned = False


def _app(sqlite_factory, **overrides):
    engine, factory = sqlite_factory
    app = create_app(Settings(environment="testing", **overrides))
    app.state.engine = engine
    app.state.session_factory = factory
    return app


# ---- pure helpers ---------------------------------------------------------------------------------------------


def test_resolve_request_id_reuses_safe_inbound_and_mints_otherwise() -> None:
    assert resolve_request_id("lb-abc_123.4") == "lb-abc_123.4"
    minted = resolve_request_id(None)
    assert re.fullmatch(r"[0-9a-f]{32}", minted)
    assert resolve_request_id("bad id\nwith header injection") != "bad id\nwith header injection"
    assert resolve_request_id("x" * 200) != "x" * 200


def test_failure_log_is_bounded_and_newest_first() -> None:
    log = MapApiFailureLog(max_entries=3)
    now = utc_now()
    for i in range(5):
        log.record(status_code=500 + i, occurred_at=now, request_id=f"r{i}")
    assert [f.request_id for f in log.recent(10)] == ["r4", "r3", "r2"]


def test_source_rows_warn_after_15_minutes_and_for_never_succeeded() -> None:
    now = utc_now()
    fresh = (now - timedelta(minutes=3)).isoformat()
    old = (now - timedelta(minutes=16)).isoformat()
    rows = build_source_collection_rows(
        [
            {"name": "fresh", "last_success_at": fresh},
            {"name": "old", "last_success_at": old},
            {"name": "never", "last_success_at": None},
        ],
        now=now,
    )
    by_name = {r["name"]: r for r in rows}
    assert by_name["fresh"]["age_label"] == "3분 전" and by_name["fresh"]["warn"] is False
    assert by_name["old"]["age_label"] == "16분 전" and by_name["old"]["warn"] is True
    assert by_name["never"]["warn"] is True and by_name["never"]["age_label"] == "기록 없음"
    assert humanize_minutes_ago(30) == "1분 미만 전"


# ---- public dashboard: no diagnostics in HTML -------------------------------------------------------------------


@pytest.mark.anyio
async def test_public_dashboard_html_has_neutral_text_and_no_diagnostics(sqlite_factory) -> None:
    app = _app(sqlite_factory, admin_password=PW)
    async with _client(app) as c:
        resp = await c.get("/")
    assert resp.status_code == 200
    html = resp.text
    assert NEUTRAL_FAILED in html
    assert "표시할 사건이 없습니다" in html
    # No diagnostics surface in the public page: HTTP code wording, collector timestamps, admin panel, request id value.
    assert "사건 목록 조회 실패" not in html
    assert not re.search(r'"HTTP "\s*\+', html)
    assert not re.search(r"textContent\s*=[^;\n]*\bresp\.status", html)
    assert "last_success_at" not in html
    assert "데이터 상태" not in html
    assert "data-status-panel" not in html
    # The request id is logged to the console only.
    assert re.search(r"console\.warn\([^)]*resp\.status[^)]*X-Request-ID", html)


# ---- the three public cases, executed with the real refreshMapMarkers() under node ----------------------------


def _extract_refresh_function(html: str) -> str:
    start = html.index("function buildMapUrl(scopeValue) {")  # T30: refreshMapMarkers builds its URL with it
    end = html.index("async function refreshTelemetrySignals", start)
    return html[start:end]


_SCOPE_CACHE_JS = Path(__file__).resolve().parents[1] / "src" / "war_alarm" / "web" / "static" / "js" / "scope_cache.js"

_NODE_HARNESS = r"""
const results = {};
const FAILED = %(failed)s;
async function run(name, fetchImpl) {
  let cleared = 0;
  const warnings = [];
  const counterEl = { textContent: "previous markers text" };
  const DASHBOARD_FILTERS = { window_hours: 24, map_days: 1, scope: "korea_impact", window_label: "최근 24시간" };
  const markerLayer = { clearLayers() { cleared += 1; } };
  const markersByIncidentId = new Map();
  const markersByRegion = new Map();
  const MAP_FETCH_FAILED_TEXT = FAILED;
  const CORRECTED_INCIDENT_IDS = new Set();
  const INCIDENT_MARKER_Z_OFFSET = 0;
  const renderUnlocatedEvents = () => {};
  const console = { warn: (...a) => warnings.push(a.map(String).join(" ")) };
  const fetch = fetchImpl;
  // The page's own stale-while-revalidate module (T30), loaded against the stubbed fetch/console.
  const scopeRoot = { fetch: fetchImpl };
  new Function("console", %(scope_cache)s).call(scopeRoot, console);
  const SC = scopeRoot.WarAlarmScopeCache;
  const refresh = new Function(
    "SC", "fetch", "console", "counterEl", "DASHBOARD_FILTERS", "markerLayer", "markersByIncidentId", "markersByRegion",
    "MAP_FETCH_FAILED_TEXT", "CORRECTED_INCIDENT_IDS", "INCIDENT_MARKER_Z_OFFSET", "renderUnlocatedEvents",
    %(body)s + "; return refreshMapMarkers;"
  )(SC, fetch, console, counterEl, DASHBOARD_FILTERS, markerLayer, markersByIncidentId, markersByRegion,
    MAP_FETCH_FAILED_TEXT, CORRECTED_INCIDENT_IDS, INCIDENT_MARKER_Z_OFFSET, renderUnlocatedEvents);
  await refresh();
  results[name] = { text: counterEl.textContent, cleared, warnings };
}
(async () => {
  await run("http503", async () => ({ ok: false, status: 503, headers: { get: (h) => (h === "X-Request-ID" ? "req-503" : null) }, json: async () => ({}) }));
  await run("network", async () => { throw new TypeError("Failed to fetch"); });
  await run("empty", async () => ({ ok: true, status: 200, headers: { get: () => null }, json: async () => ({ incidents: [], unlocated_events: [], retention_days: 1 }) }));
  console.log(JSON.stringify(results));
})();
"""


@pytest.mark.anyio
@pytest.mark.skipif(shutil.which("node") is None, reason="node is required to execute the dashboard script")
async def test_map_refresh_public_texts_for_503_network_error_and_empty(sqlite_factory, tmp_path: Path) -> None:
    app = _app(sqlite_factory, admin_password=PW)
    async with _client(app) as c:
        html = (await c.get("/")).text
    body = _extract_refresh_function(html)
    failed_const = re.search(r"const MAP_FETCH_FAILED_TEXT = (\"[^\"]+\");", html)
    assert failed_const is not None
    script = tmp_path / "harness.js"
    script.write_text(
        _NODE_HARNESS
        % {
            "failed": failed_const.group(1),
            "body": json.dumps(body),
            "scope_cache": json.dumps(_SCOPE_CACHE_JS.read_text(encoding="utf-8")),
        },
        encoding="utf-8",
    )
    proc = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=30, check=True)
    results = json.loads(proc.stdout.strip().splitlines()[-1])

    # 503: neutral wording, previous markers untouched, status + request id only in the console.
    assert results["http503"]["text"] == NEUTRAL_FAILED
    assert results["http503"]["cleared"] == 0
    assert any("503" in w and "req-503" in w for w in results["http503"]["warnings"])
    assert "503" not in results["http503"]["text"] and "req-503" not in results["http503"]["text"]
    # Network error: same neutral wording, markers untouched.
    assert results["network"]["text"] == NEUTRAL_FAILED
    assert results["network"]["cleared"] == 0
    # Empty array on success: "no incidents" wording, which differs from the failure wording.
    assert results["empty"]["text"] == NEUTRAL_EMPTY
    assert results["empty"]["text"] != NEUTRAL_FAILED


# ---- admin console: auth + panel content ---------------------------------------------------------------------


@pytest.mark.anyio
async def test_admin_data_status_panel_requires_credentials(sqlite_factory) -> None:
    app = _app(sqlite_factory, admin_password=PW)
    async with _client(app) as c:
        assert (await c.get("/admin")).status_code == 401
        assert (await c.get("/admin", auth=("operator", "bad"))).status_code == 401
        body = (await c.get("/admin")).text
        assert "data-status-panel" not in body and "X-Request-ID" not in body


@pytest.mark.anyio
async def test_admin_data_status_panel_shows_map_failure_with_request_id(sqlite_factory, monkeypatch) -> None:
    def _boom(*_a, **_k):
        raise APIError(status_code=503, title="Unavailable", detail="db down", code="DB_DOWN")

    monkeypatch.setattr(map_routes, "_query_map_incidents_payload", _boom)
    app = _app(sqlite_factory, admin_password=PW)
    async with _client(app) as c:
        bad = await c.get("/api/v1/map/incidents?days=1&hours=24", headers={"X-Request-ID": "probe-req-42"})
        assert bad.status_code == 503
        assert bad.headers["X-Request-ID"] == "probe-req-42"
        # Successful responses are tagged as well, and a failure elsewhere is not recorded.
        assert "X-Request-ID" in (await c.get("/health/live")).headers

        admin = await c.get("/admin", auth=("operator", PW))
        assert admin.status_code == 200
        html = admin.text
        assert 'id="data-status-panel"' in html
        assert "data-status-map-failures" in html
        assert "probe-req-42" in html
        assert ">503<" in html
        assert 'id="data-status-count-korea"' in html and 'id="data-status-count-global"' in html
        assert "last_success_at" in html

        # The same failure never leaks into the public page.
        public = (await c.get("/")).text
        assert "probe-req-42" not in public


# ---- Step 7: top navigation ---------------------------------------------------------------------------------------


def _nav_links(html: str) -> dict[str, str]:
    nav = re.search(r'<nav class="header-nav".*?</nav>', html, re.S)
    assert nav is not None
    links = re.findall(r'<a href="([^"]+)"[^>]*id="(nav-[a-z]+-link)"[^>]*class="([^"]*)"', nav.group(0))
    return {ident: cls for _href, ident, cls in links}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("path", "auth", "expected_active"),
    [
        ("/", False, "nav-dashboard-link"),
        ("/about", False, "nav-about-link"),
        ("/admin", True, "nav-admin-link"),
    ],
)
async def test_nav_has_exactly_one_active_tab_and_admin_is_not_a_cta_button(
    sqlite_factory, path: str, auth: bool, expected_active: str
) -> None:
    app = _app(sqlite_factory, admin_password=PW)
    async with _client(app) as c:
        resp = await c.get(path, auth=("operator", PW)) if auth else await c.get(path)
    assert resp.status_code == 200
    links = _nav_links(resp.text)
    assert set(links) == {"nav-dashboard-link", "nav-about-link", "nav-admin-link"}
    active = [ident for ident, cls in links.items() if "is-active" in cls.split()]
    assert active == [expected_active]
    assert all("nav-pill-cta" not in cls for cls in links.values())
    assert resp.text.count('aria-current="page"') == 1


@pytest.mark.anyio
async def test_locked_admin_screen_has_no_nav_so_no_tab_looks_selected(sqlite_factory) -> None:
    app = _app(sqlite_factory, admin_password=PW)
    async with _client(app) as c:
        locked = await c.get("/admin")
    assert locked.status_code == 401
    assert "nav-admin-link" not in locked.text and "is-active" not in locked.text


def test_dashboard_wording_is_factual_not_early_warning() -> None:
    tpl = Path(__file__).resolve().parents[1] / "src" / "war_alarm" / "web" / "templates"
    for page in tpl.glob("*.html"):
        text = page.read_text(encoding="utf-8")
        assert "조기경보" not in text and "조기 경보" not in text and "사전 경보" not in text, page.name
    assert "한반도 안보·재난 위기 동향" in (tpl / "dashboard.html").read_text(encoding="utf-8")

"""T20 Step 1: dashboard default window is 24h and the user's filters survive navigation."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
from typing import Any

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import BigInteger, Integer, create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from war_alarm.api.app import create_app
from war_alarm.config import Settings
from war_alarm.db.base import Base

JS_PATH = (
    Path(__file__).resolve().parents[1] / "src" / "war_alarm" / "web" / "static" / "js" / "dashboard_filters.js"
)


@pytest.fixture
def sqlite_app(tmp_path: Path) -> Any:
    modified: list[tuple[Any, Any]] = []
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, BigInteger) and "sqlite" not in getattr(col.type, "_variant_mapping", {}):
                modified.append((col, col.type))
                col.type = col.type.with_variant(Integer, "sqlite")
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    settings = Settings(
        environment="testing",
        database_url=f"sqlite:///{tmp_path / 't20.db'}",
        test_database_url=f"sqlite:///{tmp_path / 't20_test.db'}",
    )
    app = create_app(settings)
    app.state.engine = engine
    app.state.session_factory = factory
    try:
        yield app
    finally:
        engine.dispose()
        for col, orig in modified:
            col.type = orig


@pytest.mark.anyio
async def test_dashboard_defaults_to_24h_and_honours_window_query(sqlite_app: Any) -> None:
    async with sqlite_app.router.lifespan_context(sqlite_app):
        async with AsyncClient(transport=ASGITransport(app=sqlite_app), base_url="http://testserver") as client:
            default = await client.get("/")
            assert default.status_code == 200
            assert "최근 24시간" in default.text
            assert "최근 3일" not in default.text
            payload = default.text.split('id="dashboard-filters-data">', 1)[1].split("</script>", 1)[0]
            resolved = json.loads(payload)
            assert resolved["window"] == "24h" and resolved["window_hours"] == 24

            six = await client.get("/?window=6h")
            assert "최근 6시간" in six.text
            assert json.loads(six.text.split('id="dashboard-filters-data">', 1)[1].split("</script>", 1)[0])["window"] == "6h"

            three_days = await client.get("/?window=3d")
            assert "최근 3일" in three_days.text

            # Header + admin links are refreshed client-side from the saved filters.
            assert 'data-dashboard-link id="nav-dashboard-link"' in default.text
            assert "/static/js/dashboard_filters.js" in default.text


@pytest.mark.anyio
async def test_api_defaults_are_unchanged_for_k6(sqlite_app: Any) -> None:
    """The 24h default is dashboard-only; JSON API defaults keep their existing contract."""
    from war_alarm.web.router import DASHBOARD_DEFAULT_WINDOW

    assert DASHBOARD_DEFAULT_WINDOW == "24h"
    async with sqlite_app.router.lifespan_context(sqlite_app):
        async with AsyncClient(transport=ASGITransport(app=sqlite_app), base_url="http://testserver") as client:
            resp = await client.get("/api/v1/incidents")
            assert resp.status_code == 200
            assert (await client.get("/api/v1/map/incidents")).status_code == 200


def _run_js(search: str, saved: dict | None, *, pathname: str = "/", dom_payload: dict | None = None) -> dict:
    script = r"""
const fs = require("fs");
const [jsPath, search, savedJson, pathname, domJson] = process.argv.slice(1);
const store = {};
if (savedJson !== "null") store["waralarm.dashboard.filters.v1"] = savedJson;
const replaced = [];
const links = [{ attrs: {}, setAttribute(k, v) { this.attrs[k] = v; } }];
const listeners = {};
global.window = {
  localStorage: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = v; } },
  location: { pathname, search, replace: (u) => replaced.push(u) },
};
global.document = {
  addEventListener: (ev, fn) => { listeners[ev] = fn; },
  getElementById: (id) => (id === "dashboard-filters-data" && domJson !== "null" ? { textContent: domJson } : null),
  querySelectorAll: () => links,
};
eval(fs.readFileSync(jsPath, "utf8"));
if (listeners.DOMContentLoaded) listeners.DOMContentLoaded();
console.log(JSON.stringify({ replaced, store, href: links[0].attrs.href || null }));
"""
    proc = subprocess.run(
        [
            "node",
            "-e",
            script,
            str(JS_PATH),
            search,
            json.dumps(saved) if saved is not None else "null",
            pathname,
            json.dumps(dom_payload) if dom_payload is not None else "null",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


SIX_HOURS = {"window": "6h", "scope": "global", "include_info": False, "include_low": True}


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required for the JS behaviour check")
def test_saved_filters_redirect_once_when_url_has_no_window() -> None:
    out = _run_js("", SIX_HOURS)
    assert out["replaced"] == ["/?window=6h&scope=global&include_info=false&include_low=true"]
    # The redirected URL carries ?window=, so a second load must not hop again (loop guard).
    again = _run_js("?window=6h&scope=global&include_info=false&include_low=true", SIX_HOURS)
    assert again["replaced"] == []


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required for the JS behaviour check")
def test_url_window_wins_over_saved_and_updates_storage() -> None:
    out = _run_js(
        "?window=7d",
        SIX_HOURS,
        dom_payload={"window": "7d", "scope": "korea_impact", "include_info": False, "include_low": False},
    )
    assert out["replaced"] == []
    assert json.loads(out["store"]["waralarm.dashboard.filters.v1"])["window"] == "7d"
    assert out["href"] == "/?window=7d&scope=korea_impact&include_info=false&include_low=false"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required for the JS behaviour check")
def test_no_saved_value_or_default_saved_value_never_redirects() -> None:
    assert _run_js("", None)["replaced"] == []
    default_saved = {"window": "24h", "scope": "korea_impact", "include_info": False, "include_low": False}
    assert _run_js("", default_saved)["replaced"] == []
    # Non-dashboard pages (admin / incident detail) never redirect, only refresh links.
    admin = _run_js("", SIX_HOURS, pathname="/admin")
    assert admin["replaced"] == []
    assert admin["href"] == "/?window=6h&scope=global&include_info=false&include_low=true"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required for the JS behaviour check")
def test_corrupt_or_invalid_saved_value_is_ignored() -> None:
    assert _run_js("", {"window": "999h"})["replaced"] == []
    assert _run_js("", {"window": "6h", "scope": "bogus"})["replaced"] == [
        "/?window=6h&scope=korea_impact&include_info=false&include_low=false"
    ]
